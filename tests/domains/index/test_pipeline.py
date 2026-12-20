"""指数管道测试"""
from unittest.mock import Mock, patch

import pytest

from stock_robot.data.schemas import AnalysisTarget, IndexAnalysisContext
from stock_robot.domains.index.pipeline import IndexPipeline


@pytest.fixture
def mock_pipeline():
    with patch("stock_robot.domains.index.pipeline.IndexDataCollector"), \
         patch("stock_robot.domains.index.pipeline.IndexReportBuilder"):
        pipeline = IndexPipeline()
        yield pipeline


@pytest.mark.parametrize("refresh_failed", [True, False])
def test_reference_prices_do_not_drive_analysis(mocker, refresh_failed):
    from datetime import datetime, timedelta

    from stock_robot.data.collection_state import make_record
    from stock_robot.data.schemas import IndexClosePriceData

    pipeline = IndexPipeline(llm_enabled=False)
    target = AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad")
    end = datetime.now().astimezone().date() - timedelta(days=1 if refresh_failed else 50)
    prices = [IndexClosePriceData(symbol="000300", trade_date=end - timedelta(days=i), close=100)
              for i in range(90)]
    record = make_record("官方历史", "partial" if refresh_failed else "complete",
                         cache_status="stale" if refresh_failed else "live")
    ctx = IndexAnalysisContext(target=target, price_data=[*prices], collection_records={"index_price": record})
    mocker.patch.object(pipeline._collector, "collect", return_value=ctx)
    report, = pipeline.run([target]).reports
    assert report.overview["latest_close"] is None and report.tag_technical is None
    assert report.section_technical["status"] == "unavailable"
    assert report.section_performance and report.section_performance["status"] == "unavailable"
    assert str(end) in str(report.data_quality)
    assert ctx.price_data == prices


class TestIndexPipeline:
    def test_run_calls_on_progress_during_analysis(self):
        calls_record = []

        def track(stage, current, total, label):
            calls_record.append((stage, current, total, label))

        with patch("stock_robot.domains.index.pipeline.IndexDataCollector"), \
             patch("stock_robot.domains.index.pipeline.IndexReportBuilder"):
            pipeline = IndexPipeline()
            target = AnalysisTarget(
                target_type="index", symbol="000300",
                name="沪深300", market="a-shares", index_style="broad"
            )
            pipeline.run([target], on_progress=track)

        # broad 有 6 个分析模块
        analyze_calls = [c for c in calls_record if c[0] == "analyze"]
        assert len(analyze_calls) == 6
        for i, (_, current, total, _) in enumerate(analyze_calls):
            assert current == i + 1
            assert total == 6

    @pytest.mark.parametrize("index_style,expected_count", [
        ("broad", 6),
        ("sector", 5),
        ("overseas", 5),
    ])
    def test_analysis_modules_filtered_by_index_style(self, index_style, expected_count):
        with patch("stock_robot.domains.index.pipeline.IndexDataCollector"), \
             patch("stock_robot.domains.index.pipeline.IndexReportBuilder"):
            pipeline = IndexPipeline()
            target = AnalysisTarget(
                target_type="index", symbol="000300",
                name="test", market="a-shares", index_style=index_style
            )
            calls_record = []

            def track(stage, current, total, label):
                calls_record.append((stage, current, total, label))

            pipeline.run([target], on_progress=track)

        analyze_calls = [c for c in calls_record if c[0] == "analyze"]
        assert len(analyze_calls) == expected_count


def test_non_strategy_etf_request_collects_and_displays_prices(monkeypatch):
    from datetime import date

    from stock_robot.data.schemas import IndexPriceData
    from stock_robot.domains.index.analysis.performance import IndexPerformanceAnalyzer
    from stock_robot.domains.index.build_single import IndexReportBuilder
    from stock_robot.domains.index.collector import collect_etf_prices
    class Provider:
        def fetch_etf_prices(self, symbol):
            return [IndexPriceData(symbol=symbol, trade_date=date(2026, 1, d),
                    open=1, high=1.1, low=1, close=c, volume=1) for d,c in [(2,1),(3,1.1)]]
    target = AnalysisTarget(target_type="index", symbol="000300", name="沪深300", market="a-shares", index_style="broad", requested_instrument={"symbol":"510300"})
    ctx = IndexAnalysisContext(target=target, requested_instrument=target.requested_instrument,
        price_data=[*Provider().fetch_etf_prices("000300")])
    collect_etf_prices(ctx, Provider())
    assert ctx.etf_prices[-1].close == 1.1
    result = IndexPerformanceAnalyzer().analyze(ctx)
    assert result.metrics["etf_symbol"] == "510300"
    assert result.metrics["etf_return_pct"] == pytest.approx(10)
    report = IndexReportBuilder().build(ctx, [result])
    assert report.section_performance is not None
    assert report.section_performance["display"]["etf_rows"]


def test_hk_missing_price_is_an_error_without_report():
    target = AnalysisTarget(target_type="index", symbol="HSI", name="恒生指数", market="hk", index_style="overseas")
    pipeline = IndexPipeline()
    pipeline._collector = Mock()
    pipeline._collector.collect.return_value = IndexAnalysisContext(target=target)
    result = pipeline.run([target])
    assert not result.reports
    assert result.errors and "行情" in result.errors[0]


def test_global_compare_uses_common_end_and_keeps_market_sessions():
    from datetime import UTC, date, datetime

    from stock_robot.data.schemas import (
        AnalysisTarget,
        IndexAnalysisContext,
        IndexClosePriceData,
    )
    from stock_robot.domains.index.build_compare import (
        build_global_comparison,
    )

    contexts = []
    for symbol in ("000300", "SPX", "N225", "KOSPI", "FTSE", "SX5E"):
        dates = [(date(2025, 12, 2), 100), (date(2026, 12, 2), 110), (date(2026, 12, 3), 500)]
        if symbol == "N225":
            dates.append((date(2026, 6, 1), 55))
        contexts.append(IndexAnalysisContext(target=AnalysisTarget(
            target_type="index", symbol=symbol, name=symbol,
        ), price_data=[IndexClosePriceData(symbol=symbol, trade_date=day, close=value)
                       for day, value in dates]))
    result = build_global_comparison(contexts, as_of=datetime(2026, 12, 3, 19, tzinfo=UTC))
    assert result is not None and result.comparison_end == "2026-12-02"
    row = next(r for r in result.rows if r["symbol"] == "N225" and r["period"] == "12m")
    assert row["sample_count"] == 3 and row["max_drawdown_pct"] == pytest.approx(-45.0)
    assert row["return_pct"] == pytest.approx(10)
    assert sum(r["coverage"] == "partial" for r in result.rows) == 6
