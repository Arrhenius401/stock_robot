"""报告格式化器 — 文件保存和终端渲染"""
import hashlib
import html
import json
import logging
import math
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from rich.console import Group
from rich.markdown import Markdown
from rich.table import Table

from stock_robot.core.numbers import is_finite_number

if TYPE_CHECKING:
    from stock_robot.report.content import ReportContent

logger = logging.getLogger(__name__)

STOCK_NEWS_DISPLAY_LIMIT = 10


def format_hk_news_markdown(metrics: dict[str, Any]) -> str:
    """沿用普通新闻项目列表，只展示标题、时间和媒体，不输出链接。"""
    def stamp(value: Any) -> str:
        try:
            return datetime.fromisoformat(str(value)).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return str(value)

    lines = []
    for item in metrics.get("news_items", [])[:STOCK_NEWS_DISPLAY_LIMIT]:
        media = "、".join(dict.fromkeys(str(link.get("media") or "来源未标注") for link in item.get("links", []))) or "来源未标注"
        lines.append(f"\n- {_news_text(item.get('title', ''))}（{_news_text(stamp(item.get('published_at', '')))} · {_news_text(media)}）")
    return "\n".join(lines)


def _news_text(value: Any) -> str:
    """用字符实体保护资讯纯文本，兼容标准 Markdown 和本地字生图解码。"""
    clean = html.escape(str(value), quote=False).replace("\n", " ").replace("\r", " ")
    return re.sub(r"([\\`*_{}\[\]()#+.!|>~-])", lambda match: f"&#{ord(match[0])};", clean)


def _news_url(value: Any) -> str | None:
    """仅允许完整 HTTP 链接，并转义 Markdown 目标中的控制字符。"""
    from urllib.parse import quote, urlsplit

    try:
        raw = str(value or "").strip()
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return None
    except ValueError:
        return None
    return quote(raw, safe=":/?&=#%+;,@!$*'~-._")


def sentiment_display_items(metrics: dict[str, Any]) -> list[dict[str, Any]]:
    """保留原新闻的全部来源，并合并标注依据，不能用标注子集隐藏成功列表。"""
    assessed = [item for item in metrics.get("all_items", []) if isinstance(item, dict)]
    news = [item for item in metrics.get("news_items", []) if isinstance(item, dict)]
    if not news:
        return assessed

    def identity(item: dict[str, Any]) -> tuple[str, str]:
        return str(item.get("title") or ""), str(item.get("publish_date") or item.get("published_at") or "")[:10]

    by_id = {item["item_id"]: item for item in assessed if item.get("item_id")}
    by_date_title = {identity(item): item for item in assessed}
    combined = [{**(by_id.get(item.get("item_id")) or by_date_title.get(identity(item), {})), **item} for item in news]
    identities = {identity(item) for item in news}
    combined.extend(item for item in assessed if identity(item) not in identities)
    return combined


STOCK_NEWS_COLUMNS = ["发布日期", "标题", "来源"]


def stock_news_rows(metrics: dict[str, Any], *, limit: int = STOCK_NEWS_DISPLAY_LIMIT,
                    source: str = "") -> list[dict[str, Any]]:
    """共用新闻事实，优先保留原始新闻及公告的顺序与来源。"""
    items = metrics.get("news_items") or metrics.get("items") or metrics.get("all_items") or metrics.get("headlines") or []
    rows = []
    for item in items:
        if isinstance(item, str):
            item = {"title": item}
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            continue
        stamp = item.get("publish_date") or item.get("published_at")
        links = item.get("links") or [{"url": item.get("url"), "media": item.get("media") or item.get("source")}]
        sources = [{"label": str(link.get("media") or link.get("source") or source or "来源未标注"), "url": _news_url(link.get("url"))}
                   for link in links if isinstance(link, dict)]
        for entry in sources:
            if entry["label"] in {"未记录", "来源未标注"} and source:
                entry["label"] = source
            if entry["label"] == "announcement":
                entry["label"] = "公司公告"
        rows.append({"date": str(stamp)[:10] if stamp else "日期未记录", "title": item["title"],
                     "sources": sources or [{"label": "来源未标注", "url": None}]})
    return rows[:limit]


def news_table_view(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """来源只展示名称；本次展示的新闻均无日期时省略日期列。"""
    dates = [str(row.get("date") or "")[:10] for row in rows]
    has_date = any(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in dates)
    return {"columns": list(STOCK_NEWS_COLUMNS) if has_date else ["标题", "来源"], "rows": [
        ([day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else "—"] if has_date else [])
        + [row["title"], "、".join(dict.fromkeys(link["label"] for link in row["sources"]))]
        for row, day in zip(rows, dates, strict=True)
    ]}


def stock_news_empty_message(summary: str = "") -> str:
    if summary.startswith("新闻暂时获取失败"):
        return "新闻暂时获取失败。"
    if summary.startswith("本次检索未获得近30天有效记录"):
        return "本次检索未获得近30天有效记录。"
    return "本次暂无可展示新闻。"


def stock_news_content(content: "ReportContent", metrics: dict[str, Any], summary: str = "") -> None:
    rows = stock_news_rows(metrics)
    if not rows:
        content.text(stock_news_empty_message(summary))
        return
    table = news_table_view(rows)
    content.table(table["columns"], table["rows"])


def format_news_facts_markdown(metrics: dict[str, Any], summary: str = "") -> str:
    """三市场个股新闻表仅展示日期、标题和来源。"""
    from stock_robot.report.content import ReportContent, render_content

    content = ReportContent("")
    stock_news_content(content, metrics, summary)
    return render_content(content.document, include_title=False).rstrip()


def format_sentiment_risk_markdown(metrics: dict[str, Any]) -> str:
    """新舆情口径同时披露原风险、反向参与值和可追溯样本。"""
    risk, participation = metrics.get("risk_score"), metrics.get("participation_score")
    lines = ["**舆情原风险分：** " + (f"{risk:.1f}/10" if is_finite_number(risk) else "无法评估") + "（越高风险越大）",
             "", "**综合参与分：** " + (f"{participation:.1f}/10" if is_finite_number(participation) else "暂无") + " · 权重5%",
             "", f"评估窗口：{_news_text(metrics.get('window_start') or '未记录')} 至 {_news_text(metrics.get('window_end') or '未记录')}；已评估{_news_text(metrics.get('evaluated_count', 0))}条。"]
    reason = metrics.get("assessment_reason")
    if reason:
        lines += ["", _news_text(reason)]
    items = sentiment_display_items(metrics)
    if items:
        lines += ["", "#### 采集样本与来源"]
    for item in items[:STOCK_NEWS_DISPLAY_LIMIT]:
        if not isinstance(item, dict):
            continue
        state = ("与目标无直接关联" if item.get("related") is False else "不可评估" if item.get("assessable") is False
                 else "有效相关样本" if item.get("related") is True and item.get("assessable") is True else "标注状态未记录")
        stamp = item.get("publish_date") or item.get("published_at") or "日期未记录"
        links = item.get("links") or [{"url": item.get("url"), "media": item.get("media") or item.get("source")}]
        sources = []
        for link in links:
            if not isinstance(link, dict):
                continue
            label = _news_text(link.get("media") or "来源未标注")
            url = _news_url(link.get("url"))
            sources.append(f"[{label}](<{url}>)" if url else label)
        lines += ["", f"- {_news_text(item.get('title', ''))}（{_news_text(stamp)} · {'、'.join(dict.fromkeys(sources)) or '来源未标注'} · {state}）"]
        if item.get("evidence"):
            lines.append(f"  依据：{_news_text(item['evidence'])}")
    return "\n".join(lines)


_STOCK_SYMBOL_PATTERN = r"(?:\d{6}|\d{5}\.HK|[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,2})?)"

_SEP_RE = re.compile(r'^\|[-\s:|]+\|$')

METRIC_DISPLAY_NAMES = {
    "market_cap": "总市值",
    "total_shares": "总股本",
    "display_currency": "展示币种",
    "operating_trends": "经营趋势",
    "trend_note": "趋势分析限制",
    "cash_flow_source": "经营现金流来源",
    "deducted_net_profit": "扣非净利润",
    "ps_as_of": "PS数据日期",
    "reported_annual_roe": "年度披露 ROE（未年化）",
    "amount_currency_reason": "金额币种核验",
    "reported_revenue": "营业收入（SEC，不含投资损益，单季）",
    "reported_revenue_ttm": "营业收入（SEC，不含投资损益，TTM）",
    "reported_revenue_basis": "SEC 营业收入口径",
    "reported_revenue_source": "SEC 营业收入来源",
    "reported_revenue_period": "SEC 营业收入期间",
    "amount_basis": "财务金额口径",
    "revenue_basis": "营收科目口径",
    "gross_margin_basis": "毛利率计算口径",
    "net_margin_basis": "净利率计算口径（仅展示）",
    "cash_flow_limitation": "现金流明细限制",
    "valuation_applicability": "估值适用性",
    "historical_valuation_applicability": "独立历史分位适用性",
    "applicable": "可用于高低估判断",
    "reason": "原因",
    "pe_snapshot_basis": "单张PE计算口径",
    "pe_snapshot_source_url": "单张PE官方来源",
    "pe_snapshot_as_of": "单张PE数据日期",
    "pe_snapshot": "官方单张市盈率",
    "pe_as_of": "PE数据日期",
    "pb_as_of": "PB数据日期",
    "pe_basis": "PE计算口径",
    "pb_basis": "PB计算口径",
    "pe_source_url": "PE官方来源",
    "pb_source_url": "PB官方来源",
    "pe_sample_count": "PE有效交易日样本数",
    "pb_sample_count": "PB有效交易日样本数",
    "valuation_notes": "估值数据覆盖说明",

    "latest_quarter": "最新报告期",
    "report_period": "最新报告期",
    "revenue": "营业收入",
    "net_profit": "净利润",
    "net_profit_ttm": "TTM 净利润",
    "total_assets": "总资产",
    "total_equity": "股东权益",
    "common_equity": "普通股东权益",
    "basic_eps": "基本每股收益",
    "net_interest_income_ratio_pct": "净利息收入占比",
    "provision_to_revenue_pct": "拨备／营收",
    "loan_to_deposit_pct": "贷存比",
    "loan_to_assets_pct": "贷款／资产",
    "roe_pct": "银行 ROE",
    "roa_pct": "银行 ROA",
    "净息差": "净息差",
    "净利差": "净利差",
    "资本充足率": "资本充足率",
    "偿付能力充足率": "偿付能力充足率",
    "operating_cash_flow": "经营活动现金流",
    "capital_expenditure": "资本开支",
    "free_cash_flow": "自由现金流",
    "cash_flow_period": "现金流期间与口径",
    "capital_expenditure_latest": "最近完整年度资本开支（非 TTM）",
    "free_cash_flow_latest": "最近完整年度自由现金流（非 TTM）",
    "cash_flow_latest_period": "最近完整年度现金流期间与币种",
    "operating_cash_flow_per_share": "每股经营现金流",
    "revenue_growth_yoy": "营收同比增长",
    "profit_growth_yoy": "净利润同比增长",
    "deducted_profit_growth_yoy": "扣非净利润同比增长",
    "cash_flow_growth_yoy": "经营现金流同比增长",
    "yoy_basis": "同比口径与来源",
    "roe": "ROE",
    "roe_basis": "ROE 期间与口径",
    "gross_margin": "毛利率",
    "net_margin": "净利率",
    "latest_close": "最新收盘价",
    "ma_5": "5 日均线",
    "ma_20": "20 日均线",
    "ma_60": "60 日均线",
    "volume_ratio": "近5日与此前20日均量比",
    "macd_dif": "MACD DIF",
    "macd_dea": "MACD DEA",
    "macd_bar": "MACD 柱值",
    "year_high": "采集区间最高价",
    "year_low": "采集区间最低价",
    "pe_ttm": "PE(TTM)",
    "pe_static": "PE（静）",
    "pe_lyr": "PE（静）",
    "pb": "PB",
    "ps_ttm": "PS(TTM)",
    "pe_percentile": "PE 分位",
    "pb_percentile": "PB 分位",
    "dividend_yield": "股息率",
    "valuation_valid": "估值样本有效",
    "percentile_lookback_years": "分位回看年限",
    "sample_start": "样本起始日期",
    "sample_end": "样本结束日期",
    "industry": "所属行业",
    "sector": "所属板块",
    "peer_scope": "同业口径",
    "peer_industry": "可比行业",
    "peers": "同行业公司",
    "peer_total": "全部同行数（不含本公司）",
    "peer_display_note": "同行展示范围",
    "top_peers": "头部同行公司",
    "roe_trend": "净资产收益率走势",
    "quarter": "报告期",
    "headlines": "近期新闻",
    "top_headlines": "近期要闻",
    "peer_count": "有效同行数（不含本公司）",
    "industry_median_pe": "行业 PE(TTM) 中位数",
    "industry_median_pb": "行业 PB 中位数",
    "target_pe_premium": "相对行业 PE 溢价",
    "target_market_cap_rank": "行业市值排名",
    "classification_scheme": "分类体系",
    "industry_source": "行业数据来源",
    "industry_data_date": "行业数据日期",
    "industry_scheme_note": "分类口径说明",
    "target_pe": "目标 PE（行业池口径）",
    "target_pb": "目标 PB（行业池口径）",
    "target_pe_percentile": "相对行业 PE 分位",
    "target_pb_percentile": "相对行业 PB 分位",
    "peer_pe_sample": "有效 PE 样本数",
    "peer_pb_sample": "有效 PB 样本数",
    "headline_count": "新闻数量",
    "date": "数据日期",
    "north_bound": "北向资金净流入",
    "main_net_inflow": "主力资金净流入",
    "margin_balance": "融资余额",
    "margin_change": "融资余额较前一交易日变化",
    "pmi": "PMI",
    "shibor_3m": "3 月期 Shibor",
    "cpi_yoy": "CPI 同比",
    "usd_cny": "美元兑人民币",
    "shibor_percentile": "Shibor 分位",
    "pmi_percentile": "PMI 分位",
    "tag": "信号标签",
}

RISK_DISPLAY_NAMES = {
    "negative_equity": "净资产为负（资不抵债风险）",
    "roe_low": "净资产收益率偏低",
    "high_debt": "资产负债率偏高",
    "cash_flow_mismatch": "经营现金流与净利润不匹配",
    "high_pe_premium": "市盈率分位偏高",
    "industry_weak_margin": "毛利率弱于行业",
    "bearish_ma": "均线呈空头排列",
    "volume_bearish": "放量下跌风险",
    "major_negative_news": "存在重大负面舆情",
}


def metric_display_name(key: object) -> str:
    """返回指标的中文显示名，未知指标保留原键名。"""
    text = str(key)
    return METRIC_DISPLAY_NAMES.get(text, text)


_PRICE_KEYS = {"latest_close", "latest_price", "year_high", "year_low", "ma_5", "ma_20", "ma_60"}
_MULTIPLE_KEYS = {"pe_static", "pe_lyr", "pe_ttm", "pe_snapshot", "pb", "ps_ttm", "industry_median_pe", "industry_median_pb",
                  "target_pe", "target_pb"}
_RATIO_KEYS = {"roe", "gross_margin", "net_margin", "revenue_growth_yoy", "profit_growth_yoy",
               "deducted_profit_growth_yoy", "cash_flow_growth_yoy", "industry_median_gross_margin", "reported_annual_roe"}
_PERCENT_KEYS = {"change_pct", "pe_percentile", "pb_percentile", "target_pe_premium", "dividend_yield",
                 "shibor_3m", "cpi_yoy", "shibor_percentile", "pmi_percentile",
                 "target_pe_percentile", "target_pb_percentile"}
# 这些字段在适配层按基本货币单位记录；币种由各报告上下文披露，不由上市地推断。
_AMOUNT_KEYS = {"revenue", "net_profit", "net_profit_ttm", "deducted_net_profit", "total_assets", "total_equity", "common_equity",
                "operating_cash_flow", "capital_expenditure", "free_cash_flow",
                "capital_expenditure_latest", "free_cash_flow_latest", "market_cap", "reported_revenue", "reported_revenue_ttm"}
_ONE_DIGIT_KEYS = {"score", "base_score", "final_score", "risk_deduction"}
_THREE_DIGIT_KEYS = {"macd_dif", "macd_dea", "macd_bar"}
_TWO_DIGIT_KEYS = {"volume_ratio", "operating_cash_flow_per_share", "basic_eps", "pmi", "usd_cny"}


def _fixed_number(value: float, digits: int) -> str:
    """避免二进制尾数和负零；极小非零价格由调用者另行保留。"""
    text = f"{value:,.{digits}f}"
    return text.removeprefix("-") if round(value, digits) == 0 else text


def format_metric_value(key: object, value: Any) -> Any:
    """只按已知字段口径格式化显示，不改动计算或持久化数值。"""
    key = str(key)
    if value is None or (isinstance(value, str) and value == "N/A"):
        return ("源未提供可核验的普通股东权益；不以股东权益替代"
                if key == "common_equity" else "暂无数据")
    if isinstance(value, float) and not math.isfinite(value):
        return "数据异常"
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not is_finite_number(value):
        return value
    if key in {"north_bound", "margin_balance", "margin_change"}:
        sign = "+" if key == "margin_change" and value > 0 else ""
        return sign + (f"{value:.8g}" if value != 0 and round(value, 2) == 0 else _fixed_number(value, 2)) + " 亿"
    if key == "main_net_inflow":
        return (f"{value:.8g}" if value != 0 and round(value, 2) == 0 else _fixed_number(value, 2)) + "（原始单位未记录）"
    if key in _AMOUNT_KEYS:
        unit, divisor = (" 亿", 1e8) if abs(value) >= 1e8 else (" 万", 1e4) if abs(value) >= 1e4 else ("", 1)
        return _fixed_number(value / divisor, 2) + unit
    if key in _RATIO_KEYS:
        return _fixed_number(value * 100, 2) + "%"
    if key in _PERCENT_KEYS or key.endswith("_pct"):
        return _fixed_number(value, 2) + "%"
    if key in _MULTIPLE_KEYS:
        text = _fixed_number(value, 2)
        return text + "（不适用于高低估判断）" if value <= 0 else text
    if key in _PRICE_KEYS:
        return f"{value:.8g}" if value != 0 and round(value, 2) == 0 else _fixed_number(value, 2)
    if key in _THREE_DIGIT_KEYS:
        return _fixed_number(value, 3)
    if key in _ONE_DIGIT_KEYS:
        return _fixed_number(value, 1)
    if key in _TWO_DIGIT_KEYS:
        return _fixed_number(value, 2)
    return value


def _format_comparison_facts(comparison: dict[str, Any]) -> dict[str, Any]:
    """比较快照使用显式单位；百分数与财务小数比例不能共用转换。"""
    from stock_robot.report.peer_comparison import comparison_value

    def block_facts(block: dict[str, Any]) -> dict[str, Any]:
        # 为同行比较结构补齐各指标的展示单位，保留原有来源数据供其他消费者复用。
        formatted = dict(block)
        units = {"pe_ttm": "multiple", "pb": "multiple", "revenue_growth_yoy": "percent",
                 "net_margin": "percent", "roe": "percent"}
        metrics = []
        for metric in block.get("metrics", []):
            item = dict(metric)
            unit = metric.get("unit", "")
            units[metric.get("key", "")] = unit
            for key in ("target", "median"):
                if key in metric and unit in {"percent", "multiple"}:
                    item[key] = comparison_value(metric[key], unit)
            if "percentile" in metric:
                item["percentile"] = comparison_value(metric["percentile"], "percent")
            metrics.append(item)
        if "metrics" in block:
            formatted["metrics"] = metrics
        if "peers" in block:
            formatted["peers"] = [
                {key: comparison_value(value, units[key])
                 if key in units and units[key] in {"percent", "multiple"} else value
                 for key, value in peer.items()}
                for peer in block["peers"]
            ]
        return formatted

    formatted = dict(comparison)
    if isinstance(comparison.get("valuation"), dict):
        formatted["valuation"] = block_facts(comparison["valuation"])
    if isinstance(comparison.get("periods"), dict):
        formatted["periods"] = {key: block_facts(value) if isinstance(value, dict) else value
                                for key, value in comparison["periods"].items()}
    if isinstance(comparison.get("financial_special"), dict):
        formatted["financial_special"] = block_facts(comparison["financial_special"])
    return formatted


def format_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """模型事实及嵌套表格使用字段语义，保留代码、日期与未知字段。"""
    def display(key: str, value: Any) -> Any:
        if isinstance(value, dict):
            if key == "comparison":
                return _format_comparison_facts(value)
            formatted = format_metrics(value)
            if key == "annual_roe" and "value" in value:
                # 年度 ROE 独立事实的 value 为小数比例，不能被模型当作已格式化百分数。
                formatted["value"] = format_metric_value("roe", value["value"])
            return formatted
        if isinstance(value, list):
            return [display(key, item) for item in value]
        return format_metric_value(key, value)

    formatted = {key: display(key, value) for key, value in metrics.items()}
    applicability = metrics.get("valuation_applicability")
    if isinstance(applicability, dict):
        for snapshot, derived in (("pe_ttm", "pe_percentile"), ("pb", "pb_percentile")):
            historical = metrics.get("historical_valuation_applicability", {})
            historical_rule = historical.get(derived, {}) if isinstance(historical, dict) else {}
            # 港股同源历史已独立校验；快照缺项不能覆盖其有效分位，旧 A 股路径不变。
            if (isinstance(historical_rule, dict) and historical_rule.get("applicable") is True
                    and metrics.get(derived) is not None):
                continue
            rule = applicability.get(snapshot, {})
            if isinstance(rule, dict) and not rule.get("applicable"):
                formatted[derived] = "不适用" if metrics.get(snapshot) is not None else rule.get("reason", "暂无数据")
            elif metrics.get(derived) is None:
                formatted[derived] = (historical_rule.get("reason") if isinstance(historical_rule, dict)
                                      else None) or "历史样本不足"
        if metrics.get("target_pe_premium") is None:
            formatted["target_pe_premium"] = "不适用" if not applicability.get("pe_ttm", {}).get("applicable") else "暂无可比数据"
    return formatted


def risk_display_name(key: object) -> str:
    """返回风险标签的中文显示名，未知标签保留原值。"""
    text = str(key)
    return RISK_DISPLAY_NAMES.get(text, text)


def _is_separator(line: str) -> bool:
    """检测 Markdown 表格分隔行"""
    return bool(_SEP_RE.match(line.strip()))


def _parse_table(lines: list[str]) -> Table:
    """将 Markdown 表格行转为 Rich Table"""
    headers = [c.strip() for c in lines[0].strip().strip("|").split("|")]
    sep_cells = [c.strip() for c in lines[1].strip().strip("|").split("|")]

    table = Table(show_header=True, header_style="bold")
    for header, sep in zip(headers, sep_cells):
        if sep.startswith(":") and sep.endswith(":"):
            justify = "center"
        elif sep.endswith(":"):
            justify = "right"
        else:
            justify = "left"
        table.add_column(header, justify=justify)

    for line in lines[2:]:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        table.add_row(*[c if c else "" for c in cells])

    return table


def _archive_value(value: Any) -> Any:
    """复制 JSON 事实，清除临时重试标识及非有限数值。"""
    if isinstance(value, dict):
        return {str(key): _archive_value(item) for key, item in value.items()
                if key not in {"commentary_retry_id", "report_token"}}
    if isinstance(value, (list, tuple)):
        return [_archive_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def validate_stock_payload(payload: dict[str, Any], symbol: str) -> dict[str, Any]:
    """标的和渲染所需容器必须真实匹配，不能拼接其他股票的存档。"""
    payload = _archive_value(payload)
    if "objective_report" in payload:
        from stock_robot.report.content import validate_content
        if not isinstance(payload["objective_report"], dict):
            raise ValueError("客观报告快照结构无效")
        validate_content(payload["objective_report"])
    actual = payload.get("symbol") or payload.get("code")
    if actual != symbol:
        raise ValueError("快照标的与报告不匹配")
    if any(payload.get(key) not in (None, symbol) for key in ("symbol", "code")):
        raise ValueError("快照标的字段冲突")
    for key in ("overview", "score", "dimensions"):
        if not isinstance(payload.get(key), dict):
            raise TypeError(f"快照 {key} 结构无效")
    for key in ("base", "final", "risk_deduction"):
        value = payload["score"].get(key)
        if value is not None and type(value) not in (int, float):
            raise TypeError("快照评分结构无效")
    for value in payload["dimensions"].values():
        if not isinstance(value, dict) or not isinstance(value.get("metrics", {}), dict):
            raise TypeError("快照维度结构无效")
    for key in ("name", "commentary", "commentary_status", "generated_at"):
        if key in payload and not isinstance(payload[key], str):
            raise TypeError(f"快照 {key} 结构无效")
    for key in ("score_rows", "pending_verifications", "comments"):
        if key in payload and not isinstance(payload[key], list):
            raise TypeError(f"快照 {key} 结构无效")
    quality = payload.get("data_quality")
    if quality is not None:
        if not isinstance(quality, dict) or not isinstance(quality.get("dimensions", []), list):
            raise TypeError("快照数据覆盖结构无效")
        for dimension in quality.get("dimensions", []):
            if not isinstance(dimension, dict) or not isinstance(dimension.get("fields", []), list):
                raise TypeError("快照数据依据结构无效")
            if any(not isinstance(item, dict) for item in dimension.get("fields", [])):
                raise TypeError("快照数据依据字段无效")
    if payload.get("signal") is not None and not isinstance(payload["signal"], dict):
        raise TypeError("快照信号结构无效")
    return _archive_value(payload)


def _atomic_write(path: Path, content: bytes) -> None:
    """同目录临时文件替换；两种产物通过摘要验证批次而非混合读取。"""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError as exc:
                logger.debug("快照临时文件未清理：%s（%s）", temporary.name, exc)


def update_stock_snapshot(markdown: str, path: Path, payload: dict[str, Any]) -> None:
    """更新原报告及配套事实，不允许越过个股报告目录。"""
    path = Path(path)
    if (path.suffix.lower() != ".md" or len(path.parents) < 4
            or path.parents[2].name != "stock"
            or not re.fullmatch(_STOCK_SYMBOL_PATTERN, path.parent.parent.name)):
        raise ValueError("个股报告路径无效")
    root = path.parents[3].resolve()
    if not path.resolve().is_relative_to(root):
        raise ValueError("个股报告路径超出报告目录")
    symbol = path.parent.parent.name
    data = validate_stock_payload(payload, symbol)
    content = markdown.encode("utf-8")
    wrapper = {"schema_version": 1, "markdown_sha256": hashlib.sha256(content).hexdigest(),
               "payload": data}
    snapshot = json.dumps(wrapper, ensure_ascii=False, allow_nan=False, default=str).encode("utf-8")
    _atomic_write(path, content)
    snapshot_path = path.with_suffix(".report.json")
    try:
        _atomic_write(snapshot_path, snapshot)
    except OSError as exc:
        # 原文更新成功后不回滚；快照只是只读展示的可选增强。
        logger.warning("原文已更新，报告快照保存失败：%s（%s）", path.name, exc)
        try:
            snapshot_path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.warning("旧报告快照未清理：%s（%s）", snapshot_path.name, cleanup_error)


class ReportFormatter:
    @staticmethod
    def save(report: str, symbol: str, output_dir: Path | None = None,
             category: Literal["stock", "index", "gold"] = "stock",
             stock_payload: dict[str, Any] | None = None) -> Path:
        # 按报告类型、标的和生成时间确定归档位置，配套结构化快照与正文绑定保存，供报告库校验。
        from stock_robot.report.content import ReportText

        if stock_payload is not None and isinstance(report, ReportText):
            stock_payload["objective_report"] = report.document
        if output_dir is None:
            output_dir = Path.cwd() / "reports"
        output_dir = Path(output_dir)
        if (category not in ("stock", "index", "gold")
                or not re.fullmatch(
                    _STOCK_SYMBOL_PATTERN if category == "stock"
                    else r"GOLD" if category == "gold"
                    else r"[A-Za-z0-9][A-Za-z0-9._-]*", symbol)):
            raise ValueError("报告分类或标的无效")
        generated_at = datetime.now().astimezone()
        report_dir = output_dir / category / symbol / generated_at.strftime("%Y-%m")
        if not report_dir.resolve().is_relative_to(output_dir.resolve()):
            raise ValueError("报告路径超出保存目录")
        report_dir.mkdir(parents=True, exist_ok=True)
        suffix = f"_{uuid.uuid4().hex}" if category == "gold" or hasattr(report, "document") else ""
        filename = f"{symbol}_{generated_at.strftime('%Y%m%d_%H%M%S')}{suffix}.md"
        filepath = report_dir / filename
        if category == "stock" and stock_payload is not None:
            try:
                update_stock_snapshot(report, filepath, stock_payload)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("报告快照保存失败，保留 Markdown：%s", exc)
                _atomic_write(filepath, report.encode("utf-8"))
                snapshot_path = filepath.with_suffix(".report.json")
                if snapshot_path.exists():
                    snapshot_path.unlink()
        else:
            _atomic_write(filepath, report.encode("utf-8"))
            if category == "stock":
                snapshot_path = filepath.with_suffix(".report.json")
                if snapshot_path.exists():
                    snapshot_path.unlink()
        return filepath

    update_stock_snapshot = staticmethod(update_stock_snapshot)

    @staticmethod
    def to_rich_markdown(report: str) -> Markdown | Group:
        """将报告转为 Rich 可渲染对象，表格块用 Table 渲染"""
        lines = report.split("\n")
        renderables = []
        buf: list[str] = []
        i = 0

        while i < len(lines):
            line = lines[i]
            # 检测表格：当前行以 | 开头且下一行是分隔行
            stripped = line.strip()
            if (stripped.startswith("|") and stripped.endswith("|")
                    and i + 1 < len(lines)
                    and _is_separator(lines[i + 1])):
                if buf:
                    renderables.append(Markdown("\n".join(buf)))
                    buf = []

                # 收集表格行
                tbl_lines = []
                while i < len(lines) and lines[i].strip().startswith("|"):
                    tbl_lines.append(lines[i])
                    i += 1

                try:
                    renderables.append(_parse_table(tbl_lines))
                except Exception:  # noqa: BLE001 — 表格解析失败回退原始 Markdown
                    renderables.append(Markdown("\n".join(tbl_lines)))
            else:
                buf.append(line)
                i += 1

        if buf:
            renderables.append(Markdown("\n".join(buf)))

        if not renderables:
            return Markdown("")
        if len(renderables) == 1:
            return renderables[0]
        return Group(*renderables)
