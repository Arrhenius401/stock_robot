"""报告构建器 — 将分析结果组装为 Markdown 报告"""
import html
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader

from data.schemas import AnalysisResult
from report.formatter import (
    STOCK_NEWS_DISPLAY_LIMIT,
    _news_text,
    format_metric_value,
    format_metrics,
    metric_display_name,
)
from report.market_profile import MarketProfile, profile_for, profile_for_label
from report.market_profile import build_disclaimer as profile_disclaimer
from report.peer_comparison import format_peer_comparison_markdown
from report.presentation import compact_quality, stock_overview_view, stock_score_view


def build_disclaimer(*, hk: bool = False, us: bool = False) -> list[str]:
    """兼容既有调用，市场文案由配置提供。"""
    baseline = profile_for("a-shares").disclaimer
    if hk and us:
        return list(baseline)
    return profile_disclaimer(profile_for("hk" if hk else "us" if us else "a-shares"))


_QUALITY_STATUS = {
    "ok": "正常", "partial": "部分数据", "unavailable": "数据不可用", "not_applicable": "不适用",
    "not_collected": "未采集", "collection_failed": "采集失败", "insufficient_sample": "样本不足",
}


def _md_cell(value) -> str:
    """表内生成值只转义 HTML 与竖线，不把日期等普通字符写成实体码。"""
    return (html.escape(str(value), quote=False)
            .replace("|", "&#124;").replace("\n", " ").replace("\r", " "))


def _quality_range(sample: str, cutoff: str) -> str:
    if not cutoff or cutoff == "未记录":
        return sample
    if sample == "未记录":
        return f"截至 {cutoff}"
    return sample if cutoff in sample else f"{sample}；截至 {cutoff}"


def _quality_table(rows) -> str:
    """由精简字段生成五维覆盖表，状态与范围只在此处展示。"""
    prepared = []
    for row in rows:
        sample = _md_cell(row.get("sample") or "未记录")
        cutoff = str(row.get("cutoff") or "未记录")
        prepared.append({
            "title": _md_cell(row.get("title") or "未记录"),
            "status": _QUALITY_STATUS.get(str(row.get("status")), "未记录"),
            "range": _quality_range(sample, cutoff),
            "source": _md_cell(row.get("source") or "未记录"),
        })
    return _md_table(prepared, {"维度": "title", "状态": "status", "数据范围／截至": "range", "来源": "source"})


def _display_width(s: str) -> int:
    """计算字符串显示宽度，CJK 字符计 2，ASCII 计 1"""
    w = 0
    for ch in s:
        # Unicode 全角范围：CJK、全角标点、全角字母数字
        if (
            '一' <= ch <= '鿿'    # CJK 统一汉字
            or '　' <= ch <= '〿'  # CJK 标点
            or '＀' <= ch <= '￯'  # 全角形式
            or '⺀' <= ch <= '⻿'  # CJK 部首补充
            or '⼀' <= ch <= '⿟'  # 康熙部首
            or '︰' <= ch <= '﹏'  # CJK 兼容形式
        ):
            w += 2
        else:
            w += 1
    return w


def table_values(data, headers=None) -> tuple[list[str], list[list[str]]]:
    """Jinja2 filter：将 dict 或 list[dict] 转为对齐的 Markdown 表格"""
    rows = []

    if isinstance(data, dict):
        data = format_metrics(data)
        # 过滤掉列表和仅供 Web 渲染的内部映射，它们在模板中单独展示。
        filtered = {
            k: v
            for k, v in data.items()
            if not isinstance(v, (list, dict)) and k not in {"peer_names", "peer_display_note", "tag", "roe_trend", "amount_basis", "gross_margin_basis"}
            and not (k == "trend_note" and not v)
        }
        if not filtered:
            return [], []
        headers = ["指标", "数值"]
        for k, v in filtered.items():
            rows.append([metric_display_name(k), str(format_metric_value(k, v))])

    elif isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
        if headers is None:
            display_headers = list(data[0].keys())
            data_keys = display_headers
        elif isinstance(headers, dict):
            display_headers = list(headers.keys())
            data_keys = [headers[h] for h in display_headers]
        else:
            display_headers = list(headers)
            data_keys = display_headers
        for item in data:
            row = []
            for key in data_keys:
                val = item.get(key, "")
                if key == "value" and item.get("plain_text"):
                    val = _news_text(val)
                row.append(str(format_metric_value(key, val)))
            rows.append(row)
        headers = display_headers
    else:
        return [], []

    if not rows:
        return [], []

    return list(headers), rows


def _md_table(data, headers=None):
    """将共同表格数据渲染为对齐的 Markdown。"""
    headers, rows = table_values(data, headers)
    if not rows:
        return ""

    # 计算每列最大宽度
    col_widths = [_display_width(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], _display_width(cell))

    def pad_cell(cell: str, width: int) -> str:
        cw = _display_width(cell)
        return cell + " " * (width - cw)

    lines = []
    # 表头
    header_line = "| " + " | ".join(pad_cell(str(h), w) for h, w in zip(headers, col_widths)) + " |"
    lines.append(header_line)
    # 分隔线
    sep_line = "|-" + "-|-".join("-" * w for w in col_widths) + "-|"
    lines.append(sep_line)
    # 数据行
    for row in rows:
        line = "| " + " | ".join(pad_cell(cell, w) for cell, w in zip(row, col_widths)) + " |"
        lines.append(line)

    return "\n".join(lines)


def _report_table(columns: list[str], rows: list[list[str]]) -> str:
    from report.content import ReportContent, render_content

    content = ReportContent("")
    content.table(columns, rows)
    return render_content(content.document, include_title=False).rstrip()


def _number_commentary_headings(text: str) -> str:
    """将综合研判下的标题统一为三级，并按正文出现顺序编号。"""
    number = 0

    def heading(match: re.Match[str]) -> str:
        nonlocal number
        if match.group("fence"):
            return match[0]
        number += 1
        return f"### {number}. {match['title']}"

    return re.sub(r"(?P<fence>^`{3,}[^\n]*\n.*?^`{3,}[ \t]*$)|"
                  r"^#{1,4}[ \t]+(?:(?:\d+[.、．]|\(\d+\))[ \t]*)?(?P<title>[^\n]+)",
                  heading, text, flags=re.MULTILINE | re.DOTALL).strip()


class ReportBuilder:
    def __init__(self):
        template_dir = Path(__file__).parent / "templates"
        self._env = Environment(
            loader=FileSystemLoader(str(template_dir)),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._env.filters["md_table"] = _md_table
        self._env.filters["overview_table"] = lambda rows: _report_table(["项目", "内容"], rows)
        self._env.filters["score_table"] = lambda rows, note: _report_table(
            ["维度", "得分", "配置权重" + ("¹" if note else ""), "主要依据"],
            [[row[key] for key in ("label", "score", "weight", "basis")] for row in rows],
        )
        self._env.filters["plain_text"] = _news_text
        self._env.filters["table_note"] = lambda text: _news_text(text).replace("&#45;", "-")
        self._env.filters["quality_table"] = _quality_table
        from report.content import format_quality_limitations
        from report.formatter import format_news_facts_markdown

        self._env.filters["quality_limitations"] = format_quality_limitations
        self._env.globals["stock_news_display_limit"] = STOCK_NEWS_DISPLAY_LIMIT
        self._env.filters["news_facts_markdown"] = format_news_facts_markdown
        self._env.filters["metric_value"] = lambda value, key: format_metric_value(key, value)
        self._env.filters["metric_name"] = metric_display_name
        self._env.filters["commentary_section"] = _number_commentary_headings
        from report.formatter import risk_display_name
        self._env.filters["risk_display_name"] = risk_display_name
        self._env.filters["risk_labels"] = lambda flags: list(dict.fromkeys(risk_display_name(flag) for flag in flags))

    def build(self, symbol: str, name: str, results: list[AnalysisResult],
              commentary: dict[str, str], no_llm: bool = False,
              industry: str = "未知", year_high: str = "暂无",
              year_low: str = "暂无", price_position: str = "暂无",
              score_rows: list[dict] | None = None,
              base_score: float | None = 0, risk_deduction: float = 0,
              final_score: float | None = 0, risk_flags: list[str] | None = None,
              market_env: dict | None = None,
              signal: dict | None = None,
              data_quality: dict | None = None,
              price_start: str | None = None, price_end: str | None = None, price_bars: int | None = None,
              market: str = "A 股", valuation_display: dict | None = None,
              scoring_method: str | None = None, extra_analysis_enabled: bool = True,
              latest_close: float | None = None, current_price: dict | None = None,
              profile: MarketProfile | None = None, currency_conversion: dict | None = None) -> str:
        profile = profile or profile_for_label(market)
        results_map = {r.dimension: r for r in results}
        if profile.period_basis == "report_period" and "financial" in results_map:
            financial = results_map["financial"]
            metrics = dict(financial.metrics)
            if "latest_quarter" in metrics:
                metrics["report_period"] = metrics.pop("latest_quarter")
            results_map["financial"] = financial.model_copy(update={"metrics": metrics})
        if data_quality and "summary_rows" not in data_quality:
            data_quality = {**data_quality, **compact_quality(data_quality, stock=True)}
        from report.table_notes import stock_table_view

        tables = {dim: stock_table_view(dim, result.metrics, valuation_display if dim == "valuation" else None,
                                       currency_conversion=currency_conversion)
                  for dim, result in results_map.items()}
        overview = stock_overview_view(
            symbol, name, profile.key, industry=industry, latest_close=latest_close, current_price=current_price,
            year_high=year_high, year_low=year_low, price_position=price_position,
            price_start=price_start, price_end=price_end, price_bars=price_bars,
            facts_only=(data_quality or {}).get("report_scope") == "facts_only",
        )
        industry_result = results_map.get("industry")
        comparison = industry_result.metrics.get("comparison") if industry_result else None
        valuation = results_map.get("valuation")
        stock_pb = valuation.metrics.get("pb") if valuation else None
        if not extra_analysis_enabled:
            from report.objective import stock_content

            return stock_content(
                symbol, name, results_map, market=market, overview=overview,
                current_price=current_price, stock_pb=stock_pb,
                tables=tables, data_quality=data_quality or {}, profile=profile,
            ).markdown()
        template = self._env.get_template("report_v2.jinja2")
        return template.render(
            extra_analysis_enabled=extra_analysis_enabled,
            symbol=symbol,
            name=name,
            market=market,
            profile=profile,
            scoring_method=scoring_method,
            generated_at=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
            no_llm=no_llm,
            industry=industry,
            overview=overview,
            peer_markdown=format_peer_comparison_markdown(
                comparison, symbol=symbol, name=name, current_price=current_price, stock_pb=stock_pb,
            ) if comparison else "",
            score_view=stock_score_view(score_rows or [], profile.key, final_score, scoring_method=scoring_method),
            results_map=results_map,
            table_views=tables,
            commentary=commentary,
            base_score=base_score,
            risk_deduction=risk_deduction,
            final_score=final_score,
            risk_flags=risk_flags or [],
            signal=signal,
            data_quality=data_quality,
            price_start=price_start,
            price_end=price_end,
            price_bars=price_bars,
            valuation_display=valuation_display,
            disclaimer=profile_disclaimer(profile),
        )
