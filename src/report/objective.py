"""按报告展示口径组装客观内容，不展开采集和计算中间对象。"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from report.content import ReportContent, metric_table, news_content, quality_content
from report.formatter import format_metric_value


def stock_content(symbol: str, name: str, results: dict, **data: Any) -> ReportContent:
    content = ReportContent(f"{name}（{symbol}）分析报告")
    content.text("生成时间：" + datetime.now(ZoneInfo("Asia/Shanghai")).isoformat())
    content.text(f"市场：{data['market']}；客观数据模式")
    content.section("标的基础概况")
    price = data.get("current_price") or {}
    rows = [["股票名称", name], ["股票代码", symbol], ["所属行业", data["industry"]],
            ["当前价格", f"{format_metric_value('latest_close', price.get('value', data.get('latest_close')))}（{price.get('note', '')}）"]]
    if price.get("source"):
        rows.append(["行情来源", price["source"]])
    quality = data["data_quality"]
    if quality.get("report_scope") != "facts_only":
        rows += [["采集区间最高价", data.get("year_high")], ["采集区间最低价", data.get("year_low")],
                 ["采集区间价格位置", data.get("price_position")],
                 ["行情区间", f"{data.get('price_start') or '未记录'} 至 {data.get('price_end') or '未记录'}（{data.get('price_bars') or 0} 个交易日）"]]
    rows.append(["展示币种", "美元" if data["profile"].key == "us" else "人民币"])
    content.table(["项目", "内容"], rows)
    for key, label in (("financial", "财务量化数据"), ("technical", "技术面量化数据"),
                       ("valuation", "估值量化数据"), ("industry", "行业对比量化数据"), ("sentiment", "相关新闻")):
        if key == "technical" and quality.get("report_scope") == "facts_only":
            continue
        content.section(label)
        result = results.get(key)
        if result is None:
            content.text("该维度数据不足，暂无可用指标。")
            continue
        metrics = result.metrics
        if key == "sentiment":
            news_content(content, metrics)
        elif key == "industry" and metrics.get("comparison"):
            peer_content(content, metrics["comparison"])
        else:
            if result.status != "ok":
                content.text(result.summary)
            view = data["tables"].get(key) or {}
            metric_table(content, view.get("metrics") or {})
            for note in view.get("notes") or []:
                content.text(note)
            for trend in metrics.get("operating_trends") or []:
                content.text(trend)
            for headline in (metrics.get("headlines") or [])[:10]:
                content.text(headline)
    content.section("数据覆盖与时效")
    quality_content(content, quality)
    if quality.get("coverage") is not None:
        content.text(f"数据覆盖：{quality['coverage']}%。{quality.get('coverage_basis', '不表示字段完整度。')}")
    content.section("免责声明")
    from report.market_profile import build_disclaimer

    for paragraph in build_disclaimer(data["profile"]):
        content.text(paragraph)
    return content


def peer_content(content: ReportContent, comparison: dict) -> None:
    from report.peer_comparison import COMPARISON_METHOD, comparison_value

    rank = comparison.get("market_cap_rank") or {}
    number, total = rank.get("rank"), rank.get("total")
    rank_text = f"第 {number}／{total} 家" if type(number) is int and type(total) is int and 1 <= number <= total else "暂缺"
    content.table(["项目", "内容"], [
        ["同行范围", comparison.get("scope")], ["同行数量", f"{comparison.get('peer_count', 0)} 家，不含本公司"],
        ["同行市值排名", rank_text], ["市值数据日期", rank.get("as_of") or "未记录"],
        ["同日市值覆盖", rank.get("coverage") or "未记录"],
        ["行业名单日期", comparison.get("classification_as_of") or "未记录"]])
    periods = comparison.get("periods") or {}
    blocks = [("估值对比", comparison.get("valuation") or {})]
    blocks += [(f"经营表现 · {label}", periods.get(key) or {}) for key, label in (("annual", "完整年度"), ("latest", "最新一期"))
               if key in periods or not str(comparison.get("scope", "")).startswith("东财美股")]
    if (comparison.get("financial_special") or {}).get("metrics"):
        blocks.append(("银行专项指标", comparison["financial_special"]))
    for label, block in blocks:
        content.section(label, level=3)
        for key, prefix in (("label", "期间"), ("start", "开始"), ("end", "截止"),
                            ("as_of", "估值日期"), ("basis", "口径"), ("source", "来源"), ("reason", "限制")):
            if block.get(key):
                content.text(f"{prefix}：{block[key]}")
        rows = []
        for metric in block.get("metrics") or []:
            enough = (metric.get("sample_count") or 0) >= 5
            unit = metric.get("unit", "")
            rows.append([metric.get("label", metric.get("key", "指标")), comparison_value(metric.get("target"), unit),
                         comparison_value(metric.get("median"), unit) if enough else "样本不足",
                         comparison_value(metric.get("percentile"), "percent") if enough else "—",
                         f"{metric.get('sample_count', 0)} 家", metric.get("reason", "")])
        content.table(["指标", "目标公司", "同行中位数", "数值分位", "有效同行", "说明"], rows)
        if not rows and not block.get("reason"):
            content.text("暂无可比较指标")
        if block.get("show_source_rows"):
            content.table(["代码", "来源", "PB期间（PB_SOURCE）"], [
                [row.get("symbol"), row.get("source"), row.get("pb_source") or "期间未核实"]
                for row in [block.get("target") or {}, *(block.get("peers") or [])] if row])
        for note in [*block.get("notes", []), *block.get("errors", [])]:
            content.text(note)
    for note in dict.fromkeys([*COMPARISON_METHOD, *comparison.get("notes", []), *comparison.get("errors", [])]):
        content.text(note)


def index_content(report: Any) -> ReportContent:
    content = ReportContent(f"指数分析报告：{report.name}（{report.code}）")
    content.text(f"生成时间：{report.generated_at or report.date}；客观数据模式")
    if report.requested_instrument:
        content.text(f"输入为 ETF {report.requested_instrument.get('name')}（{report.requested_instrument.get('symbol')}），本报告分析跟踪指数；ETF 自身表现另列。")

    def rows(section: dict | None) -> None:
        display = (section or {}).get("display") or {}
        content.table(["指标" + display.get("table_note_marker", ""), "数值", "说明"], [
            [row["label"], row["value"], row.get("note", "")] for row in display.get("rows", [])])
        for note in display.get("table_notes", []):
            content.text(note)

    content.section("概览")
    rows({"display": {"rows": report.overview.get("display_rows", [])}})
    content.section("历史表现")
    performance = report.section_performance or {}
    content.text(performance.get("summary"))
    metrics = performance.get("metrics") or {}
    windows = metrics.get("windows") or []
    if windows:
        keys = ["label", "start_date", "end_date", "sample_count", "return_pct", "max_drawdown_pct", "annualized_volatility_pct"]
        content.table(["区间", "起始日期", "截止日期", "交易日", "区间收益率", "最大回撤", "年化波动率"], [
            [format_metric_value(key, window.get(key)) for key in keys] for window in windows])
        for window in windows:
            for note in window.get("notes") or []:
                content.text(f"{window['label']}：{note}")
    else:
        rows(performance)
    display = performance.get("display") or {}
    for key in ("benchmark_rows", "etf_rows"):
        rows({"display": {"rows": display.get(key) or []}})
    if display.get("benchmark_rows"):
        content.text(f"基准 {metrics.get('benchmark_symbol')}；共同交易日 {metrics.get('benchmark_start_date')} 至 {metrics.get('benchmark_end_date')}，{metrics.get('benchmark_sample_count')} 日。")
    placeholders = (report.index_profile or {}).get("placeholders", {})
    for key, label, section in (
        ("technical", "技术状态", report.section_technical), ("strategy", "策略专项数据", report.section_strategy),
        ("valuation", "估值面", report.section_valuation), ("capital", "资金流向", report.section_capital),
        ("macro", "宏观环境", report.section_macro), ("sentiment", "相关新闻", report.section_sentiment),
    ):
        if key == "strategy" and not section:
            continue
        content.section(label)
        if key in {"capital", "macro", "sentiment"} and key not in report.visible_sections:
            content.text(placeholders.get(key, {}).get("markdown", "当前指数暂无适用的数据来源。"))
            continue
        section = section or {}
        content.text(section.get("summary"))
        if key == "sentiment":
            items = (section.get("display") or {}).get("items") or []
            news_content(content, {"items": items})
        else:
            rows(section)
            if not (section.get("display") or {}).get("rows"):
                content.text(placeholders.get(key, {}).get("unavailable", "暂无可展示数据。"))
    content.section("数据覆盖与时效")
    quality_content(content, report.data_quality, report.risk_list)
    content.section("免责声明")
    for paragraph in report.disclaimer:
        content.text(paragraph)
    return content
