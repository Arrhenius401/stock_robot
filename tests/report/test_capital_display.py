"""资金展示与分析判断隔离，防止报告修辞改变综合研判。"""
from datetime import date

from data.schemas import (
    AnalysisTarget,
    CapitalFlowData,
    IndexAnalysisContext,
)
from index.analysis.capital_flow import CapitalFlowAnalyzer
from index.build_compare import IndexCompareReportBuilder
from index.build_single import IndexReportBuilder, render_index_report_markdown
from report.capital_display import capital_presentation


def test_invalid_and_missing_flows_remain_distinguishable():
    display = capital_presentation({"metrics": {"north_bound": float("nan")}})
    assert display["label"] == "暂无数据"
    assert "北向资金：数据异常" in display["summary"]
    assert "主力资金：暂无数据" in display["summary"]


def test_capital_display_does_not_change_calculations():
    ctx = IndexAnalysisContext(target=AnalysisTarget(
        target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    ctx.capital_flow = CapitalFlowData(symbol="000300", date=date(2026, 10, 20),
                                      north_bound=-0.0001, main_net_inflow=-0.0)
    result = CapitalFlowAnalyzer().analyze(ctx)
    original = result.model_dump()
    builder = IndexReportBuilder()
    report = builder.build(ctx, [result])
    # 新版不再从资金值生成总投票标签，保留旧字段仅用于兼容。
    assert report.section_capital["display"]["label"] == "方向未记录"
    assert report.position_coeff is None
    assert "不生成整体方向评级" in report.composite_comment or "方向评级" in report.composite_comment or "方向判断" in report.composite_comment
    assert result.model_dump() == original
    assert report.section_capital["metrics"] == result.metrics
    markdown = render_index_report_markdown(report)
    assert "### 资金流向" in markdown
    assert "建议仓位" not in markdown
    assert "净流出 0.0亿" not in markdown
    assert "北向资金净流出 0.0001 亿" in markdown
    assert "主力资金：无净流入或净流出" in markdown
    compare = IndexCompareReportBuilder().build([ctx], [report])
    assert compare.rows[0]["capital"] == report.tag_capital
    assert compare.rows[0]["capital_display"]["label"] == "方向未记录"
    assert "资金" not in compare.headers
    assert "综合评级" not in compare.headers


def test_partial_capital_preserves_unverified_source_reason_without_fabricated_flow():
    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    ctx.capital_flow = CapitalFlowData(symbol="000300", date=date(2026, 10, 20),
        north_bound=None, notes=["北向源未披露真实净流量，返回零值不能证明净流量为零"])
    result = CapitalFlowAnalyzer().analyze(ctx)
    original = result.model_dump()
    report = IndexReportBuilder().build(ctx, [result])
    text = render_index_report_markdown(report)
    assert "不能证明净流量为零" in report.section_capital["summary"]
    assert "不能证明净流量为零" in str(report.data_quality["limitations"])
    assert "北向资金：暂无数据" in text
    assert "北向资金：无净流入或净流出" not in text
    assert report.section_capital["metrics"] == original["metrics"]
