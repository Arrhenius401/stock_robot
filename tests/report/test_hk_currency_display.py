from report.table_notes import prepare_table


def test_verified_hk_currency_reason_reaches_financial_table():
    view = prepare_table("financial", {
        "amount_basis": "金额币种：HKD（仅代表已核实的利润表金额）",
        "amount_currency_reason": "逐期报表聚合与分析指标一致",
    })
    text = str(view["notes"])
    assert "港元" in text and "逐期" in text


def test_brk_sec_revenue_is_display_only_row():
    view = prepare_table("financial", {
        "reported_revenue": 74322000000,
        "reported_revenue_ttm": 290000000000,
        "reported_revenue_basis": "营业收入（不含投资损益）",
        "reported_revenue_source": "SEC XBRL RevenueFromContractWithCustomerExcludingAssessedTax（10-Q，filed 2026-11-09）",
    })
    text = str(view["metrics"])
    assert "营业收入（SEC，不含投资损益，单季）" in text
    assert "营业收入（SEC，不含投资损益，TTM）" in text


def test_short_history_fact_report_keeps_technical_missing_reason():
    from data.schemas import (
        AnalysisContext,
        AnalysisResult,
        DimensionSufficiency,
        SufficiencyLevel,
    )
    from report.quality import build_data_quality
    context = AnalysisContext(symbol="ANT", name="短历史样例", market="us", extra_analysis_enabled=False)
    context.sufficiency.price = DimensionSufficiency(level=SufficiencyLevel.INSUFFICIENT,
        reason="仅3条日线，不足20条，不计算技术指标", sample_count=3)
    result = AnalysisResult(dimension="technical", status="unavailable", summary="日线样本不足20条", metrics={})
    quality = build_data_quality(context, [result])
    limitations = [row for row in quality["limitations"] if row["dimension"] == "技术"]
    assert any("不足20" in row["value"] for row in limitations)
