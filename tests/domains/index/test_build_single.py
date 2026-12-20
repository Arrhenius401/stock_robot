"""指数单报告构建器测试"""


from stock_robot.data.schemas import (
    AnalysisResult,
    AnalysisTarget,
    IndexAnalysisContext,
)
from stock_robot.domains.index.build_single import IndexReportBuilder


class TestIndexReportBuilder:
    def test_visible_sections_sector(self):
        target = AnalysisTarget(
            target_type="index", symbol="801080",
            name="电子", market="a-shares", index_style="sector"
        )
        ctx = IndexAnalysisContext(target=target)
        results = [
            AnalysisResult(dimension="index_technical", status="partial",
                           summary="shake", metrics={"tag": "shake"}),
            AnalysisResult(dimension="index_valuation", status="partial",
                           summary="NA", metrics={"tag": "invalid"}),
            AnalysisResult(dimension="index_capital_flow", status="ok",
                           summary="neutral", metrics={"tag": "neutral"}),
            AnalysisResult(dimension="index_macro", status="ok",
                           summary="行业不适用", metrics={"tag": "na"}),
            AnalysisResult(dimension="index_sentiment", status="unavailable",
                           summary="暂无舆情", metrics={}),
        ]
        builder = IndexReportBuilder()
        report = builder.build(ctx, results)
        assert "macro" not in report.visible_sections


def test_hk_report_includes_market_context_and_records_failure():
    target = AnalysisTarget(target_type="index", symbol="HSI", name="恒生指数", market="hk", index_style="overseas")
    ctx = IndexAnalysisContext(target=target)
    result = AnalysisResult(dimension="index_macro", status="ok", summary="香港利率", metrics={})
    report = IndexReportBuilder().build(ctx, [result])
    assert {"capital", "macro", "sentiment"} <= set(report.visible_sections)
    dimensions = {item["key"]: item for item in report.data_quality["dimensions"]}
    assert dimensions["macro"]["status"] == "ok"
    assert dimensions["sentiment"]["status"] == "unavailable"

def test_hk_capital_report_uses_southbound_market_context():
    from datetime import date

    from stock_robot.data.schemas import CapitalFlowData
    from stock_robot.domains.index.analysis.capital_flow import CapitalFlowAnalyzer

    target = AnalysisTarget(target_type="index", symbol="HSI", name="恒生指数", market="hk", index_style="overseas")
    ctx = IndexAnalysisContext(target=target, capital_flow=CapitalFlowData(symbol="HSI", date=date(2026, 10, 30), southbound_sh_yi=-22.61, southbound_sz_yi=-12.98))
    report = IndexReportBuilder().build(ctx, [CapitalFlowAnalyzer().analyze(ctx)])
    assert "港股通市场背景" in report.section_capital["summary"]
    assert "北向" not in report.section_capital["summary"]
