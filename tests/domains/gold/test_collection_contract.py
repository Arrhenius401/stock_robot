"""黄金统一采集：失败等待、刷新和同源请求合并。"""
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

import pytest

from stock_robot.data.base import CollectionResult
from stock_robot.data.collection_state import make_record
from stock_robot.data.schemas import DataCollectionRecord
from stock_robot.domains.gold.data import GoldCollector
from stock_robot.domains.gold.models import GoldObservation, GoldRules, GoldSeries
from stock_robot.domains.gold.sources import empty_series

NOW = datetime(2026, 10, 26, 10, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolate_primary_price_paths(monkeypatch):
    # 本文件只模拟上金所和新浪的原始请求，禁止意外联网取得另一份历史。
    for path in ("domestic_backup.fetch_domestic", "international_backup.fetch_international"):
        monkeypatch.setattr("stock_robot.domains.gold." + path, lambda *a, **kw: [])


def record(series: GoldSeries) -> DataCollectionRecord:
    assert series.collection_record is not None
    return series.collection_record


def sample(key):
    series = empty_series(key, NOW, "")
    series.status, series.error = "ok", None
    series.observations = [GoldObservation(observation_date=date(2026, 10, 23), value=100)]
    return series.model_dump(mode="json")


def _sge_rows(start, end, *, skip=None, contract="Au99.99", revised=False):
    # 上金所 2026-12-18 日表实测列序。加权均价故意取不同值，防止把均价当收盘。
    rows = [["日期", "合约", "开盘价", "最高价", "最低价", "收盘价", "涨跌（元）", "涨跌幅", "加权平均价"]]
    for offset in range((end - start).days + 1):
        day = end - timedelta(days=offset)
        if day != skip:
            rows.append([day.isoformat(), contract, "100.5" if revised else "100", "101", "99", "100", "0", "0%", "99.8"])
    return "".join(f"<tr><td>{'</td><td>'.join(row)}</td></tr>" for row in rows).encode()


def _direct_source(module, function, kwargs, *, timeout):
    from stock_robot.domains.gold.sources import fetch_source

    return fetch_source(**kwargs)


def test_domestic_increment_verifies_overlap_and_keeps_full_calibration(tmp_path, monkeypatch):
    from stock_robot.domains.gold import sources

    day = NOW.date()
    previous = day - timedelta(days=1)
    full = [[(day - timedelta(days=i)).isoformat(), 100, 100, 99, 101] for i in range(1850, 0, -1)]
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        if "Dailyhq" in url:
            return json.dumps({"time": full}).encode()
        return _sge_rows(day - timedelta(days=18), day)

    monkeypatch.setattr(sources, "_fetch", fetch)
    collector = GoldCollector(tmp_path, sources=["domestic"], request_executor=_direct_source)
    first = collector.collect(now=NOW - timedelta(days=1)).series["domestic"]
    assert record(first).result_state == "complete" and first.as_of == previous
    updated = collector.collect(now=NOW, refresh=True).series["domestic"]
    assert len(calls) == 2 and "quotation_daily_new" in calls[-1]
    assert record(updated).result_state == "complete" and updated.as_of == day
    assert updated.bars[-1].close == 100 and len(updated.bars) == len(full) + 1
    assert updated.metadata["full_checked_at"] == first.fetched_at.isoformat()

    # 价格修订或重叠缺口出现后，必须回到全量接口。不能就地拼接或覆盖完整快照。
    def conflict(url, **kwargs):
        calls.append(url)
        if "Dailyhq" in url:
            raise TimeoutError("敏感参数")
        return _sge_rows(day - timedelta(days=18), day, revised=True)

    monkeypatch.setattr(sources, "_fetch", conflict)
    fallback = collector.collect(now=NOW + timedelta(minutes=1), refresh=True).series["domestic"]
    assert "Dailyhq" in calls[-1]
    assert fallback.status == "stale" and fallback.fetched_at == updated.fetched_at
    assert fallback.bars == updated.bars and record(fallback).result_state == "failed"
    assert record(fallback).sources[0]["error_kind"] == "mismatch"
    assert "敏感参数" not in str(record(fallback))


@pytest.mark.parametrize("recheck", ["timeout", "older", "truncated"])
def test_verified_increment_survives_unsuccessful_recheck(tmp_path, monkeypatch, recheck):
    from stock_robot.domains.gold import sources

    # 12/18 收盘后仅日表先更新至 12/17，其余渠道超时或仍停留在 12/16。
    now = datetime(2026, 12, 18, 10, tzinfo=UTC)
    last = now.date() - timedelta(days=1)
    history = [[(last - timedelta(days=i)).isoformat(), 100, 100, 99, 101] for i in range(1849, 0, -1)]
    initial = True

    def fetch(url, **kwargs):
        if "Dailyhq" in url:
            if initial or recheck == "older":
                return json.dumps({"time": history}).encode()
            if recheck == "truncated":
                return json.dumps({"time": history[-1:]}).encode()
        if "quotation_daily_new" in url:
            return _sge_rows(now.date() - timedelta(days=18), last)
        raise TimeoutError

    monkeypatch.setattr(sources, "_fetch", fetch)
    collector = GoldCollector(tmp_path, sources=["domestic"], request_executor=_direct_source)
    first = collector.collect(now=now - timedelta(days=2)).series["domestic"]
    initial = False
    selected = collector.collect(now=now, refresh=True).series["domestic"]
    assert selected.as_of == last and len(selected.bars) == len(history) + 1
    assert selected.metadata["full_checked_at"] == first.fetched_at.isoformat()
    assert selected.parser == "sge-daily"


def test_domestic_missing_overlap_forces_full_recheck_and_preclose_cache_expires(tmp_path, monkeypatch):
    from stock_robot.domains.gold import sources

    day = NOW.date()
    start = day - timedelta(days=1850)
    history = [[(start + timedelta(days=i)).isoformat(), 100, 100, 99, 101] for i in range(1851)]

    def fetch(url, **kwargs):
        if "Dailyhq" in url:
            return json.dumps({"time": history}).encode()
        return _sge_rows(day - timedelta(days=18), day, skip=day - timedelta(days=2))

    monkeypatch.setattr(sources, "_fetch", fetch)
    collector = GoldCollector(tmp_path, sources=["domestic"], request_executor=_direct_source)
    # 北京时间 15:00 的普通缓存必须在收盘后失效，缺行不能直接续接。
    before = collector.collect(now=NOW - timedelta(hours=3)).series["domestic"]
    assert before.as_of == day - timedelta(days=1)
    verified = collector.collect(now=NOW).series["domestic"]
    assert verified.as_of == day and record(verified).result_state == "complete"
    assert record(verified).sources[0]["error_kind"] == "mismatch"
    assert verified.parser == "sge-json" and len(verified.bars) == len(history)


def test_domestic_cold_start_can_use_daily_table_but_not_another_contract(tmp_path, monkeypatch):
    import requests

    from stock_robot.domains.gold import sources
    from stock_robot.domains.gold.service import GoldService

    day = NOW.date()
    contract = "Au99.99"

    def fetch(url, **kwargs):
        if "Dailyhq" in url:
            raise requests.Timeout("上游敏感参数")
        return _sge_rows(day - timedelta(days=18), day, contract=contract)

    monkeypatch.setattr(sources, "_fetch", fetch)
    collector = GoldCollector(tmp_path, sources=["domestic"], request_executor=_direct_source)
    service = GoldService(config={}, collector=collector)
    payload = service.run(now=NOW, save=False, objective=True)
    assert payload["status"] == "partial"
    assert payload["markets"]["domestic"]["latest_close"] == 100
    assert payload["markets"]["domestic"]["indicators"]["ma20"] is None
    assert payload["sources"][0]["collection_record"]["result_state"] == "partial"
    assert "核心行情" in payload["markdown"].split("##", 1)[0]
    assert "超时" in payload["markdown"] and "敏感参数" not in str(payload)
    contract = "iAu99.99"
    rejected = collector.collect(now=NOW + timedelta(minutes=1), refresh=True).series["domestic"]
    assert rejected.status == "stale" and record(rejected).result_state == "failed"
    assert "校验失败" in record(rejected).error_message


def test_failure_wait_and_force_refresh(tmp_path):
    calls = []

    def fail(*args, **kwargs):
        calls.append(True)
        raise TimeoutError("上游超时")

    collector = GoldCollector(tmp_path, request_executor=fail, sources=["dollar"])
    first = collector.collect(now=NOW).series["dollar"]
    second = collector.collect(now=NOW + timedelta(minutes=29)).series["dollar"]
    assert len(calls) == 1
    assert record(first).result_state == "failed"
    assert record(first).collected_at is None
    assert record(second).cache_status == "cache"
    collector.collect(now=NOW + timedelta(minutes=29), refresh=True)
    assert len(calls) == 2
    collector.collect(now=NOW + timedelta(minutes=60))
    assert len(calls) == 3


def test_concurrent_same_source_uses_one_request(tmp_path):
    start = threading.Barrier(2)
    calls = []

    def execute(module, function, kwargs, *, timeout):
        calls.append(True)
        time.sleep(.2)
        return sample(kwargs["key"])

    def collect():
        collector = GoldCollector(tmp_path, request_executor=execute, sources=["dollar"])
        start.wait(timeout=5)
        return collector.collect(now=NOW).series["dollar"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(lambda _: collect(), range(2)))
    assert len(calls) == 1
    assert all(value.as_of == date(2026, 10, 23) for value in values)
    assert {record(value).cache_status for value in values} == {"live", "cache"}


def full_series():
    series = GoldSeries.model_validate(sample("dollar"))
    series.observations = [GoldObservation(observation_date=NOW.date() - timedelta(days=i), value=100 + i / 100)
                           for i in range(2200, 0, -1)]
    return series


def test_legacy_complete_snapshot_survives_first_partial_refresh(tmp_path):
    def partial(*args, **kwargs):
        result = sample("dollar")
        result["observations"][0]["observation_date"] = (NOW.date() - timedelta(days=1)).isoformat()
        return result
    collector = GoldCollector(tmp_path, request_executor=partial, sources=["dollar"])
    path = collector._cache_path("dollar")
    path.parent.mkdir(parents=True)
    old = full_series()
    expires = NOW + timedelta(hours=2)
    path.write_text(json.dumps({"expires_at": expires.isoformat(), "series": old.model_dump(mode="json")}), encoding="utf-8")
    current = collector.collect(now=NOW + timedelta(minutes=1), refresh=True).series["dollar"]
    assert record(current).result_state == "partial"
    saved = json.loads(collector._snapshot_path("dollar", "last_complete").read_text(encoding="utf-8"))
    assert len(saved["series"]["observations"]) == 2200
    assert saved["expires_at"] == expires.isoformat()


def test_complete_partial_failure_recovery_preserves_complete_snapshot(tmp_path):
    response = {"value": lambda *a, **k: full_series().model_dump(mode="json")}
    def execute(*args, **kwargs):
        return response["value"](*args, **kwargs)
    collector = GoldCollector(tmp_path, request_executor=execute, sources=["dollar"])
    first = collector.collect(now=NOW).series["dollar"]
    assert record(first).result_state == "complete"
    def shortened(*args, **kwargs):
        value = full_series()
        value.observations = value.observations[-900:]
        return value.model_dump(mode="json")
    response["value"] = shortened
    partial = collector.collect(now=NOW + timedelta(minutes=1), refresh=True).series["dollar"]
    assert record(partial).result_state == "partial"
    saved = json.loads(collector._snapshot_path("dollar", "last_complete").read_text(encoding="utf-8"))
    assert len(saved["series"]["observations"]) == 2200
    def fail(*args, **kwargs):
        raise TimeoutError("上游超时")
    response["value"] = fail
    failed = collector.collect(now=NOW + timedelta(minutes=2), refresh=True).series["dollar"]
    assert failed.status == "stale"
    assert record(failed).error_kind == "timeout"
    assert failed.as_of == first.as_of
    response["value"] = lambda *a, **k: full_series().model_dump(mode="json")
    recovered = collector.collect(now=NOW + timedelta(minutes=3), refresh=True).series["dollar"]
    assert recovered.status == "ok"
    assert record(recovered).result_state == "complete"
    assert not collector._snapshot_path("dollar", "last_attempt").exists()


def test_unexpected_source_exception_keeps_cached_reference(tmp_path, monkeypatch):
    collector = GoldCollector(
        tmp_path, request_executor=lambda *a, **k: full_series().model_dump(mode="json"), sources=["dollar"],
    )
    first = collector.collect(now=NOW).series["dollar"]
    def boom(*args, **kwargs):
        raise RuntimeError("意外错误")
    monkeypatch.setattr(collector, "_collect_source", boom)
    failed = collector.collect(now=NOW + timedelta(minutes=1)).series["dollar"]
    assert failed.status == "stale"
    assert record(failed).error_kind == "unexpected"
    assert failed.as_of == first.as_of


def test_corrupt_but_valid_json_snapshot_is_revalidated(tmp_path):
    calls = []
    def execute(*a, **k):
        calls.append(True)
        return sample("dollar")
    collector = GoldCollector(tmp_path, request_executor=execute, sources=["dollar"])
    saved = full_series()
    saved.collection_record = make_record(saved.source, "complete", collected_at=saved.fetched_at)
    saved.observations.append(saved.observations[-1])
    collector._write_cache("dollar", saved, NOW)
    result = collector.collect(now=NOW).series["dollar"]
    assert calls == [True]
    assert record(result).result_state == "partial"


def test_conflicting_rows_and_failure_record_are_not_cached(tmp_path, monkeypatch):
    collector = GoldCollector(tmp_path, sources=["dollar"])
    value = GoldSeries.model_validate(sample("dollar"))
    failure = make_record(value.source, "failed", error_kind="timeout", error_message="失败")
    monkeypatch.setattr(collector, "_request", lambda *args: CollectionResult(rows=[value], record=failure))
    result = collector.collect(now=NOW).series["dollar"]
    assert record(result).error_kind == "contract_error"
    assert not list(tmp_path.rglob("*.json"))


def test_unwritable_cache_does_not_block_live_source(tmp_path, monkeypatch):
    from pathlib import Path
    original = Path.mkdir
    def guarded(path, *args, **kwargs):
        if path.name == "cache":
            raise PermissionError("不可写")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "mkdir", guarded)
    collector = GoldCollector(tmp_path, request_executor=lambda *a, **k: sample("dollar"), sources=["dollar"])
    value = collector.collect(now=NOW).series["dollar"]
    assert value.status == "ok"
    assert record(value).result_state == "partial"
    assert "缓存不可用" in " ".join(value.notes)


def test_older_request_cannot_overwrite_newer_success_or_failure(tmp_path):
    def execute(module, function, kwargs, *, timeout):
        value = sample("dollar")
        value["fetched_at"] = kwargs["now_iso"]
        return value
    collector = GoldCollector(tmp_path, request_executor=execute, sources=["dollar"])
    collector.collect(now=NOW + timedelta(minutes=1), refresh=True)
    path = collector._cache_path("dollar")
    newer = json.loads(path.read_text(encoding="utf-8"))["series"]["fetched_at"]
    collector.collect(now=NOW, refresh=True)
    assert json.loads(path.read_text(encoding="utf-8"))["series"]["fetched_at"] == newer
    other = GoldCollector(tmp_path / "other", sources=["dollar"])
    failure = make_record("美联储 H.10", "failed", error_kind="timeout")
    other._write_attempt("dollar", failure, NOW + timedelta(minutes=1))
    other._write_attempt("dollar", failure, NOW)
    attempt = json.loads(other._snapshot_path("dollar", "last_attempt").read_text(encoding="utf-8"))
    assert attempt["attempted_at"] == (NOW + timedelta(minutes=1)).isoformat()


def test_newer_success_is_not_hidden_by_old_attempt(tmp_path):
    calls = []
    def execute(*a, **k):
        calls.append(True)
        return sample("dollar")
    collector = GoldCollector(tmp_path, request_executor=execute, sources=["dollar"])
    collector.collect(now=NOW)
    old_failure = make_record("美联储 H.10", "failed", error_kind="timeout")
    collector._atomic_json(collector._snapshot_path("dollar", "last_attempt"), {
        "attempted_at": (NOW - timedelta(minutes=1)).isoformat(), "record": old_failure.model_dump(mode="json"),
    })
    result = collector.collect(now=NOW + timedelta(minutes=1)).series["dollar"]
    assert calls == [True]
    assert result.status == "ok"
    assert record(result).cache_status == "cache"


def test_failure_wait_starts_when_request_finishes(tmp_path):
    def slow_failure(*args, **kwargs):
        time.sleep(.15)
        raise TimeoutError("上游超时")
    collector = GoldCollector(tmp_path, request_executor=slow_failure, sources=["dollar"])
    collector.collect(now=NOW)
    value = json.loads(collector._snapshot_path("dollar", "last_attempt").read_text(encoding="utf-8"))
    attempted = datetime.fromisoformat(value["attempted_at"])
    assert (attempted - NOW).total_seconds() >= .1


def test_cross_process_lock_wait_respects_total_budget(tmp_path):
    from pathlib import Path

    calls = []
    collector = GoldCollector(tmp_path, rules=GoldRules(total_timeout_seconds=.2),
                              request_executor=lambda *a, **k: calls.append(True), sources=["dollar"])
    path = collector._cache_path("dollar")
    path.parent.mkdir(parents=True)
    ready, release = tmp_path / "ready", tmp_path / "release"
    program = """\
import sys, time
from pathlib import Path
from filelock import FileLock
with FileLock(sys.argv[1]):
    Path(sys.argv[2]).touch()
    end = time.monotonic() + 10
    while not Path(sys.argv[3]).exists() and time.monotonic() < end:
        time.sleep(.02)
"""
    process = subprocess.Popen([sys.executable, "-c", program, str(path) + ".lock", str(ready), str(release)])
    try:
        end = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < end:
            time.sleep(.02)
        assert ready.exists(), "子进程未获取来源锁"
        started = time.monotonic()
        value = collector.collect(now=NOW).series["dollar"]
        assert time.monotonic() - started < 1.5
        assert record(value).error_kind == "timeout"
        assert calls == []
    finally:
        Path(release).touch()
        process.wait(timeout=10)
