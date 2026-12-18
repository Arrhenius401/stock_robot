"""三市场三核心信号门槛与五维报告回归。"""
from datetime import date, timedelta
from typing import Literal

import pytest

from stock_robot.analysis.config_loader import ConfigLoader
from stock_robot.analysis.sentiment import SentimentAnalyzer
from stock_robot.data.schemas import (
    AnalysisContext,
    AnalysisResult,
    DimensionSufficiency,
    IndustryData,
    PriceData,
    SufficiencyLevel,
)
from stock_robot.report.payload import build_stock_payload
from stock_robot.report.quality import build_data_quality
from stock_robot.report.scoring import compute_score_summary


def context(market="us"):
    ctx = AnalysisContext(symbol="AAPL", name="苹果公司", market=market, extra_analysis_enabled=True)
    ctx.industry_data = IndustryData(symbol="AAPL", industry="系统软件", sector="")
    ctx.price_data = [PriceData(symbol="AAPL", trade_date=date(2026, 1, 1) + timedelta(days=i),
                                open=10, high=12, low=8, close=11, volume=100) for i in range(60)]
    for key in ("financial", "price", "valuation", "industry"):
        setattr(ctx.sufficiency, key, DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT))
    return ctx


def results():
    values: list[tuple[Literal["financial", "technical", "valuation", "industry"], float]] = [
        ("financial", 8), ("technical", 6), ("valuation", 7), ("industry", 5)]
    return [AnalysisResult(dimension=key, status="ok", score=score, summary="测试") for key, score in values]


@pytest.mark.parametrize("missing, dimension", [
    (True, "financial"),
    (True, "industry"),
    (False, "valuation"),
    (False, "industry"),
])
def test_us_needs_every_core_score_and_ok_status(dimension, missing):
    values = results()
    item = next(r for r in values if r.dimension == dimension)
    if missing:
        item.score = None
    else:
        item.status = "partial"
    assert build_data_quality(context(), values)["signal_allowed"] == (dimension == "industry")


def test_industry_sufficiency_does_not_block_any_market():
    for market in ("us", "a-shares", "hk"):
        ctx = context(market)
        ctx.sufficiency.industry = DimensionSufficiency(level=SufficiencyLevel.PARTIAL)
        quality = build_data_quality(ctx, results())
        assert quality["signal_allowed"]


def test_us_zero_industry_score_is_valid_and_news_unscored():
    ctx = context()
    values = results()
    values[-1].score = 0
    sentiment = SentimentAnalyzer().analyze(ctx)
    assert sentiment.score is None
    assert "舆情本期未计分" in sentiment.score_detail
    values.append(sentiment)
    quality = build_data_quality(ctx, values)
    assert quality["signal_allowed"]
    assert quality["has_scored_data"]
    assert quality["applicable_dimensions"] == 5
    assert "美股舆情本期未计分" in quality["coverage_basis"]
    summary = compute_score_summary(values)
    assert summary.final_score == round((8*30+6*20+7*25)/95, 1)
    assert summary.score_rows[-1]["score"] == "N/A"
    payload = build_stock_payload(ctx.symbol, ctx.name, values, {}, ctx, no_llm=True)
    assert len(payload["score_rows"]) == 5
    assert payload["overview"]["industry"] == "系统软件"


def test_complete_us_core_generates_only_rule_label_and_partial_closes_it():
    from stock_robot.report.signal import SignalConfig

    ctx = context()
    values = results()
    payload = build_stock_payload(ctx.symbol, ctx.name, values, {}, ctx, no_llm=True, signal_cfg=SignalConfig())
    assert payload['signal'] is not None
    assert '未做历史回测校准' in payload['signal']['basis']
    assert set(payload['signal']) == {'level', 'label', 'basis'}
    assert '胜率' not in payload['signal']['basis']
    values[0].status = 'partial'
    payload = build_stock_payload(ctx.symbol, ctx.name, values, {}, ctx, no_llm=True, signal_cfg=SignalConfig())
    assert payload['signal'] is None


@pytest.mark.parametrize(("industry", "strategy"), [
    ("综合性银行", "BankScorer"),
    ("系统软件", "TechGrowthScorer"),
])
def test_us_template_uses_real_industry_and_preserves_mapping(industry, strategy):
    ctx = context()
    assert ctx.industry_data is not None
    ctx.industry_data.industry = industry
    config = ConfigLoader().load_for_context(ctx)
    assert config["meta"]["cache_key"].startswith("us::")
    assert config["meta"]["strategy_key"] == strategy
    assert not config["meta"]["scoring_template_fallback"]
    assert ctx.industry_data.industry == industry


def test_industry_cutoff_keeps_cached_snapshot_datetime():
    from stock_robot.data.schemas import EnrichedIndustry

    ctx = context()
    ctx.enriched_industry = EnrichedIndustry(peer_count=5, comparison={
        "valuation": {"as_of": "2026-11-15T12:00:00+08:00"}})
    quality = build_data_quality(ctx, results())
    industry = next(row for row in quality["dimensions"] if row["key"] == "industry")
    cutoff = next(row["value"] for row in industry["fields"] if row["label"] == "数据截止")
    assert cutoff == "2026-11-15"


def test_us_identity_and_short_history_do_not_block_three_core_signal():
    ctx = context()
    ctx.identity_status = "probable"
    assert ctx.price_data is not None
    ctx.price_data = ctx.price_data[:20]
    quality = build_data_quality(ctx, results()[:3])
    assert quality["signal_allowed"]
    assert quality["identity_status"] == "probable"
    assert quality["required_dimensions"] == ["financial", "technical", "valuation"]


def test_us_industry_ttm_roe_uses_four_quarters_and_equity():
    from stock_robot.data.providers.us_operating import ttm_roe

    assert ttm_roe([10, 10, 10, 10], 100) == .4
    for profits, equity in [([10, None, 10, 10], 100), ([10]*4, None),
                            ([10]*4, 0), ([10]*4, float("inf")), ([True]*4, 100)]:
        assert ttm_roe(profits, equity) is None


def test_us_bank_policy_and_brk_revenue():
    from stock_robot.analysis.financial import FinancialAnalyzer
    from stock_robot.data.schemas import FinancialData
    from stock_robot.report.capability import dimension_state
    from stock_robot.report.market_profile import profile_for

    ctx = context()
    ctx.symbol = "BRK.B"
    ctx.financial_data = [FinancialData(symbol="BRK.B", fiscal_quarter=date(2026, 9, 30),
        revenue=None, reported_revenue=74_322_000_000, reported_revenue_ttm=270_308_000_000,
        gross_margin_basis="银行/保险不适用")]
    result = FinancialAnalyzer().analyze(ctx, ConfigLoader().load_for_context(ctx))
    assert result.metrics["revenue"] is None
    assert result.metrics["reported_revenue"] == 74_322_000_000
    assert result.metrics["reported_revenue_ttm"] == 270_308_000_000
    assert result.metrics["used_in_score"] is False
    assert result.score is None
    assert dimension_state(profile_for("us"), result, ctx).status == "not_applicable"
    quality = build_data_quality(ctx, [result, SentimentAnalyzer().analyze(ctx)])
    assert next(row for row in quality["dimensions"] if row["key"] == "financial")["status"] == "not_applicable"
    assert next(row for row in quality["dimensions"] if row["key"] == "sentiment")["status"] == "not_collected"
    assert not any("财务" in item or "舆情" in item for item in quality["pending_verifications"])
