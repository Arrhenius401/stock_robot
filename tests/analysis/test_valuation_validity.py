"""估值适用性回归：异常快照不能借残留充实数据获得加分。"""
from datetime import UTC, date, datetime, timedelta

import pytest

from stock_robot.analysis.scorers.bank import BankScorer
from stock_robot.analysis.scorers.cyclical import CyclicalScorer
from stock_robot.analysis.scorers.general import GeneralScorer
from stock_robot.analysis.valuation import ValuationAnalyzer
from stock_robot.analysis.valuation_rules import valuation_evidence
from stock_robot.data.processing.enrichers.industry_enricher import IndustryEnricher
from stock_robot.data.processing.enrichers.valuation_enricher import ValuationEnricher
from stock_robot.data.schemas import (
    AnalysisContext,
    DailyValuationPoint,
    DataCollectionRecord,
    DimensionSufficiency,
    EnrichedIndustry,
    EnrichedValuation,
    IndustryData,
    PeerBasicInfo,
    PriceData,
    SufficiencyLevel,
    ValuationData,
    ValuationHistorySummary,
)

INVALID = [None, 0, -32.03, float("nan"), float("inf"), float("-inf")]
CONFIG = {"valuation": {
    "pe_percentile": {"tiers": [{"max": 100, "score": 4}]},
    "pb_percentile": {"tiers": [{"max": 100, "score": 2}]},
    "industry_premium": {"tiers": [{"max": 100, "score": 4}]},
}}


def context(pe: float | None = 20.0, pb: float | None = 2.0, ps: float | None = 3.0):
    ctx = AnalysisContext(
        symbol="688326", name="经纬恒润",
        valuation_data=ValuationData(symbol="688326", date=date(2026, 10, 20),
                                     pe_ttm=pe, pb=pb, ps_ttm=ps),
        enriched_valuation=EnrichedValuation(pe_percentile=10, pb_percentile=10),
        enriched_industry=EnrichedIndustry(target_pe_premium=-150.6, industry_median_pe=63.35),
    )
    ctx.sufficiency.valuation = DimensionSufficiency(
        level=SufficiencyLevel.SUFFICIENT, sample_count=120)
    return ctx


def history_context(pe: float | None = 20.0, pb: float | None = 2.0, ps: float | None = 3.0):
    ctx = context(pe=pe, pb=pb, ps=ps)
    ctx.enriched_valuation = EnrichedValuation(
        daily_points=[
            DailyValuationPoint(trade_date=date(2026, 1, 1) + timedelta(days=index),
                                close=1.0, pe=pe, pb=pb)
            for index in range(120)
        ],
        pe_percentile=10, pb_percentile=10)
    return ctx


@pytest.mark.parametrize("ps", [None, -1])
def test_ps_is_disclosure_only_and_does_not_block_ok_status(ps):
    result = ValuationAnalyzer().analyze(history_context(ps=ps), CONFIG)
    assert result.status == "ok"
    assert result.score == 10
    assert not result.metrics["valuation_applicability"]["ps_ttm"]["applicable"]


def test_bank_without_pe_remains_partial():
    config = {**CONFIG, "meta": {"strategy_key": "BankScorer"}}
    result = ValuationAnalyzer().analyze(history_context(pe=None, pb=2, ps=None), config)
    assert result.score == 10
    assert result.status == "partial"


def test_ps_missing_does_not_override_insufficient_history():
    ctx = history_context(ps=None)
    if ctx.enriched_valuation is not None:
        ctx.enriched_valuation.daily_points = ctx.enriched_valuation.daily_points[:119]
    result = ValuationAnalyzer().analyze(ctx, CONFIG)
    assert result.status == "partial"


@pytest.mark.parametrize("value,scorer_type", [
    (None, GeneralScorer),
    (0, BankScorer),
    (-32.03, CyclicalScorer),
])
def test_invalid_current_pe_cannot_score_stale_percentile_or_premium(value, scorer_type):
    ctx = context(pe=value, pb=None, ps=None)
    score, detail, risks = scorer_type(CONFIG, {}).score_valuation(ctx)
    assert score is None
    assert "-151%" not in detail
    assert not risks


@pytest.mark.parametrize("value,scorer_type", [
    (0, BankScorer),
    (-32.03, CyclicalScorer),
])
def test_invalid_current_pb_cannot_score_stale_percentile(value, scorer_type):
    score, detail, _ = scorer_type(CONFIG, {}).score_valuation(context(pe=None, pb=value, ps=None))
    assert score is None
    if value == 0:
        assert "PB 为负" not in detail


@pytest.mark.parametrize("value", [None, -32.03])
def test_all_invalid_has_no_dimension_score_even_when_sufficiency_is_stale(value):
    result = ValuationAnalyzer().analyze(context(pe=value, pb=value, ps=value), CONFIG)
    assert result.status == "unavailable"
    assert result.score is None
    assert result.metrics.get("pe_percentile") is None
    assert result.metrics.get("pb_percentile") is None
    assert result.metrics.get("target_pe_premium") is None
    assert not result.metrics["valuation_applicability"]["pe_ttm"]["applicable"]


def test_loss_pe_preserved_but_valid_pb_keeps_its_own_score():
    result = ValuationAnalyzer().analyze(history_context(pe=-32.03, pb=2, ps=None), CONFIG)
    assert result.status == "partial"
    assert result.metrics["pe_ttm"] == -32.03
    assert result.metrics["pe_percentile"] is None
    assert result.metrics["pb_percentile"] == 10
    assert result.score == 10
    assert "不适用" in result.summary


@pytest.mark.parametrize("pct,scorer_type", [
    (-1, GeneralScorer),
    (101, BankScorer),
    (float("nan"), CyclicalScorer),
])
def test_invalid_percentiles_do_not_score(pct, scorer_type):
    ctx = context()
    ctx.enriched_valuation = EnrichedValuation(pe_percentile=pct, pb_percentile=pct)
    ctx.enriched_industry = None
    assert scorer_type(CONFIG, {}).score_valuation(ctx)[0] is None


@pytest.mark.parametrize("pe", [-32.03, float("inf")])
def test_industry_does_not_compare_invalid_target_pe(pe):
    ctx = context(pe=pe)
    ctx.industry_data = IndustryData(
        symbol="688326", industry="软件开发", sector="科技", peers=["a", "b", "c"],
        top_peers=[PeerBasicInfo(symbol="a", pe_ttm=63.35, pb=2)],
    )
    IndustryEnricher().enrich(ctx)
    assert ctx.enriched_industry is not None
    assert ctx.enriched_industry.target_pe_premium is None


def test_positive_normal_score_and_valid_discount_are_unchanged():
    ctx = context()
    ctx.enriched_industry = EnrichedIndustry(target_pe_premium=-10, industry_median_pe=22)
    assert GeneralScorer(CONFIG, {}).score_valuation(ctx)[0] == 10


@pytest.mark.parametrize("invalid", [None, float("nan")])
def test_hk_ps_snapshot_is_independently_available(invalid):
    ctx = context(pe=invalid, pb=invalid, ps=2)
    ctx.market = "hk"
    ValuationEnricher().enrich(ctx)
    assert ctx.sufficiency.valuation.level == SufficiencyLevel.PARTIAL
    result = ValuationAnalyzer().analyze(ctx)
    assert result.status == "partial"
    assert result.metrics["ps_ttm"] == 2


@pytest.mark.parametrize("value, metric", [
    (-32.03, "pe"),
    (0, "pb"),
])
def test_hk_known_nonpositive_snapshot_blocks_its_old_positive_history(metric, value):
    ctx = context(pe=20, pb=2, ps=None)
    ctx.market = "hk"
    assert ctx.valuation_data is not None
    setattr(ctx.valuation_data, "pe_ttm" if metric == "pe" else "pb", value)
    ctx.enriched_valuation = EnrichedValuation(
        pe_percentile=10, pb_percentile=10,
        pe_history_summary=ValuationHistorySummary(
            source="百度", sample_count=130, reference=20.0, median=20.0, low=15.0, high=25.0,
            start=date(2026, 1, 1), as_of=date(2026, 10, 20)),
        pb_history_summary=ValuationHistorySummary(
            source="百度", sample_count=130, reference=2.0, median=2.0, low=1.5, high=2.5,
            start=date(2026, 1, 1), as_of=date(2026, 10, 20)),
    )
    pe, pb, _ = valuation_evidence(ctx)
    assert (pe, pb) == ((None, 10) if metric == "pe" else (10, None))
    analyzed = ValuationAnalyzer().analyze(ctx, CONFIG)
    assert analyzed.metrics[f"{metric}_percentile"] is None
    assert not analyzed.metrics["historical_valuation_applicability"][f"{metric}_percentile"]["applicable"]
    assert f"{metric.upper()} 分位 10.00%" not in analyzed.score_detail


@pytest.mark.parametrize("metric", ["pe", "pb"])
def test_hk_missing_snapshot_keeps_independent_history_percentile(metric):
    ctx = context()
    ctx.market = "hk"
    assert ctx.valuation_data is not None
    setattr(ctx.valuation_data, "pe_ttm" if metric == "pe" else "pb", None)
    ctx.enriched_valuation = EnrichedValuation(
        pe_percentile=10, pb_percentile=10,
        pe_history_summary=ValuationHistorySummary(source="百度", sample_count=130, reference=20.0),
        pb_history_summary=ValuationHistorySummary(source="百度", sample_count=130, reference=2.0),
    )
    assert valuation_evidence(ctx)[:2] == (10, 10)


@pytest.mark.parametrize(("pe", "pb", "verified", "expected_score", "expected_signal"), [
    (-20, 2, {"pe_ttm": "2020-03-30"}, 5.0, "attack"),
    (20, -2, {"pb": "2020-03-30"}, 7.5, "watch"),
    (-20, -2, {"pe_ttm": "2020-03-30", "pb": "2020-03-30"}, 2.5, "watch"),
    (-20, 2, {"pe_ttm": "2020-04-02"}, 10.0, None),
    (-20, None, {"pe_ttm": "2020-03-30"}, 10 / 3, None),
])
def test_verified_negative_valuation_preserves_weight_and_caps_signal(
    pe, pb, verified, expected_score, expected_signal,
):
    from stock_robot.data.processing.dividend_yield import A_TTM_BASIS
    from stock_robot.data.schemas import AnalysisResult
    from stock_robot.report.scoring import assess_report_signal
    from stock_robot.report.signal import SignalConfig

    day = date(2020, 4, 1)
    ctx = history_context(pe=pe, pb=pb, ps=None)
    ctx.collected_at = datetime(2020, 4, 1).astimezone()
    ctx.price_data = [PriceData(symbol=ctx.symbol, trade_date=day, open=1, high=1, low=1, close=1, volume=100)]
    ctx.valuation_data = ValuationData(
        symbol=ctx.symbol, date=day, pe_ttm=pe, pb=pb, pe_as_of=day, pb_as_of=day,
        dividend_yield=5, dividend_yield_as_of=day, dividend_yield_basis=A_TTM_BASIS,
    )
    ctx.financial_scoring_facts["negative_valuation"] = {
        key: {"value": -100, "as_of": day.isoformat(), "available_on": released,
              "source": "东方财富原始公告"}
        for key, released in verified.items()
    }
    ctx.sufficiency.price = DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT)
    ctx.sufficiency.financial = DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT)
    valuation = ValuationAnalyzer().analyze(ctx, CONFIG)
    assert valuation.score == pytest.approx(expected_score)
    results = [
        AnalysisResult(dimension="financial", status="ok", score=10, summary="已核实"),
        AnalysisResult(dimension="technical", status="ok", score=10, summary="已核实"),
        valuation,
    ]
    _, _, signal = assess_report_signal(ctx, results, SignalConfig())
    assert (signal["level"] if signal else None) == expected_signal

@pytest.mark.parametrize(("age", "has_missing_date", "points", "score", "signal"), [
    (180, False, 119, 3.75, "watch"),
    (180, False, 120, 7.5, "attack"),
    (364, False, 119, 3.75, "watch"),
    (365, False, 119, 0, "watch"),
    (180, True, 119, 0, None),
])
def test_a_share_short_valuation_history_score_and_signal(age, has_missing_date, points, score, signal):
    from stock_robot.data.processing.dividend_yield import A_TTM_BASIS
    from stock_robot.data.schemas import AnalysisResult
    from stock_robot.report.scoring import assess_report_signal
    from stock_robot.report.signal import SignalConfig

    day = date(2025, 12, 31)
    listed = day - timedelta(days=age)
    # 近一年可用点数按交易日判断，上市年龄仍按自然日。
    observed = [d for i in range(age + 1) if (d := listed + timedelta(days=i)).weekday() < 5]
    ctx = AnalysisContext(symbol="000333", name="测试", collected_at=datetime(2025, 12, 31).astimezone())
    ctx.price_data = [
        PriceData(symbol=ctx.symbol, trade_date=d, open=1, high=1, low=1, close=1, volume=100)
        for d in observed
    ]
    if has_missing_date:
        observed.pop(10)
    history = {d: 1.0 for d in observed[-points:]}
    ctx.valuation_data = ValuationData(
        symbol=ctx.symbol, date=day, pe_ttm=1, pb=1, pe_as_of=day, pb_as_of=day,
        listing_date=listed, observed_valuation_dates=observed, history_source="同源日线",
        pe_history=history, pb_history=history, dividend_yield=0, dividend_yield_as_of=day,
        dividend_yield_basis=A_TTM_BASIS,
    )
    ctx.sufficiency.price = DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT)
    ctx.sufficiency.financial = DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT)
    ValuationEnricher._enrich_measured(ctx, "a-shares")
    valuation = ValuationAnalyzer().analyze(ctx, CONFIG)
    assert valuation.score == pytest.approx(score)
    _, _, result = assess_report_signal(ctx, [
        AnalysisResult(dimension="financial", status="ok", score=8, summary="已核实"),
        AnalysisResult(dimension="technical", status="ok", score=8, summary="已核实"),
        valuation,
    ], SignalConfig())
    assert (result["level"] if result else None) == signal


@pytest.mark.parametrize("market,symbol,source", [
    ("hk", "01448.HK", "百度港股估值（近一年）"),
    ("us", "AAPL", "百度美股估值（近一年）"),
    ("a-shares", "600519", "百度实测估值（近一年）"),
    ("a-shares", "600519", "BaoStock 日频估值历史"),
])
def test_measured_history_requires_trades_and_fresh_curves(market, symbol, source):
    now = datetime(2026, 12, 18, 22, tzinfo=UTC)
    days = [now.date() - timedelta(days=i) for i in range(366)]
    weekdays = [day for day in days if day.weekday() < 5]
    # 日历曲线会在停牌后继续沿用同一值，正常交易日的相同倍数仍是独立观察。
    curve = dict.fromkeys(days, 1.3)
    val = ValuationData(symbol=symbol, date=now.date(), pe_ttm=-29, pb=1.3,
                        history_source=source, pb_history=curve)
    ctx = AnalysisContext(symbol=symbol, name="示例", market=market, collected_at=now,
                          valuation_data=val, currency_conversion={"target": "CNY"})
    prices = [PriceData(symbol=symbol, trade_date=d, open=2, high=2, low=2, close=2, volume=100)
              for d in weekdays]

    def check(expected_count, expected_score):
        ValuationEnricher().enrich(ctx)
        assert ctx.enriched_valuation is not None
        assert ctx.enriched_valuation.pb_history_summary.sample_count == expected_count
        result = ValuationAnalyzer().analyze(ctx, CONFIG)
        assert result.score == expected_score
        assert result.metrics["pb_percentile"] == (0 if expected_score else None)

    check(0, None)
    ctx.price_data = prices[-62:]
    check(62, None)
    ctx.price_data = [*prices[:119], prices[119].model_copy(update={"volume": 0}),
                      prices[120].model_copy(update={"symbol": "OTHER"})]
    check(119, None)
    ctx.price_data = prices[:120]
    check(120, 10)
    ctx.collection_records["valuation"] = DataCollectionRecord(cache_status="stale")
    check(120, None)
    ctx.collection_records.clear()
    ctx.price_data = prices
    val.pb_history = {d: 1.3 for d in weekdays[30:150]}
    check(120, None)
