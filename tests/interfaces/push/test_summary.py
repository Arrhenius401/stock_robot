from stock_robot.data.schemas import AnalysisContext, AnalysisResult
from stock_robot.interfaces.push.summary import build_stock_summary
from stock_robot.report.signal import SignalConfig


def _results():
    return [
        AnalysisResult(dimension="financial", status="ok", score=8.0,
                       summary="财务稳健", metrics={"roe": 0.12}),
        AnalysisResult(dimension="technical", status="ok", score=5.0,
                       summary="均线缠绕", metrics={}),
    ]


def _ctx():
    from datetime import date

    from stock_robot.data.schemas import PriceData
    ctx = AnalysisContext(
        symbol="600519", name="贵州茅台",
        price_data=[PriceData(symbol="600519", trade_date=date(2026, 8, 19),
                              open=1, high=2, low=1, close=1500.0, volume=10000,
                              change_pct=2.35)],
    )
    from stock_robot.data.schemas import DimensionSufficiency, SufficiencyLevel
    for key in ("financial", "price", "valuation", "industry"):
        setattr(ctx.sufficiency, key, DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT, sample_count=60))
    return ctx


def _signal_cfg():
    return SignalConfig()


def test_incomplete_push_withholds_signal():
    text = build_stock_summary("600519", "贵州茅台", _results(), _ctx(), _signal_cfg())
    assert "操作信号：" not in text
    assert "模型信号：暂未生成" in text


def test_summary_key_facts_share_payload_values_and_annual_boundary():
    ctx = _ctx()
    ctx.extra_analysis_enabled = False
    results = [AnalysisResult(dimension="financial", status="partial", summary="财务部分可用", metrics={
        "basic_eps": 2.11, "common_equity": None, "net_margin": 0.268272229,
        "capital_expenditure": None, "free_cash_flow": None,
        "capital_expenditure_latest": 9041000000,
        "cash_flow_period": "TTM 不可用", "cash_flow_latest_period": "2025年度，非 TTM"})]
    text = build_stock_summary("AAPL", "苹果", results, ctx, _signal_cfg())
    assert "2.11" in text and "26.83%" in text
    assert "源未提供可核验的普通股东权益" in text
    assert "TTM 不可用" in text and "2025年度，非 TTM" in text
    assert "90.41 亿" in text
    assert "源未提供可核验排名" in text
