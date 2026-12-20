from datetime import date, timedelta

import pytest

from stock_robot.data.schemas import (
    AnalysisTarget,
    IndexAnalysisContext,
    IndexPriceData,
)
from stock_robot.domains.index.analysis.performance import IndexPerformanceAnalyzer
from stock_robot.domains.index.analysis.technical import IndexTechnicalAnalyzer


def context():
    return IndexAnalysisContext(
        target=AnalysisTarget(
            target_type="index", symbol="000300", name="沪深300", index_style="broad"
        ),
        price_data=[
            IndexPriceData(
                symbol="000300",
                trade_date=date(2026, 1, 1) + timedelta(days=i),
                open=100 + i,
                close=101 + i,
                high=102 + i,
                low=99 + i,
                volume=1,
            )
            for i in range(100)
        ],
    )


def test_trend_strength_and_volatility_are_separate():
    m = IndexTechnicalAnalyzer().analyze(context()).metrics
    assert m["adx_14"] == 100
    assert m["atr_20"] > 0
    assert m["direction_medium"]


def test_windows_do_not_annualize_short_sample():
    m = IndexPerformanceAnalyzer().analyze(context()).metrics
    assert [w["period"] for w in m["windows"]] == ["1m", "3m", "12m", "36m", "60m"]
    assert m["windows"][0]["annualized_volatility_pct"] is None


def test_collection_deadline_terminates_worker():
    import time

    from stock_robot.domains.index.collection_budget import collect_bounded
    started = time.monotonic()
    result = collect_bounded(context().target, budget=0.01, cache_requests=False)
    assert time.monotonic() - started < 5
    assert result.price_data == []
    assert any("预算" in note for note in result.risk_flags)


def test_holiday_gap_does_not_suppress_volatility():
    ctx = context()
    for p in ctx.price_data[70:]:
        p.trade_date += timedelta(days=7)
    m = IndexPerformanceAnalyzer().analyze(ctx).metrics
    assert m["windows"][-1]["annualized_volatility_pct"] is not None
    assert any("节假日" in note for note in m["windows"][-1]["notes"])


def test_budget_recovers_checkpoint_and_marks_unfinished(mocker, tmp_path):
    import json
    import subprocess
    from pathlib import Path

    from stock_robot.data.collection_state import make_record
    from stock_robot.domains.index.collection_budget import collect_bounded
    saved = context()
    saved.collection_records["index_price"] = make_record("test", "complete")
    process = mocker.Mock()
    process.returncode = -9
    process.poll.return_value = None
    def communicate(payload, timeout):
        if payload:
            output = Path(json.loads(payload)["output"])
            part = output.with_suffix(".part")
            part.write_text(saved.model_dump_json(), encoding="utf-8")
            part.replace(output)
        raise subprocess.TimeoutExpired("test", timeout)
    process.communicate.side_effect = communicate
    mocker.patch("stock_robot.domains.index.collection_budget.subprocess.Popen", return_value=process)
    progress = []
    observe = mocker.patch("stock_robot.data.collection_health.observe")
    result = collect_bounded(saved.target, budget=0.1, on_progress=lambda *event: progress.append(event))
    assert {call.args[2] for call in observe.call_args_list} == set(result.collection_records) - {"index_price"}
    assert all(call.args[4] == 0.1 for call in observe.call_args_list)
    assert result.price_data == saved.price_data
    assert result.collection_records["index_price"].result_state == "complete"
    assert result.collection_records["index_macro"].error_kind == "timeout"
    assert progress
    process.kill.assert_called_once()
    process.wait.assert_called_once()


@pytest.mark.parametrize("has_snapshot", [False, True])
@pytest.mark.parametrize("failure", ["timeout", "exception", "empty"])
def test_slow_valuation_leaves_macro_and_news_available(monkeypatch, has_snapshot, failure):
    from datetime import datetime
    from threading import Event

    from stock_robot.data.base import CollectionResult
    from stock_robot.data.collection_state import make_record
    from stock_robot.data.schemas import IndexValuationData, MacroContext, NewsData
    from stock_robot.domains.index.collector import IndexDataCollector

    blocked = Event()
    ctx = context()
    day = ctx.price_data[-1].trade_date
    collector = IndexDataCollector(isolate_requests=False, stage_budget=0.25)
    sampled_at = datetime.now().astimezone() - timedelta(hours=1)
    snapshot = IndexValuationData(symbol=ctx.target.symbol, date=day, pe_snapshot=13.79,
                                 pe_snapshot_as_of=day, pb=1.28, pb_as_of=day, valuation_valid=False)

    def fetch(symbol, *, data_type, **kwargs):
        if data_type == "index_valuation":
            if kwargs.get("current_only"):
                return CollectionResult([snapshot] if has_snapshot else [],
                                        make_record("官方当前估值", "partial", collected_at=sampled_at))
            if failure == "timeout":
                blocked.wait(3)
            elif failure == "exception":
                raise RuntimeError("历史估值不可用")
        if data_type == "index_price":
            return CollectionResult(ctx.price_data)
        if data_type == "index_macro":
            return CollectionResult([MacroContext(symbol=symbol, fetch_date=day, pmi=50)])
        if data_type == "index_sentiment":
            return CollectionResult([NewsData(symbol=symbol, date=day, headlines=["市场新闻"])])
        return CollectionResult([])

    monkeypatch.setattr(collector, "_fetch_result", fetch)
    progress = []
    try:
        result = collector.collect(ctx.target, on_progress=lambda *event: progress.append(event[-1]))
    finally:
        blocked.set()
    record = result.collection_records["index_valuation"]
    assert record.result_state == ("partial" if has_snapshot else "failed")
    if failure == "timeout":
        assert record.error_kind == "timeout"
    if has_snapshot:
        assert result.valuation_data is not None
        assert result.valuation_data.pb == 1.28 and result.valuation_data.pe_snapshot == 13.79
        assert result.valuation_data.date == day
        assert result.valuation_data.pe_ttm is result.valuation_data.pe_percentile is None
        assert record.source == "官方当前估值" and record.collected_at == sampled_at
        if failure == "timeout":
            assert result.valuation_data is not snapshot
    else:
        assert result.valuation_data is None
    assert result.macro is not None and result.macro.pmi == 50
    assert result.news_items[0]["title"] == "市场新闻"
    if failure == "timeout":
        assert progress.index("采集宏观数据") < progress.index("采集估值数据")
        assert progress.index("采集资金流向数据") < progress.index("采集估值数据")


def test_pb_history_is_independent_of_missing_pe():
    from stock_robot.data.schemas import IndexValuationData
    from stock_robot.domains.index.analysis.valuation import IndexValuationAnalyzer
    ctx = context()
    ctx.valuation_data = IndexValuationData(symbol="000300", date=date(2026, 10, 28), pb=1.36, pb_percentile=25, pb_sample_count=300, valuation_valid=False)
    result = IndexValuationAnalyzer().analyze(ctx)
    assert result.metrics["pb_percentile"] == 25
    assert result.metrics["pe_percentile"] is None


def test_new_official_route_has_split_timeout(mocker, tmp_path):
    from stock_robot.domains.index.valuation_data import StrategyValuationProvider
    response = mocker.Mock()
    response.json.return_value = {"data": []}
    request = mocker.patch("requests.get", return_value=response)
    provider = StrategyValuationProvider(tmp_path / "cache.db", request_timeout=(5, 10))
    assert provider._get_json("https://example.invalid", {"a": 1}) == {"data": []}
    request.assert_called_once_with("https://example.invalid", params={"a": 1}, timeout=(5, 10))
    # 既有策略未传新参数时保持原有12秒超时。
    legacy = StrategyValuationProvider(tmp_path / "legacy.db")
    assert legacy.timeout == 12 and legacy.request_timeout is None

def test_invalid_ohlc_cannot_create_out_of_range_position():
    ctx = context()
    for row in ctx.price_data:
        assert isinstance(row, IndexPriceData)
        row.high = row.close - 1
    result = IndexTechnicalAnalyzer().analyze(ctx)
    assert result.metrics['price_position_pct'] is None
    assert result.metrics['year_high'] is None


def test_old_invalid_ohlc_does_not_block_latest_continuous_indicators():
    ctx = context()
    old = ctx.price_data[0]
    assert isinstance(old, IndexPriceData)
    old.high = 0
    metrics = IndexTechnicalAnalyzer().analyze(ctx).metrics
    assert metrics["adx_14"] == 100
    assert metrics["atr_20"] == 3
    assert metrics["year_high"] is None

    latest = ctx.price_data[-1]
    assert isinstance(latest, IndexPriceData)
    latest.high = 0
    metrics = IndexTechnicalAnalyzer().analyze(ctx).metrics
    assert metrics["adx_14"] is None
    assert metrics["atr_20"] is None


def test_wide_index_needs_no_artificial_benchmark():
    result = IndexPerformanceAnalyzer().analyze(context())
    assert result.status == 'ok'
    assert '基准行情不可用' not in result.summary


def test_strategy_official_rolling_pe_without_enough_history(mocker, tmp_path):
    from stock_robot.domains.index.valuation_data import StrategyValuationProvider
    provider = StrategyValuationProvider(tmp_path / 'provider.db')
    mocker.patch.object(provider, 'fetch_official_history', return_value=[{'indexCode':'000922','tradeDate':'20261028','close':100,'peg':12}])
    mocker.patch.object(provider, '_factsheet', return_value={})
    mocker.patch.object(provider, '_current_pb', return_value={})
    result=provider.fetch('000922',end=date(2026,10,29))
    assert result is not None
    assert result.pe_ttm == 12
    assert result.pe_percentile is None


def test_request_cache_reuses_success_and_preserves_it_on_failure(mocker, tmp_path):
    from datetime import UTC, datetime

    from stock_robot.data.base import CollectionResult
    from stock_robot.data.collection_state import make_record
    from stock_robot.domains.index.request_cache import IndexRequestCache
    mocker.patch("stock_robot.domains.index.request_cache.market_now", return_value=datetime(2026, 4, 10, 10, tzinfo=UTC))
    cache = IndexRequestCache(tmp_path / "cache.db")
    adapter = mocker.Mock()
    adapter.fetch_result.return_value = CollectionResult(context().price_data)
    first = cache.fetch_cached(adapter, "000300", "index_price", index_style="broad")
    assert cache.fetch_cached(adapter, "000300", "index_price", index_style="broad").rows == first.rows
    assert adapter.fetch_result.call_count == 1
    with cache.cache._get_conn() as connection:
        connection.execute("UPDATE cache SET created_at=created_at-90000 WHERE date_key='status'")
    adapter.fetch_result.return_value = CollectionResult([], make_record(
        "指数日线", "failed", error_kind="timeout", error_message="请求超时"))
    for _ in range(2):
        old = cache.fetch_cached(adapter, "000300", "index_price", index_style="broad")
        assert old.rows == first.rows
        assert old.record and first.record and old.record.cache_status == "stale"
        assert old.record.collected_at == first.record.collected_at
        assert old.record.error_kind == "timeout" and "请求超时" in old.record.error_message
    assert adapter.fetch_result.call_count == 2
    assert cache.cache.get_entry("index_price", "000300:broad", "last-success") is not None
    with cache.cache._get_conn() as connection:
        assert connection.execute("SELECT ttl_seconds FROM cache WHERE date_key='status'").fetchone()[0] == 300

def test_official_factsheet_samples_preserve_pb_and_basis():
    from pathlib import Path

    from stock_robot.domains.index.valuation_factsheet import parse_factsheet_text
    # 来源：中证/国证官方单张；2026-10-29采样，2026-09-30月末，两页PDF提取文本。
    # 保留真实列错位布局，不使用理想化PE/PB JSON代替原始解析样本。
    resource = Path(__file__).resolve().parents[3] / 'resources' / 'index'
    for filename, symbol, provider, pe, pb in [
        ('csi-000300-valuation-factsheet-20260930.txt','000300','csi',13.15,1.36),
        ('cni-399006-valuation-factsheet-20260930.txt','399006','cni',31.28,5.2),
    ]:
        result = parse_factsheet_text((resource / filename).read_text(encoding='utf-8'),symbol,provider,date(2026,10,29))
        assert result['pb'] == pb
        assert result['pe_snapshot'] == pe
        assert result['as_of'] == date(2026,9,30)


def test_source_error_remains_diagnostic(mocker, tmp_path):
    from stock_robot.domains.index.valuation_data import StrategyValuationProvider
    provider=StrategyValuationProvider(tmp_path/'source.db')
    mocker.patch.object(provider,'fetch_official_history',return_value=[])
    mocker.patch.object(provider,'_factsheet',side_effect=TimeoutError('oss-ch.csindex.com.cn read timeout=10'))
    result=provider.fetch('000300',end=date(2026,10,29))
    assert result is not None
    assert any('TimeoutError' in note and 'read timeout=10' in note for note in result.valuation_notes)


def test_performance_includes_three_and_five_year_windows():
    prices = [IndexPriceData(symbol="000300", trade_date=date(2021, 1, 1) + timedelta(days=30*i),
             open=100+i, high=101+i, low=99+i, close=100+i, volume=1) for i in range(61)]
    target = AnalysisTarget(target_type="index", symbol="000300", name="沪深300", market="a-shares", index_style="broad")
    result = IndexPerformanceAnalyzer().analyze(IndexAnalysisContext(target=target, price_data=[*prices]))
    windows = {w["period"]: w for w in result.metrics["windows"]}
    assert {"36m", "60m"} <= windows.keys()
    assert windows["60m"]["return_pct"] == pytest.approx(60)
    assert "历史不足完整窗口" in windows["60m"]["notes"]
