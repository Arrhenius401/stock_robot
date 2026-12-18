"""报告保留策略的边界契约：只删除已验证且过期的完整报告单元。"""
import hashlib
import json
from datetime import UTC, datetime

from stock_robot.maintenance.report_retention import RETENTION_DAYS, sweep

NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC).timestamp()
LOCAL = datetime.now().astimezone().tzinfo
DAYS = RETENTION_DAYS


def make_report(
    root,
    category,
    symbol,
    when,
    *,
    snapshot=True,
    name=None,
    content="# 报告\n",
):
    month = root / category / symbol / when.strftime("%Y-%m")
    month.mkdir(parents=True, exist_ok=True)
    filename = name or f"{symbol}_{when.strftime('%Y%m%d_%H%M%S')}.md"
    path = month / filename
    path.write_bytes(content.encode("utf-8"))
    if snapshot:
        write_snapshot(path, content)
    return path


def write_snapshot(path, content="# 报告\n"):
    wrapper = {
        "schema_version": 1,
        "markdown_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "payload": {},
    }
    path.with_suffix(".report.json").write_bytes(
        json.dumps(wrapper).encode("utf-8")
    )
    return path.with_suffix(".report.json")


def expired():
    return datetime(2026, 10, 1, 9, 0, tzinfo=LOCAL)


def test_expired_unit_removes_markdown_and_snapshot(tmp_path):
    root = tmp_path / "reports"
    path = make_report(root, "stock", "600519", expired())
    snapshot = path.with_suffix(".report.json")

    result = sweep(root, enabled=True, now=NOW)

    assert not path.exists() and not snapshot.exists()
    assert result.scanned == 1
    assert result.deleted == 1
    assert result.freed_bytes > 0
    assert result.failures == 0
    assert not (root / "stock" / "600519").exists()


def test_recent_and_boundary_reports_are_kept(tmp_path):
    root = tmp_path / "reports"
    recent = make_report(root, "gold", "GOLD", datetime(2026, 10, 30, 9, 0, tzinfo=LOCAL))
    boundary = make_report(
        root, "index", "000300",
        datetime.fromtimestamp(NOW - DAYS * 86400, tz=LOCAL),
    )

    result = sweep(root, enabled=True, now=NOW)

    assert recent.exists() and boundary.exists()
    assert result.deleted == 0
    assert result.scanned == 2


def test_snapshot_digest_mismatch_keeps_the_unit(tmp_path):
    root = tmp_path / "reports"
    path = make_report(root, "stock", "600519", expired())
    path.with_suffix(".report.json").write_text("{}", encoding="utf-8")

    result = sweep(root, enabled=True, now=NOW)

    assert path.exists() and path.with_suffix(".report.json").exists()
    assert result.deleted == 0
    assert result.skipped == 1


def test_unknown_files_are_kept_and_block_directory_removal(tmp_path):
    root = tmp_path / "reports"
    path = make_report(root, "index", "000300", expired())
    month = path.parent
    unknown = month / "user-report.md"
    unknown.write_text("手工保存", encoding="utf-8")

    result = sweep(root, enabled=True, now=NOW)

    assert not path.exists()
    assert unknown.exists()
    assert month.is_dir()
    assert result.deleted == 1
