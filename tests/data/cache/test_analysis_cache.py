"""跨分析成功缓存：固定期限、内容身份及失败保护。"""
import json

import pytest

from stock_robot.data.cache.analysis_cache import cache_key, cached_value
from stock_robot.data.cache.manager import CacheManager


@pytest.mark.parametrize("ttl", [21600, 604800])
def test_fixed_ttl_refresh_and_failed_refresh_keep_original(tmp_path, monkeypatch, ttl):
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    cache = CacheManager(tmp_path / "cache.db")
    calls = []

    def load():
        calls.append(1)
        return {"value": len(calls)}

    def fetch(refresh=False):
        return cached_value(cache, "sample", "A", {"query": "full"}, ttl,
                            load, lambda value: isinstance(value, dict) and "value" in value,
                            refresh=refresh)

    assert fetch() == {"value": 1}
    original = cache.get_entry("sample", "A", cache_key({"query": "full"}))
    clock[0] += ttl - 1
    assert fetch() == {"value": 1}
    assert cache.get_entry("sample", "A", cache_key({"query": "full"})) == original
    clock[0] += 1
    assert fetch() == {"value": 2}
    assert fetch(refresh=True) == {"value": 3}
    success = cache.get_entry("sample", "A", cache_key({"query": "full"}))
    with pytest.raises(ConnectionError):
        cached_value(cache, "sample", "A", {"query": "full"}, ttl,
                     lambda: (_ for _ in ()).throw(ConnectionError()), lambda _: True, refresh=True)
    assert cache.get_entry("sample", "A", cache_key({"query": "full"})) == success


def test_revalidate_corruption_identity_and_invalid_live_result(tmp_path):
    cache = CacheManager(tmp_path / "cache.db")
    identity = {"query": "all", "parser": 1}
    key = cache_key(identity)
    cache.put("sample", "A", key, json.dumps({"version": 1, "identity": {"query": "other"}, "value": {"ok": True}}), ttl_seconds=21600)
    calls = []

    def load():
        calls.append(1)
        return {"ok": True}

    validate = lambda value: isinstance(value, dict) and value.get("ok") is True
    assert cached_value(cache, "sample", "A", identity, 21600, load, validate) == {"ok": True}
    assert len(calls) == 1
    original = cache.get_entry("sample", "A", key)
    assert cached_value(cache, "sample", "A", identity, 21600, lambda: {"ok": False}, validate,
                        refresh=True) == {"ok": False}
    assert cache.get_entry("sample", "A", key) == original
    cached_value(cache, "sample", "B", identity, 21600, load, validate)
    cached_value(cache, "sample", "A", {**identity, "parser": 2}, 21600, load, validate)
    assert len(calls) == 3
