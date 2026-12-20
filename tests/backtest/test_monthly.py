"""月度回测交易规则。"""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from stock_robot.analysis.config_loader import ConfigLoader
from stock_robot.analysis.financial import FinancialAnalyzer
from stock_robot.analysis.stock_model import load_stock_scoring_config
from stock_robot.analysis.technical import TechnicalAnalyzer
from stock_robot.analysis.valuation import ValuationAnalyzer
from stock_robot.backtest.monthly import MonthlyDay, simulate_monthly
from stock_robot.backtest.monthly_replay import (
    MonthlyReplayInput,
    ReviewSnapshot,
    replay_monthly,
)
from stock_robot.data.schemas import (
    AnalysisContext,
    AnalysisResult,
    DataSufficiency,
    DimensionSufficiency,
    PriceData,
    SufficiencyLevel,
)
from stock_robot.report.payload import build_stock_payload
from stock_robot.report.scoring import assess_report_signal
from stock_robot.report.signal import Signal, SignalConfig

TEST_COSTS = {
    "slippage_rate": 0.0, "commission_rate": 0.0, "minimum_commission": 0.0,
    "stamp_duty_rate": 0.0, "transfer_fee_rate": 0.0,
}


def test_reviews_renew_one_order_and_cancel_when_signal_is_unavailable():
    days = [
        MonthlyDay(day=date.fromisoformat("2024-01-31"), close=10, benchmark_close=100, review=True),
        MonthlyDay(day=date.fromisoformat("2024-02-29"), close=10, benchmark_close=100, review=True),
        MonthlyDay(day=date.fromisoformat("2024-03-01"), open=10, close=10, benchmark_close=100, can_buy=True),
        MonthlyDay(day=date.fromisoformat("2024-03-28"), open=11, close=11, benchmark_close=100, review=True, can_buy=True),
        MonthlyDay(day=date.fromisoformat("2024-04-30"), close=11, benchmark_close=100, review=True),
        MonthlyDay(day=date.fromisoformat("2024-05-31"), close=11, benchmark_close=100, review=True),
        MonthlyDay(day=date.fromisoformat("2024-06-03"), open=12, close=12, benchmark_close=100, can_sell=True),
        MonthlyDay(day=date.fromisoformat("2024-06-28"), close=12, benchmark_close=100, review=True),
        MonthlyDay(day=date.fromisoformat("2024-07-01"), open=12, close=12, benchmark_close=100, can_sell=True),
    ]
    signals: dict[date, Signal | None] = {
        date(2024, 1, 31): "attack",
        date(2024, 2, 29): "attack",
        date(2024, 3, 28): "attack",
        date(2024, 4, 30): "defend",
        date(2024, 6, 28): "defend",
    }
    equity, trades, events = simulate_monthly(days, signals, 10000, 0.7, TEST_COSTS)

    assert list(trades["trade_date"]) == [date(2024, 3, 1), date(2024, 7, 1)]
    assert list(trades["signal_date"]) == [date(2024, 1, 31), date(2024, 6, 28)]
    assert list(trades["quantity"]) == [700, 700]
    assert list(equity["持股数量"]) == [0, 0, 700, 700, 700, 700, 700, 700, 0]
    assert [row["event"] for row in events] == [
        "submitted", "renewed", "filled", "submitted", "cancelled", "submitted", "filled",
    ]


def test_three_dimension_report_and_replay_share_gate_and_score():
    sufficient = DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT)
    ctx = AnalysisContext(
        symbol="000001", name="平安银行",
        price_data=[PriceData(symbol="000001", trade_date=date(2024, 1, 31),
                              open=10, high=10, low=10, close=10, volume=1000)],
        sufficiency=DataSufficiency(price=sufficient, financial=sufficient,
                                    valuation=sufficient, sentiment=sufficient),
    )
    results = [
        AnalysisResult(dimension="financial", status="ok", summary="", score=7),
        AnalysisResult(dimension="technical", status="ok", summary="", score=7),
        AnalysisResult(dimension="valuation", status="ok", summary="", score=7),
        AnalysisResult(dimension="industry", status="ok", summary="", score=2),
        AnalysisResult(dimension="sentiment", status="ok", summary="", score=10,
                       metrics={"sentiment_scoring_version": "risk-v1",
                                "assessment_status": "complete", "risk_score": 10}),
    ]
    config = SignalConfig()
    summary, _, signal = assess_report_signal(ctx, results, config)
    payload = build_stock_payload(ctx.symbol, ctx.name, results, {}, ctx, no_llm=True,
                                  signal_cfg=config)
    assert payload["score"]["final"] == summary.final_score == 7
    assert signal is not None and payload["signal"] == signal and signal["level"] == "attack"
    assert "sentiment" in payload["dimensions"]


def test_snapshot_cutoff_and_missing_review_are_explicit():
    day = date(2024, 1, 31)
    with pytest.raises(ValidationError, match="收盘后"):
        ReviewSnapshot(day=day, available_at=datetime(2024, 1, 31, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
                       source="测试", context=AnalysisContext(symbol="000001", name="平安银行"))
    result = replay_monthly(MonthlyReplayInput(
        symbol="000001", benchmark="test", costs=TEST_COSTS,
        days=[MonthlyDay(day=day, close=10, benchmark_close=100, review=True)],
    ), SignalConfig())
    assert result["reviews"] == [{"day": "2024-01-31", "signal": None, "reason": "缺少时点快照"}]
    assert result["trades"] == []
    assert result["equity"][0]["策略净值"] == 1



def test_report_and_replay_record_same_resolved_model():
    day = date(2024, 1, 31)
    ctx = AnalysisContext(symbol="000001", name="平安银行", sw_industry="银行")
    config = load_stock_scoring_config(ctx, ConfigLoader())
    results = [module.analyze(ctx, config) for module in (
        FinancialAnalyzer(), TechnicalAnalyzer(), ValuationAnalyzer(),
    )]
    signal_cfg = SignalConfig()
    with_model = assess_report_signal(ctx, results, signal_cfg)
    summary, quality, signal = assess_report_signal(ctx, results, signal_cfg, include_model_identity=False)
    assert (summary, signal) == (with_model[0], with_model[2])
    assert "quant_model" in with_model[1]
    assert quality == {key: value for key, value in with_model[1].items() if key != "quant_model"}
    report = build_stock_payload(ctx.symbol, ctx.name, results, {}, ctx, no_llm=True, signal_cfg=signal_cfg)
    replay = replay_monthly(MonthlyReplayInput(
        symbol=ctx.symbol, benchmark="test", costs=TEST_COSTS,
        days=[MonthlyDay(day=day, close=10, benchmark_close=100, review=True)],
        snapshots=[ReviewSnapshot(day=day, available_at=datetime(2024, 1, 31, 15,
                                  tzinfo=ZoneInfo("Asia/Shanghai")), source="测试", context=ctx)],
    ), signal_cfg)
    review = replay["reviews"][0]
    fingerprint = review["model_fingerprint"]
    assert replay["models"][fingerprint] == report["data_quality"]["quant_model"]
    assert review["final_score"] == report["score"]["final"]
    assert review["signal"] == (report["signal"] or {}).get("level")
    assert {row["dimension"]: row["score"] for row in review["dimensions"]
            if row["dimension"] in report["dimensions"]} == {
        key: row["score"] for key, row in report["dimensions"].items()
    }
    changed = build_stock_payload(ctx.symbol, ctx.name, results, {}, ctx, no_llm=True,
                                  signal_cfg=SignalConfig(thresholds={"attack": 8, "watch": 4}))
    assert changed["data_quality"]["quant_model"]["fingerprint"] != fingerprint
