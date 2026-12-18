"""本地不可变快照存储测试。"""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import pytest

from stock_robot.domains.radar.models import SnapshotItem
from stock_robot.domains.radar.store import RadarStore


def _item(status: Literal["fresh", "stale", "failed"] = "fresh") -> SnapshotItem:
    return SnapshotItem(
        symbol="510300",
        name="沪深300ETF",
        category="a_share_large",
        status=status,
        observed_at=datetime.now().astimezone(),
        data_source="TencentETFDataProvider",
        close=3.8,
        amount=1_000_000,
        score=80.0,
        rank=1,
        grade="偏好",
    )


def _create_run(store: RadarStore) -> str:
    return store.create_run(
        universe_id="cn_hk_etf",
        universe_version=1,
        score_profile="core_rotation_v1",
        provider="akshare_etf",
        as_of_date="2026-09-04",
    )


def test_legacy_stale_without_source_does_not_inherit_current_market_date(tmp_path):
    """旧stale缺来源时不把本次目标日包装成真实行情日期。"""
    store = RadarStore(tmp_path / "radar.db")
    run_id = _create_run(store)
    store.add_item(run_id, _item("stale"))
    store.complete_run(run_id)
    snapshot = store.get_snapshot(run_id)
    assert snapshot is not None
    assert snapshot["items"][0]["source_as_of_date"] is None
    assert snapshot["items"][0]["market_date"] is None


def test_legacy_stale_resolves_original_healthy_snapshot_date(tmp_path):
    store = RadarStore(tmp_path / "radar.db")
    source = _create_run(store)
    store.add_item(source, _item())
    store.complete_run(source)
    current = store.create_run(universe_id="cn_hk_etf", universe_version=1,
                               score_profile="core_rotation_v1", provider="test",
                               as_of_date="2026-10-03")
    store.add_item(current, _item("stale").model_copy(update={"source_run_id": source}))
    store.complete_run(current)
    snapshot = store.get_snapshot(current)
    assert snapshot is not None
    assert snapshot["items"][0]["source_as_of_date"] == "2026-09-04"


def test_running_run_is_invisible_and_completed_run_is_readable():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        store = RadarStore(Path(tmp_dir) / "radar.db")
        run_id = _create_run(store)
        store.add_item(run_id, _item())

        assert store.latest_completed("cn_hk_etf") is None
        store.complete_run(run_id)

        snapshot = store.latest_completed("cn_hk_etf")
        assert snapshot is not None
        assert snapshot["run_id"] == run_id
        assert snapshot["items"][0]["symbol"] == "510300"
        assert snapshot["items"][0]["data_source"] == "TencentETFDataProvider"


def test_store_migrates_existing_snapshot_items_with_data_source_column():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        db_path = Path(tmp_dir) / "radar.db"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("CREATE TABLE snapshot_items (run_id TEXT NOT NULL, symbol TEXT NOT NULL)")

        RadarStore(db_path)

        with closing(sqlite3.connect(db_path)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(snapshot_items)")}
        assert "data_source" in columns


def test_completed_run_is_immutable_and_failed_run_keeps_old_snapshot():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        store = RadarStore(Path(tmp_dir) / "radar.db")
        old_run = _create_run(store)
        store.add_item(old_run, _item())
        store.complete_run(old_run)
        failed_run = _create_run(store)
        store.fail_run(failed_run, "数据源失败")

        with pytest.raises(ValueError, match="已完成"):
            store.add_item(old_run, _item())
        latest = store.latest_completed("cn_hk_etf")
        assert latest is not None
        assert latest["run_id"] == old_run


def test_latest_failure_since_only_returns_newer_failed_refreshes():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        store = RadarStore(Path(tmp_dir) / "radar.db")
        completed = _create_run(store)
        store.add_item(completed, _item())
        store.complete_run(completed)
        snapshot = store.get_snapshot(completed)
        assert snapshot is not None
        failed = _create_run(store)
        store.fail_run(failed, "腾讯日线请求失败")

        failure = store.latest_failure_since("cn_hk_etf", snapshot["completed_at"])

        assert failure is not None
        assert failure["run_id"] == failed
        assert failure["error_summary"] == "腾讯日线请求失败"


def test_copy_healthy_item_and_status_summary():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        store = RadarStore(Path(tmp_dir) / "radar.db")
        run_id = _create_run(store)
        store.add_item(run_id, _item())
        store.complete_run(run_id)

        old = store.copy_latest_healthy_item("cn_hk_etf", "510300")
        assert old is not None
        assert old.status == "fresh"
        assert old.source_run_id == run_id
        assert store.status_summary("cn_hk_etf") == {"fresh": 1, "stale": 0, "failed": 0}
