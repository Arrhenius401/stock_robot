"""采集预算、独立缓存和失败旧值的集成回归。"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

from stock_robot.data.schemas import DataCollectionRecord
from stock_robot.domains.gold.data import GoldCollector
from stock_robot.domains.gold.models import GoldObservation, GoldSeries
from stock_robot.domains.gold.sources import empty_series

NOW = datetime(2026, 10, 26, 10, tzinfo=UTC)


def record(series: GoldSeries) -> DataCollectionRecord:
    assert series.collection_record is not None
    return series.collection_record


def good_executor(module, function, kwargs, *, timeout):
    series = empty_series(kwargs['key'], NOW, '')
    series.status, series.error = 'ok', None
    series.observations = [GoldObservation(observation_date=date(2026,10,23), value=100)]
    return series.model_dump(mode='json')


def test_cache_reuses_valid_and_refresh_bypasses(tmp_path):
    calls = []
    def execute(*args, **kwargs):
        calls.append(args[2]['key'])
        return good_executor(*args, **kwargs)
    collector = GoldCollector(tmp_path, request_executor=execute, sources=['dollar'])
    first = collector.collect(now=NOW)
    expires_at = json.loads(collector._snapshot_path('dollar', 'latest').read_text(encoding='utf-8'))['expires_at']
    second = collector.collect(now=NOW+timedelta(minutes=20))
    assert len(calls) == 1
    assert second.series['dollar'].as_of == first.series['dollar'].as_of
    assert record(second.series['dollar']).result_state == 'partial'
    assert json.loads(collector._snapshot_path('dollar', 'latest').read_text(encoding='utf-8'))['expires_at'] == expires_at
    collector.collect(now=NOW+timedelta(minutes=31))
    assert len(calls) == 2
    collector.collect(now=NOW+timedelta(minutes=32), refresh=True)
    assert len(calls) == 3
    assert not (tmp_path/'radar').exists()


def test_expired_failure_keeps_observation_and_fetch_date(tmp_path):
    collector = GoldCollector(tmp_path, request_executor=good_executor, sources=['dollar'])
    first = collector.collect(now=NOW)
    def fail(*args, **kwargs):
        raise RuntimeError('网络失效')
    collector.request_executor = fail
    second = collector.collect(now=NOW+timedelta(days=1))
    assert second.series['dollar'].status == 'stale'
    assert second.series['dollar'].as_of == date(2026,10,23)
    assert second.series['dollar'].fetched_at == first.series['dollar'].fetched_at
    assert record(second.series['dollar']).error_kind == 'fetch_failed'
    assert '网络失效' not in (second.series['dollar'].error or '')


def test_real_process_timeout_leaves_no_child():
    import multiprocessing

    import pytest

    from stock_robot.domains.radar.provider_request import (
        ProviderRequestError,
        bounded_provider_call,
    )
    before = {child.pid for child in multiprocessing.active_children()}
    with pytest.raises(ProviderRequestError):
        bounded_provider_call('time','sleep',args=(10,),timeout=.05)
    assert {child.pid for child in multiprocessing.active_children()} == before


def test_future_and_wrong_identity_not_cached(tmp_path):
    def wrong(*args, **kwargs):
        result = good_executor(*args, **kwargs)
        result['key'] = 'international'
        return result
    result = GoldCollector(tmp_path,request_executor=wrong,sources=['dollar']).collect(now=NOW)
    assert result.series['dollar'].status == 'unavailable'
    assert not [path for path in tmp_path.rglob('*.json') if not path.name.endswith('-last_attempt.json')]
    assert len(list(tmp_path.rglob('*-last_attempt.json'))) == 1


def test_parallel_reports_share_three_request_slots(tmp_path):
    lock = threading.Lock()
    active = maximum = 0
    def execute(*args, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        try:
            time.sleep(.03)
            return good_executor(*args, **kwargs)
        finally:
            with lock:
                active -= 1
    collectors = [GoldCollector(tmp_path / str(i), request_executor=execute,
                               sources=['dollar', 'fx', 'holdings']) for i in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda collector: collector.collect(now=NOW), collectors))
    assert len(results) == 2 and active == 0
    assert maximum <= 3
