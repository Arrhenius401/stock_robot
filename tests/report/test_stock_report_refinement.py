"""个股报告精简展示的确定性契约。"""
from copy import deepcopy
from datetime import date, timedelta
from typing import Literal

import pytest

from data.schemas import (
    AnalysisContext,
    AnalysisResult,
    DimensionSufficiency,
    PriceData,
    SufficiencyLevel,
)
from report.payload import build_stock_payload
from report.signal import SignalConfig


def scored_context():
    ctx = AnalysisContext(symbol="600519", name="样本")
    ctx.price_data = [PriceData(symbol=ctx.symbol, trade_date=date(2026, 1, 1) + timedelta(days=i),
                               open=10, high=12, low=8, close=11, volume=100) for i in range(60)]
    for key in ("financial", "price", "valuation"):
        setattr(ctx.sufficiency, key, DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT))
    dims: tuple[Literal["financial", "technical", "valuation"], ...] = ("financial", "technical", "valuation")
    results = [AnalysisResult(dimension=dim, status="ok", summary="已有事实", score=8) for dim in dims]
    return ctx, results


@pytest.mark.parametrize("state", ["disabled", "failed"])
def test_payload_keeps_honest_quantitative_fallback(state):
    ctx, results = scored_context()
    payload = build_stock_payload(ctx.symbol, ctx.name, results, {}, ctx,
        no_llm=state == "disabled", llm_available=state != "config", signal_cfg=SignalConfig())
    assert payload["commentary_status"] == state
    assert "8.0/10" in payload["commentary"]
    assert set(payload["signal"]) == {"level", "label", "basis"}
    assert isinstance(payload["signal"]["basis"], str)
    assert "summary_rows" in payload["data_quality"] and "limitations" in payload["data_quality"]


def test_compact_quality_preserves_failures_stale_and_reference_without_mutation():
    from report.presentation import compact_quality
    quality = {"dimensions": [{"key": "financial", "title": "财务", "status": "ok", "fields": [
        {"label": "样本范围", "value": "12期财报"}, {"label": "数据来源", "value": "备用源"},
        {"label": "数据截止", "value": "2026-06-30"},
        {"label": "缓存状态", "value": "过期缓存 · 原采集时间 2026-10-20"},
        {"label": "采集限制", "value": "主源请求超时，使用备用源"},
        {"label": "最新报告字段来源", "value": "主源：ROE；备用源：净利润"},
        {"label": "历史参考（不计分）", "value": "旧数据不参与本次评分", "reference_only": True},
        {"label": "参考报告期", "value": "2025-12-31", "reference_only": True},
    ]}]}
    original = deepcopy(quality)
    compact = compact_quality(quality)
    assert quality == original
    assert set(compact["summary_rows"][0]) == {"key", "title", "status", "sample", "cutoff", "source"}
    assert compact["summary_rows"][0]["source"] == "备用源"
    assert compact["summary_rows"][0]["cutoff"] == "2026-06-30"
    notes = " ".join(item["value"] for item in compact["limitations"])
    assert "主源请求超时" in notes and "过期缓存" in notes and "不参与本次评分" in notes
    assert "2025-12-31" in notes and "原采集时间 2026-10-20" in notes
    assert "主源：ROE；备用源：净利润" in notes
    assert compact_quality(compact) == compact


def test_signal_basis_retains_exact_threshold_at_rounding_boundary():
    from report.presentation import signal_presentation
    config = SignalConfig(thresholds={"attack": 7.0000001, "watch": 4.0000001})
    signal = signal_presentation(7.0, config)
    assert signal["label"] == "观望"
    assert "≥7.0000001分为进攻" in signal["basis"]
    assert "≥4.0000001且<7.0000001分为观望" in signal["basis"]
    assert "≥7分为进攻" not in signal["basis"]


def test_short_history_does_not_assert_listing_coverage_without_listing_date():
    from datetime import date

    from data.schemas import DailyValuationPoint, EnrichedValuation
    from report.valuation_dates import stock_date_presentation

    ctx = AnalysisContext(symbol="600519", name="样本", enriched_valuation=EnrichedValuation(
        daily_points=[DailyValuationPoint(trade_date=date(2026, 10, 27), close=10, pe=20, pb=2)]))
    text = stock_date_presentation(ctx, {"pe_percentile": 0, "pb_percentile": 0})["cutoff"]
    assert "不保证覆盖上市以来完整历史" in text
    assert "不代表上市以来完整历史" not in text


def test_unavailable_quality_dependency_is_not_an_error_reason():
    from report.presentation import compact_quality

    result = compact_quality({"dimensions": [{"title": "估值", "status": "unavailable", "fields": [
        {"label": "依赖说明", "value": "由行情和财务派生"},
    ]}]})
    assert {"dimension": "估值", "label": "原因", "value": "未记录"} in result["limitations"]
    assert any(item["value"] == "由行情和财务派生" for item in result["limitations"])
