"""港股共享五维加权覆盖，有限事实与可评分项分别记录。"""
from typing import Literal

import pytest

from stock_robot.data.schemas import (
    AnalysisContext,
    AnalysisResult,
    DimensionSufficiency,
    SufficiencyLevel,
)
from stock_robot.report.quality import build_data_quality


def context():
    ctx = AnalysisContext(symbol="00700.HK", name="腾讯", market="hk")
    for key in ("financial", "price", "valuation"):
        setattr(ctx.sufficiency, key, DimensionSufficiency(level=SufficiencyLevel.PARTIAL))
    return ctx


@pytest.mark.parametrize("count", range(4))
def test_coverage_weights_partial_facts_without_inventing_scores(count):
    ctx = context()
    facts: list[tuple[Literal["financial", "technical", "valuation"], str]] = [
        ("financial", "revenue"), ("technical", "latest_close"), ("valuation", "pe_ttm")]
    results = [AnalysisResult(dimension=dimension, status="partial", summary="部分字段缺失",
                              metrics={key: 1 if index < count else None})
               for index, (dimension, key) in enumerate(facts)]
    quality = build_data_quality(ctx, results)
    assert quality["coverage"] == [0, 15, 25, 37.5][count]
    assert quality["available_dimensions"] == 0
    assert quality["applicable_dimensions"] == 5
    assert quality["status"] == ("partial" if count else "unavailable")
    assert not quality["signal_allowed"]
    assert not quality["has_scored_data"]
    industry = next(item for item in quality["dimensions"] if item["key"] == "industry")
    assert industry["status"] == "unavailable"
    news = next(item for item in quality["dimensions"] if item["key"] == "sentiment")
    assert news["status"] == "unavailable"
    assert any(item.startswith("舆情：") for item in quality["pending_verifications"])


@pytest.mark.parametrize("value", [True, float("nan")])
def test_non_facts_never_increase_coverage(value):
    quality = build_data_quality(context(), [AnalysisResult(
        dimension="financial", status="partial", summary="", metrics={"revenue": value})])
    assert quality["coverage"] == 0
    assert not quality["has_analysis_data"]


def test_unavailable_residual_values_are_not_counted():
    quality = build_data_quality(context(), [AnalysisResult(
        dimension="technical", status="unavailable", summary="不足", metrics={"latest_close": 417.8})])
    assert quality["coverage"] == 0
