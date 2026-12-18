"""Phase 1 专用路径的结果契约边界。"""
from datetime import datetime

import pytest

from stock_robot.core.config import Config
from stock_robot.core.pipeline import Pipeline
from stock_robot.core.registry import Registry
from stock_robot.data.base import CollectionResult, DataSource
from stock_robot.data.providers.hk_news import HK_TZ
from stock_robot.data.schemas import DataCollectionRecord, ValuationData


class ResultSource(DataSource):
    def __init__(self, market, kind, result):
        self.market, self.kind, self.result = market, kind, result

    def supports(self, market, data_type):
        return (market, data_type) == (self.market, self.kind)

    def fetch(self, symbol, **kwargs):
        raise AssertionError("必须使用 fetch_result")

    def fetch_result(self, symbol, **kwargs):
        return self.result


def make_pipeline(tmp_path, mocker, market, kind, result):
    mocker.patch("stock_robot.core.pipeline.time.sleep")
    registry = Registry()
    registry.register_data_source(ResultSource(market, kind, result))
    return Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)


@pytest.mark.parametrize("row", [
    ValuationData(symbol="000001", date=datetime.now(HK_TZ).date(), pe_ttm=float("nan")),
    ValuationData(symbol="000002", date=datetime.now(HK_TZ).date(), pe_ttm=10),
])
def test_failed_a_valuation_does_not_write_cache(tmp_path, mocker, row):
    pipe = make_pipeline(tmp_path, mocker, "a-shares", "valuation", CollectionResult([row]))
    ctx = pipe.collect("000001", "测试", data_types=["valuation"])
    assert ctx.collection_records["valuation"].result_state == "failed"
    assert pipe._cache.get_stale("valuation", "000001", "latest") is None


@pytest.mark.parametrize("row", [
    ValuationData(symbol="000001", date=datetime.now(HK_TZ).date(), pe_ttm=float("nan")),
    ValuationData(symbol="000002", date=datetime.now(HK_TZ).date(), pe_ttm=10),
])
def test_invalid_valuation_retry_waits_one_second(tmp_path, mocker, row):
    pipe = make_pipeline(tmp_path, mocker, "a-shares", "valuation", CollectionResult([row]))
    sleep = mocker.patch("stock_robot.core.pipeline.time.sleep")
    ctx = pipe.collect("000001", "测试", data_types=["valuation"])
    assert ctx.collection_records["valuation"].result_state == "failed"
    assert sleep.call_args_list.count(mocker.call(1)) == 1


def test_failed_hk_valuation_not_masked_by_old_component_merge(tmp_path, mocker):
    now = datetime.now(HK_TZ).date()
    old = ValuationData(symbol="00700.HK", date=now, pb=1, ps_ttm=2, ps_as_of=now,
                        ps_source="东方财富港股估值对比")
    new = ValuationData(symbol=old.symbol, date=now, pb=2, cache_degraded=True,
                        failed_components=["comparison"])
    pipe = make_pipeline(tmp_path, mocker, "hk", "valuation", CollectionResult([new, new]))
    pipe._set_cache(old.symbol, "valuation", [old])
    ctx = pipe.collect(old.symbol, "测试", market="hk", data_types=["valuation"], refresh_cache=True)
    assert ctx.collection_records["valuation"].result_state != "partial"
    cached = pipe._get_stale_cached(old.symbol, "valuation")
    assert cached is not None and cached[0].pb == 1


def test_hk_valuation_can_fill_missing_facts_from_old_ps(tmp_path, mocker):
    now = datetime.now(HK_TZ).date()
    old = ValuationData(symbol="00700.HK", date=now, ps_ttm=2, ps_as_of=now,
                        ps_source="东方财富港股估值对比")
    new = ValuationData(symbol=old.symbol, date=now, cache_degraded=True,
                        failed_components=["comparison"])
    pipe = make_pipeline(tmp_path, mocker, "hk", "valuation", CollectionResult([new]))
    pipe._set_cache(old.symbol, "valuation", [old])
    ctx = pipe.collect(old.symbol, "测试", market="hk", data_types=["valuation"], refresh_cache=True)
    assert ctx.valuation_data is not None and ctx.valuation_data.ps_ttm == 2
    assert ctx.collection_records["valuation"].result_state == "partial"


def test_failed_diagnostic_has_no_collected_time(tmp_path, mocker):
    diagnostic = DataCollectionRecord(source="来源", collected_at=datetime.now(HK_TZ),
                                      error_kind="timeout", error_message="请求超时")
    pipe = make_pipeline(tmp_path, mocker, "hk", "valuation", CollectionResult([], diagnostic))
    ctx = pipe.collect("00700.HK", "测试", market="hk", data_types=["valuation"])
    record = ctx.collection_records["valuation"]
    assert record.result_state == "failed"
    assert record.error_kind == "timeout"
    assert record.collected_at is None
