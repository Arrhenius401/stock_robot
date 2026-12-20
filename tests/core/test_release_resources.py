"""源码与安装包的资源必须独立于当前工作目录。"""
from pathlib import Path

from stock_robot.core import paths


def test_source_resource_root_is_repository(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    root = paths.resource_root()
    assert root == Path(__file__).resolve().parents[2]
    assert (root / "resources/datasets/index_mapping.csv").is_file()


def test_installed_resources_are_read_only_defaults(monkeypatch, tmp_path):
    bundle = tmp_path / "site-packages/stock_robot/resources"
    (bundle / "data").mkdir(parents=True)
    original = bundle / "data/industry_mapping.csv"
    original.write_text("内置数据", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(paths, "_source_root", lambda: None)
    monkeypatch.setattr(paths, "_bundled_root", lambda: bundle)
    assert paths.resource_root() == bundle
    assert paths.runtime_root() == workspace
    assert paths.industry_mapping_path() == original
    writable = paths.industry_mapping_path(writable=True)
    assert writable == workspace / ".stock_robot/data/industry_mapping.csv"
    assert writable.read_text(encoding="utf-8") == "内置数据"
    writable.write_text("用户更新", encoding="utf-8")
    assert paths.industry_mapping_path() == writable
    assert original.read_text(encoding="utf-8") == "内置数据"


def test_source_mapping_remains_at_existing_path():
    assert paths.industry_mapping_path(writable=True) == paths.resource_root() / "resources/datasets/industry_mapping.csv"


def test_runtime_layout_and_legacy_conflict(tmp_path):
    import pytest

    new = paths.runtime_path(tmp_path, "radar.db")
    assert new == tmp_path / "databases/radar.db"
    assert paths.database_root(new) == tmp_path
    old = tmp_path / "radar.db"
    old.touch()
    assert paths.runtime_path(tmp_path, "radar.db") == old
    new.parent.mkdir()
    new.touch()
    with pytest.raises(RuntimeError, match="冲突"):
        paths.runtime_path(tmp_path, "radar.db")
    (tmp_path / "radar_collector.disabled").touch()
    lock = paths.runtime_path(tmp_path, "radar_collector.service.lock")
    (tmp_path / "radar_collector.disabled").unlink()
    assert lock.parent == tmp_path
    assert paths.runtime_path(tmp_path, "radar_collector.service.lock") == lock
