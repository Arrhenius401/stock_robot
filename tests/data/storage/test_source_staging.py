"""离线验证流式文件、外部引用和中断恢复边界。"""

import os
from dataclasses import replace
from pathlib import Path

import pytest

from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    ingest_source_file,
    publish_source_json,
)
from stock_robot.data.storage.source_staging import SourceStaging


def test_stream_reuse_and_small_file_compatibility(tmp_path, monkeypatch):
    stage = SourceStaging(tmp_path)

    def forbidden(*args):
        raise AssertionError("禁止整份读取")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    old = tmp_path.resolve() / "old"
    old.write_bytes(b"old")
    assert (
        ingest_source_file(
            b"old", parse=lambda b, _: len(b), publish=lambda _, r: r, owned_path=old
        )
        == 3
    )
    assert not old.exists()
    publish_source_json(tmp_path / "snapshot.json", {"ok": 1})
    assert (
        stage.ingest(
            [b"%P", b"DF-", b"data"],
            magic=b"%PDF-",
            limit=12,
            source="甲",
            parse=lambda p, r: p.stat().st_size,
            publish=lambda _, r: r,
        )
        == 9
    )
    assert not list(stage.root.iterdir())


@pytest.mark.parametrize(
    ("chunks", "error"),
    [([b"HTML"], "文件头"), ([b"OK"], "不完整"), ([b"OK" * 10], "超")],
)
def test_bad_stream_never_reaches_parser(tmp_path, chunks, error):
    stage = SourceStaging(tmp_path)
    with pytest.raises(ValueError, match=error):
        stage.ingest(
            chunks,
            magic=b"OK",
            limit=8,
            expected_size=5,
            source="甲",
            parse=lambda *_: pytest.fail(),
            publish=lambda _, r: r,
        )
    assert not list(stage.root.iterdir())


def test_failure_is_diagnostic_only(tmp_path):
    stage = SourceStaging(tmp_path)

    def reject(*_):
        raise ValueError("未知列")

    for _ in range(2):
        with pytest.raises(ValueError, match="未知列"):
            stage.ingest(
                [b"bad"],
                source="甲",
                limit=4,
                parse=reject,
                publish=lambda *_: pytest.fail(),
            )
    assert not list(stage.root.iterdir())
    assert [
        p.read_bytes() for p in (tmp_path / "source-diagnostics").glob("*.sample")
    ] == [b"bad"]


def test_cleanup_requires_commit_identity_and_no_references(tmp_path):
    stage = SourceStaging(tmp_path)
    committed: dict[Path, SourceFileReceipt] = {}

    def publish(_, r):
        committed[r.owned_path] = r
        raise RuntimeError("已提交后退出")

    with pytest.raises(RuntimeError):
        stage.ingest(
            [b"abc"], source="甲", limit=3, parse=lambda *_: 1, publish=publish
        )
    path = next(iter(committed))
    assert stage.audit(committed.get, lambda _: ())[0].status == "可清理"
    assert (
        stage.audit(committed.get, lambda _: ("雷达",), recover=True)[0].status
        == "仍有引用"
    )
    assert path.exists()
    other = tmp_path / "copy"
    other.write_bytes(b"abc")
    os.replace(other, path)
    assert (
        stage.audit(committed.get, lambda _: (), recover=True)[0].status == "凭据不符"
    )
    assert path.exists()
    with pytest.raises(ValueError, match="入库凭据"):
        stage.ingest(
            [b"abc"],
            source="甲",
            limit=3,
            parse=lambda *_: 1,
            publish=lambda _, r: replace(r, size=4),
        )
    assert sorted(
        a.status for a in stage.audit(committed.get, lambda _: (), recover=True)
    ) == ["凭据不符", "无提交凭据"]


def test_recover_owned_partial_and_preserve_foreign_files(tmp_path):
    stage = SourceStaging(tmp_path)
    empty = stage.root / ("a" * 32 + ".empty.part")
    empty.touch()
    user = stage.root / "user.part"
    user.write_bytes(b"keep")
    part = stage.root / "new"
    part.write_bytes(b"123")
    s = part.stat()
    part = part.rename(stage.root / f"{'a' * 32}-{s.st_dev}-{s.st_ino}.part")
    stage.audit(lambda _: None, lambda _: (), recover=True)
    assert not part.exists() and empty.exists() and user.read_bytes() == b"keep"


def test_small_file_replaced_with_identical_content(tmp_path):
    original = tmp_path.resolve() / "old"
    original.write_bytes(b"same")

    def commit(_, receipt):
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"same")
        replacement.replace(original)
        return receipt

    ingest_source_file(b"same", parse=lambda *_: 1, publish=commit, owned_path=original)
    assert original.read_bytes() == b"same"


def test_diagnostic_failure_preserves_unpublished_file(tmp_path, monkeypatch):
    stage = SourceStaging(tmp_path)
    monkeypatch.setattr("stock_robot.data.storage.source_staging.keep_failure", lambda *_: None)
    with pytest.raises(ValueError, match="invalid"):
        stage.ingest(
            [b"invalid"],
            source="甲",
            limit=10,
            parse=lambda p, r: int(p.read_text()),
            publish=lambda _, r: r,
        )
    (item,) = stage.audit(lambda _: None, lambda _: (), recover=True)
    assert item.path.read_bytes() == b"invalid"


def test_committed_cleanup_resumes_only_after_reference_released(tmp_path):
    stage = SourceStaging(tmp_path)
    saved: dict[Path, SourceFileReceipt] = {}

    def commit(_, receipt):
        saved[receipt.owned_path] = receipt
        return receipt

    stage.ingest(
        [b"shared"],
        source="甲",
        limit=10,
        parse=lambda *_: 1,
        publish=commit,
        references=lambda _: ("审核",),
    )
    path = next(iter(saved))
    assert path.read_bytes() == b"shared"
    assert stage.audit(saved.get, lambda _: (), recover=True)[0].status == "已清理"
    assert not path.exists() and not stage.audit(saved.get, lambda _: (), recover=True)


def test_failed_publish_preserves_uncommitted_source(tmp_path):
    stage = SourceStaging(tmp_path)

    def fail(*_):
        raise OSError("写入失败")

    with pytest.raises(OSError):
        stage.ingest([b"data"], source="甲", limit=6, parse=lambda *_: 1, publish=fail)
    (item,) = stage.audit(lambda _: None, lambda _: (), recover=True)
    assert item.status == "无提交凭据" and item.path.read_bytes() == b"data"
