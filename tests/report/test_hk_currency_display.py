

def test_short_history_fact_report_keeps_technical_missing_reason():
    from stock_robot.data.schemas import (
        AnalysisContext,
        AnalysisResult,
        DimensionSufficiency,
        SufficiencyLevel,
    )
    from stock_robot.report.quality import build_data_quality
    context = AnalysisContext(symbol="ANT", name="短历史样例", market="us", extra_analysis_enabled=False)
    context.sufficiency.price = DimensionSufficiency(level=SufficiencyLevel.INSUFFICIENT,
        reason="仅3条日线，不足20条，不计算技术指标", sample_count=3)
    result = AnalysisResult(dimension="technical", status="unavailable", summary="日线样本不足20条", metrics={})
    quality = build_data_quality(context, [result])
    limitations = [row for row in quality["limitations"] if row["dimension"] == "技术"]
    assert any("不足20" in row["value"] for row in limitations)
