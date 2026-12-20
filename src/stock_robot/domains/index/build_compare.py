"""IndexCompareReportBuilder — 多指数横向对比"""
import calendar
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import pairwise
from statistics import stdev

from stock_robot.core.numbers import is_positive_finite, is_valid_percentile
from stock_robot.data.processing.global_index import (
    GLOBAL_STUDY_SYMBOLS,
    STUDY_CLOSE_MARKETS,
    market_now,
)
from stock_robot.data.schemas import (
    IndexAnalysisContext,
    IndexReport,
    IndexValuationData,
)
from stock_robot.report.capital_display import capital_presentation
from stock_robot.report.formatter import format_metric_value
from stock_robot.report.valuation_dates import (
    date_presentation,
    index_date_presentation,
)


@dataclass
class CompareTable:
    """横向对比表格"""
    rows: list[dict] = field(default_factory=list)
    headers: list[str] = field(default_factory=list)
    valuation_cutoff: str = ""
    comparison_end: str = ""


class IndexCompareReportBuilder:
    def build(self, contexts: list[IndexAnalysisContext],
              reports: list[IndexReport]) -> CompareTable:
        # 跨市场目标优先走专用对比口径，其余目标按共同基准组织结果并保留观测日期。
        global_table = build_global_comparison(contexts)
        if global_table is not None:
            return global_table
        headers = [
            "指数名称", "最新点位", "涨跌幅", "PE 分位", "PB 分位",
            "行情日期", "技术状态",
        ]
        rows = []
        views = []
        for ctx in contexts:
            val = ctx.valuation_data
            metrics = {key: getattr(val, key, None) for key in ("pe_percentile", "pb_percentile")}
            views.append(index_date_presentation(val, metrics, strategy=ctx.target.index_style == "strategy"))
        baseline = next((view["baseline"] for view in views if view["baseline"]), None)
        for ctx, report in zip(contexts, reports):
            val = ctx.valuation_data
            # 防御性取值：报告结构不完整（如 mock/异常数据）时降级为 N/A，不中断整个管道
            overview = report.overview if isinstance(report.overview, dict) else {}
            change_pct = overview.get("change_pct")
            change_str = format_metric_value("change_pct", change_pct)
            view = views[len(rows)]
            def percentile_text(value, snapshot, key, val=val, view=view):
                if not isinstance(val, IndexValuationData):
                    return "暂无数据"
                if (val.valuation_valid if key == "pe_percentile" else val.pb_sample_count >= 252) and is_positive_finite(snapshot) and is_valid_percentile(value):
                    return date_presentation({key: value}, view["dates"], baseline=baseline)["metrics"][key]
                return "历史样本不足或指标不适用"
            rows.append({
                "name": ctx.target.name,
                "latest": format_metric_value("latest_close", overview.get("latest_close")),
                "change": change_str,
                "pe_pct": percentile_text(val.pe_percentile if val else None, val.pe_ttm if val else None, "pe_percentile"),
                "pb_pct": percentile_text(val.pb_percentile if val else None, val.pb if val else None, "pb_percentile"),
                "price_date": str(max((p.trade_date for p in ctx.price_data), default="未记录")),
                "technical": report.section_technical.get("summary") or "证据不足",
                "trend": report.tag_technical,
                "valuation": report.tag_valuation,
                "capital": "N/A" if ctx.target.index_style == "strategy" else report.tag_capital,
                "capital_display": {"label": "不适用", "tone": "gray"} if ctx.target.index_style == "strategy"
                else capital_presentation(report.section_capital),
                "composite": "不生成整体方向评级",
            })
        cutoff = date_presentation({}, {}, baseline=baseline)["cutoff"]
        return CompareTable(headers=headers, rows=rows, valuation_cutoff=cutoff)


def build_global_comparison(contexts: list[IndexAnalysisContext], *, as_of: datetime | None = None) -> CompareTable | None:
    """同日截止，指标保留各市场自己的交易日路径。"""
    if {ctx.target.symbol for ctx in contexts} != GLOBAL_STUDY_SYMBOLS or len(contexts) != len(GLOBAL_STUDY_SYMBOLS):
        return None
    if any(ctx.target.return_type != "price" for ctx in contexts):
        return None
    now = as_of or market_now()
    series = {
        ctx.target.symbol: {p.trade_date: p.close for p in ctx.price_data
                            if p.symbol == ctx.target.symbol and is_positive_finite(p.close)
                            and p.trade_date <= STUDY_CLOSE_MARKETS[ctx.target.symbol].latest_possible_close(now)}
        for ctx in contexts
    }
    common = set.intersection(*(set(prices) for prices in series.values()))
    if not common:
        return CompareTable(valuation_cutoff="六个市场暂无共同收盘日")
    end = max(common)
    headers = ["指数名称", "计价", "窗口", "实际起止", "交易日", "价格收益", "最大回撤", "年化波动", "覆盖"]
    rows = []
    for ctx in contexts:
        prices = series[ctx.target.symbol]
        currency = STUDY_CLOSE_MARKETS[ctx.target.symbol].currency
        for years in (1, 5):
            year = end.year - years
            bound = date(year, end.month, min(end.day, calendar.monthrange(year, end.month)[1]))
            days = [day for day in sorted(prices) if bound <= day <= end]
            values = [prices[day] for day in days]
            daily = [b / a - 1 for a, b in pairwise(values)]
            peak, drawdown = values[0], 0.0
            for value in values:
                peak = max(peak, value)
                drawdown = min(drawdown, value / peak - 1)
            ret = 100 * (values[-1] / values[0] - 1) if daily else None
            dd = 100 * drawdown if daily else None
            vol = 100 * stdev(daily) * math.sqrt(252) if len(daily) >= 60 else None
            complete = min(prices) <= bound and len(days) >= 2
            source = ctx.collection_records.get("index_price")
            coverage_note = "达到起点" if complete else "历史不足"
            if source and (source.cache_status == "stale" or source.result_state in {"partial", "failed"}):
                coverage_note += " · 行情降级"
            if any((b - a).days > 5 for a, b in pairwise(days)):
                coverage_note += " · 存在交易日间隔"
            rows.append({
                "name": ctx.target.name, "symbol": ctx.target.symbol, "period": f"{years * 12}m",
                "start": str(days[0]), "end": str(end), "sample_count": len(days),
                "return_pct": ret, "max_drawdown_pct": dd, "annualized_volatility_pct": vol,
                "coverage": "complete" if complete else "partial",
                "price_source": source.source if source else "未记录",
                "计价": currency, "窗口": f"近{years}年", "实际起止": f"{days[0]} 至 {end}", "交易日": len(days),
                "价格收益": format_metric_value("return_pct", ret), "最大回撤": format_metric_value("return_pct", dd),
                "年化波动": format_metric_value("return_pct", vol), "覆盖": coverage_note,
            })
    note = f"共同收盘 {end} · 本币价格指数 · 各市场本地交易日 · 252日年化"
    return CompareTable(rows, headers, note, str(end))


def render_global_comparison_markdown(comparison: CompareTable) -> str:
    """复用对比表结构导出可核对的样报。"""
    from stock_robot.report.builder import _md_table

    return "\n\n".join((
        "# 六市场指数对比", comparison.valuation_cutoff,
        _md_table(comparison.rows, {
            **{header: "name" if header == "指数名称" else header for header in comparison.headers},
            "行情来源": "price_source",
        }),
    )) + "\n"
