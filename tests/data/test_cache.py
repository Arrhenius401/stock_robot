import json
import time

from data.cache import CacheManager
from data.schemas import PriceData


class TestCacheManager:
    def test_complete_copy_preserves_age_metadata_and_cleanup_exemption(self, tmp_path, mocker):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        clock = mocker.patch("data.cache.time.time", return_value=1000)
        cache.put("valuation", "09888.HK", "latest", "old", ttl_seconds=60, metadata="original")
        clock.return_value = 1050
        cache.copy_entry("valuation", "09888.HK", "latest", "last_complete")
        cache.put("valuation", "09888.HK", "latest", "partial", ttl_seconds=1800)
        cache.cleanup_old_entries("valuation", "09888.HK", "latest",
                                  preserve_date_keys=("last_complete",))
        clock.return_value = 1061
        assert cache.get("valuation", "09888.HK", "last_complete", preserve_expired=True) is None
        assert cache.get_stale("valuation", "09888.HK", "last_complete") == "old"
        assert cache.get_metadata("valuation", "09888.HK", "last_complete") == "original"
        assert cache.get("valuation", "09888.HK", "latest") == "partial"
        assert cache.invalidate_data_type("valuation") == 2

    def test_put_and_get(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        data = PriceData(
            symbol="000001",
            trade_date=__import__("datetime").date(2026, 7, 1),
            open=10.0, high=11.0, low=9.5, close=10.5, volume=1000000,
        )
        cache.put("price", "000001", "2026-07-01", data.model_dump_json())
        result = cache.get("price", "000001", "2026-07-01")
        assert result is not None
        parsed = json.loads(result)
        assert parsed["close"] == 10.5

    def test_get_nonexistent_key_returns_none(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        assert cache.get("price", "000001", "2026-07-01") is None

    def test_get_expired_returns_none(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        data = PriceData(
            symbol="000001",
            trade_date=__import__("datetime").date(2026, 7, 1),
            open=10.0, high=11.0, low=9.5, close=10.5, volume=1000000,
        )
        cache.put("price", "000001", "2026-07-01", data.model_dump_json(), ttl_seconds=0)
        time.sleep(0.1)
        assert cache.get("price", "000001", "2026-07-01") is None

    def test_get_stale_ignores_ttl(self, tmp_path):
        """短时效数据源失败时可读取过期缓存作为降级兜底"""
        cache = CacheManager(db_path=tmp_path / "cache.db")
        cache.put("news", "000001", "latest", '{"headlines": ["旧新闻"]}', ttl_seconds=0)
        time.sleep(0.1)

        assert cache.get_stale("news", "000001", "latest") is not None

    def test_invalidate_removes_entry(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        cache.put("price", "000001", "2026-07-01", '{"test": true}')
        cache.invalidate("price", "000001", "2026-07-01")
        assert cache.get("price", "000001", "2026-07-01") is None

    def test_invalidate_by_symbol(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        cache.put("price", "000001", "2026-07-01", '{"a": 1}')
        cache.put("price", "000001", "2026-07-02", '{"a": 2}')
        cache.put("price", "000002", "2026-07-01", '{"a": 3}')
        cache.invalidate_symbol("000001")
        assert cache.get("price", "000001", "2026-07-01") is None
        assert cache.get("price", "000001", "2026-07-02") is None
        assert cache.get("price", "000002", "2026-07-01") is not None

    def test_invalidate_by_data_type(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        cache.put("financial", "000001", "latest", '{"a": 1}')
        cache.put("financial", "000002", "latest", '{"a": 2}')
        cache.put("price", "000001", "latest", '{"a": 3}')

        assert cache.invalidate_data_type("financial") == 2
        assert cache.get("financial", "000001", "latest") is None
        assert cache.get("price", "000001", "latest") is not None

    def test_clear_all(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        cache.put("price", "000001", "2026-07-01", '{"a": 1}')
        cache.put("financial", "000001", "2025Q4", '{"a": 2}')
        cache.clear()
        assert cache.get("price", "000001", "2026-07-01") is None
        assert cache.get("financial", "000001", "2025Q4") is None

    def test_stats(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db")
        cache.put("price", "000001", "2026-07-01", '{"a": 1}')
        stats = cache.stats()
        assert stats["total_entries"] == 1
        assert stats["db_size_bytes"] > 0

    def test_default_ttl_used_when_not_specified(self, tmp_path):
        cache = CacheManager(db_path=tmp_path / "cache.db", default_ttls={"price": 0})
        cache.put("price", "000001", "2026-07-01", '{"a": 1}')
        time.sleep(0.1)
        assert cache.get("price", "000001", "2026-07-01") is None


def test_diagnostic_retention_and_interrupted_write(tmp_path, monkeypatch):
    import os
    import time

    from data import source_files

    monkeypatch.setattr(source_files, "MAX_SAMPLE_BYTES", 6)
    first = source_files.keep_failure(tmp_path, "甲", "解析", b"old")
    assert first
    assert source_files.keep_failure(tmp_path, "甲", "解析", b"new") == first
    os.utime(first, (1, 1))
    interrupted = first.parent / "ingest-abandoned.part"
    interrupted.write_bytes(b"xx")
    other = first.parent / "operator.txt"
    other.write_text("keep")
    source_files.prune_failures(tmp_path)
    assert not first.exists() and not interrupted.exists() and other.exists()
    second = source_files.keep_failure(tmp_path, "乙", "解析", b"1234")
    assert second
    old_time = time.time() - 60
    os.utime(second, (old_time, old_time))
    last = source_files.keep_failure(tmp_path, "丙", "解析", b"5678")
    assert last and last.read_bytes() == b"5678" and not second.exists()


def test_source_snapshot_stale_writer_and_duplicate_receipt(tmp_path):
    import sqlite3

    path = tmp_path / "cache.db"
    cache = CacheManager(path)
    cache.put("kind", "index", "key", "legacy")
    before = cache.get_entry("kind", "index", "key")
    assert before
    cache.publish_source_snapshot("kind", "index", "key", "parsed", before.created_at, 60, legacy_value="legacy")
    for _ in range(2):
        cache.publish_source_snapshot("kind", "index", "key", "revision", before.created_at + 5, 60)
    cache.publish_source_snapshot("kind", "index", "key", "parsed", before.created_at, 60, legacy_value="legacy")
    assert cache.get_stale("kind", "index", "key") == "revision"
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM source_snapshots").fetchone()[0] == 2
