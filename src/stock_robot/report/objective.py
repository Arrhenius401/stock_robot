"""按报告展示口径组装客观内容，不展开采集和计算中间对象。"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from stock_robot.report.content import ReportContent, metric_table, quality_content
from stock_robot.report.formatter import format_metric_value, stock_news_content
from stock_robot.report.peer_comparison import peer_content


def stock_content(symbol: str, name: str, results: dict, **data: Any) -> ReportContent:
    # 把现成的个股维度数据写入客观报告，并同时呈现覆盖范围和使用限制。
    content = ReportContent(f"{name}（{symbol}）分析报告")
    content.text("生成时间：" + datetime.now(ZoneInfo("Asia/Shanghai")).isoformat())
    content.text(f"市场：{data['market']}；客观数据模式")
    content.section("标的基础概况")
    overview = data["overview"]
    content.table(["项目", "内容"], overview["rows"])
    content.text(overview["note"])
    quality = data["data_quality"]
    content.section("五维度数据")
    dimensions = (("financial", "财务数据"), ("technical", "技术面数据"),
                  ("valuation", "估值数据"), ("industry", "行业对比数据"), ("sentiment", "舆情数据"))
    for number, (key, label) in enumerate(dimensions, start=1):
        content.section(f"{number}. {label}", level=3)
        result = results.get(key)
        if key == "sentiment":
            stock_news_content(content, result.metrics if result else {}, result.summary if result else "")
            continue
        if result is None:
            content.text("该维度数据不足，暂无可用指标。")
            continue
        metrics = result.metrics
        if key == "industry" and metrics.get("comparison"):
            peer_content(content, metrics["comparison"], symbol=symbol, name=name,
                         current_price=data.get("current_price"), stock_pb=data.get("stock_pb"))
        else:
            if result.status != "ok":
                content.text(result.summary)
            view = data["tables"].get(key) or {}
            metric_table(content, view.get("metrics") or {})
            for note in view.get("notes") or []:
                content.text(note)
            for headline in (metrics.get("headlines") or [])[:10]:
                content.text(headline)
    content.section("数据覆盖与时效")
    coverage_text = ""
    if quality.get("coverage") is not None:
        coverage_text = f"数据覆盖：{quality['coverage']}%。{quality.get('coverage_basis', '不表示字段完整度。')}"
    quality_content(content, quality, coverage_text=coverage_text, inline_limitations=True)
    content.section("免责声明")
    from stock_robot.report.market_profile import build_disclaimer

    for paragraph in build_disclaimer(data["profile"]):
        content.text(paragraph)
    return content



def index_content(report: Any) -> ReportContent:
    # 从指数报告的副本准备客观展示，保留原存档和请求标的信息。
    from stock_robot.domains.index.presentation import prepare_index_report

    report = prepare_index_report(report.model_copy(deep=True))
    content = ReportContent(f"指数分析报告：{report.name}（{report.code}）")
    content.text(f"生成时间：{report.generated_at or report.date}；客观数据模式")
    if report.requested_instrument:
        content.text(f"输入为 ETF {report.requested_instrument.get('name')}（{report.requested_instrument.get('symbol')}），本报告分析跟踪指数；ETF 自身表现另列。")

    def rows(section: dict | None) -> None:
        display = (section or {}).get("display") or {}
        table = display.get("table") or {}
        content.table(table.get("columns") or ["指标", "数值"], table.get("rows") or [])
        for note in table.get("notes") or []:
            content.text(note)

    content.section("一、概览")
    price = report.overview["price_table"]
    content.table(price["columns"], price["rows"])
    for note in price.get("notes") or []:
        content.text(note)
    content.section("二、历史表现与技术面")
    content.section("1. 历史表现", level=3)
    performance = report.section_performance or {}
    metrics = performance.get("metrics") or {}
    windows = metrics.get("windows") or []
    if windows:
        keys = ["label", "start_date", "end_date", "sample_count", "return_pct", "max_drawdown_pct", "annualized_volatility_pct"]
        content.table(["区间", "起始日期", "截止日期", "交易日", "区间收益率", "最大回撤", "年化波动率¹"], [
            [format_metric_value(key, window.get(key)) for key in keys] for window in windows])
        content.text(performance["display"]["method_note"])
        for window in windows:
            for note in window.get("notes") or []:
                content.text(f"{window['label']}：{note}")
    else:
        rows(performance)
    display = performance.get("display") or {}
    for key in ("benchmark_rows", "etf_rows"):
        extra = display.get(key) or []
        content.table(["指标", "数值", "说明"], [[row["label"], row["value"], row.get("note", "")] for row in extra])
    content.section("2. 技术状态", level=3)
    rows(report.section_technical)
    if report.section_strategy:
        content.section("3. 策略专项数据", level=3)
        rows(report.section_strategy)
    content.section("三、估值面")
    rows(report.section_valuation)
    if not report.section_valuation["display"]["table"]["rows"]:
        content.text("本次暂无可展示估值数据。")
    content.section("四、资金、宏观与新闻")
    placeholders = (report.index_profile or {}).get("placeholders", {})
    for key, label, section in (
        ("capital", "1. 资金流向", report.section_capital),
        ("macro", "2. 宏观环境", report.section_macro),
        ("sentiment", "3. 市场新闻", report.section_sentiment),
    ):
        content.section(label, level=3)
        if key not in report.visible_sections:
            content.text(placeholders.get(key, {}).get("markdown", "当前指数暂无适用的数据来源。"))
            continue
        section = section or {}
        if key == "sentiment":
            display = section.get("display") or {}
            table = display.get("table") or {}
            content.table(table.get("columns") or ["标题", "来源"], table.get("rows") or [])
            content.text("¹ " + display["note"] if table.get("rows") else display.get("empty_message"))
        else:
            rows(section)
            if not (section.get("display") or {}).get("rows"):
                content.text(placeholders.get(key, {}).get("unavailable", "暂无可展示数据。"))
    content.section("五、数据覆盖与时效")
    quality_content(content, report.data_quality, report.risk_list, inline_limitations=True)
    content.section("六、免责声明")
    for paragraph in report.disclaimer:
        content.text(paragraph)
    return content
