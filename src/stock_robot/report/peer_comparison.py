"""个股同行表共用原始比较数据，展示行数与统计样本独立。"""
import html
import re
from datetime import date, datetime
from typing import Any

from stock_robot.core.numbers import is_finite_number, is_positive_finite
from stock_robot.report.content import ReportContent, render_content
from stock_robot.report.table_notes import NOTE_SEPARATOR, readable_note

_NOTE_DIGITS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_METRIC_COLUMNS = ["指标", "目标公司", "同行中位数", "数值分位", "有效同行"]


def _text(value: Any, fallback: str = "未记录") -> str:
    if value is None or value == "":
        return fallback
    return html.escape(str(value), quote=False).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(_text(cell, "") for cell in row) + " |" for row in rows),
    ])


def comparison_value(value: Any, unit: str = "") -> str:
    """同行比较的百分数已乘以 100。"""
    if not is_finite_number(value):
        return "暂无数据" if value is None else "数据异常"
    return f"{value:.2f}" + ("%" if unit == "percent" else "")


def _footnote(notes: list[str], text: str) -> str:
    text = readable_note(text).strip(" 。")
    if not text:
        return ""
    if text not in notes:
        notes.append(text)
    return str(notes.index(text) + 1).translate(_NOTE_DIGITS)


def _metric_rows(block: dict[str, Any], notes: list[str]) -> list[list[str]]:
    rows = []
    for metric in block.get("metrics") or []:
        count = metric.get("sample_count") or 0
        enough = is_finite_number(count) and count >= 5
        label = metric.get("label") or metric.get("key") or "指标"
        unit = metric.get("unit", "")
        rows.append([
            label + _footnote(notes, metric.get("reason") or ""),
            comparison_value(metric.get("target"), unit),
            comparison_value(metric.get("median"), unit) if enough else "样本不足",
            comparison_value(metric.get("percentile"), "percent") if enough else "—",
            f"{count} 家",
        ])
    return rows


def _peer_number(value: Any) -> str:
    return f"{value:,.2f}" if is_finite_number(value) else "—"


def _company_name(symbol: str, *names: str | None) -> str:
    code = symbol.upper()
    for name in names:
        label = (name or "").strip()
        if label and label.upper() not in {code, code.removesuffix(".HK")}:
            return label
    return "名称暂缺"


def _company_row(row: dict[str, Any], label: str, fallback_price: Any = None) -> list[str]:
    cap = row.get("market_cap")
    price = row.get("price")
    return [label,
            _peer_number(cap / 1e8 if cap is not None and is_positive_finite(cap) else None),
            _peer_number(price if is_positive_finite(price) else fallback_price),
            _peer_number(row.get("pe_ttm", row.get("pe"))),
            _peer_number(row.get("pb"))]


def _company_table(content: ReportContent, valuation: dict[str, Any], *,
                   symbol: str, name: str, current_price: dict[str, Any]) -> bool:
    # 根据估值和同行列表组织公司表，保留目标公司与同行的不同角色。
    target = valuation.get("target") or {}
    symbol = symbol or target.get("symbol") or ""
    peers = {row["symbol"]: row for row in valuation.get("peers") or []
             if row.get("symbol") and row["symbol"] != symbol and is_positive_finite(row.get("market_cap"))}
    selected = sorted(peers.values(), key=lambda row: (-row["market_cap"], row["symbol"]))[:5]
    if not selected and not target and not symbol:
        return False
    content.section("(1) 主要同行", level=4)
    matched_target = target if target.get("symbol") == symbol else {}
    notes = []
    marker = _footnote(notes, "按已取得市值的可比公司降序展示，最多 5 家。本公司单列。")
    price_marker = ""
    if current_price.get("value") is not None and not is_positive_finite(matched_target.get("price")):
        price_marker = _footnote(notes, "本公司股价采用标的概况所列价格。")
    rows = []
    if symbol:
        label = _company_name(symbol, name, matched_target.get("name")) + "（本公司）"
        rows.append(_company_row(matched_target, label, current_price.get("value")))
    rows.extend(_company_row(row, _company_name(row["symbol"], row.get("name"))) for row in selected)
    content.table(["公司" + marker, "市值（亿）", "股价" + price_marker, "PE(TTM)", "PB"], rows)
    for index, note in enumerate(notes, 1):
        content.text(f"{str(index).translate(_NOTE_DIGITS)} {note}。")
    return True


def _operating_period_label(block: dict[str, Any], default: str) -> str:
    """用已知的财报类型和日期命名，避免将跨自然年的财期猜成某一财年。"""
    label = str(block.get("label") or "")
    label = re.sub(r"[（(]\d{4}-\d{2}-\d{2}[^）)]*[）)]", "", label)
    label = label.removeprefix("最新一期·").removeprefix("旧期参考·").removesuffix("（参考）")
    start, end = str(block.get("start") or ""), str(block.get("end") or "")
    year = end[:4]
    calendar_period = bool(year.isdigit() and start == f"{year}-01-01")
    basis = str(block.get("basis") or "")
    if basis == "TTM":
        return f"近 12 个月（截至 {end}）" if end else "近 12 个月"
    fiscal_year = re.fullmatch(r"(\d{4})\s*财年", label)
    if fiscal_year:
        return f"{fiscal_year[1]} 财年"
    if basis == "FY" or default == "完整年度" or label.endswith("年报"):
        if calendar_period and end == f"{year}-12-31":
            return f"{year} 财年"
        return "完整财年" if end else "期间未取得"
    if "单季" in basis and re.fullmatch(r"\d{4}-(?:03-31|06-30|09-30|12-31)", end):
        quarter = {"03": "一", "06": "二", "09": "三", "12": "四"}[end[5:7]]
        return f"{year} 年第{quarter}季度（单季）"
    if calendar_period:
        for month_day, period in (("03-31", "第一季度"), ("06-30", "上半年"), ("09-30", "前三季度")):
            if end == f"{year}-{month_day}":
                return f"{year} 年{period}（累计）"
    if end and label in {"一季报", "中报", "前三季度累计"}:
        period = {"一季报": "第一季度", "中报": "上半年", "前三季度累计": "前三季度"}[label]
        return f"财年{period}（累计）"
    if label and label not in {"最新一期", "旧期参考"}:
        return label
    return f"截至 {end}" if end else "期间未取得"


def _comparison_table(content: ReportContent, title: str, blocks: list[tuple[str, dict[str, Any]]], *,
                      operating: bool = False, remarks: tuple[str, ...] = ()) -> None:
    # 将各报告期的同行指标汇成同一张表，并用脚注保留分组与口径差异。
    content.section(title, level=4)
    notes: list[str] = []
    period_rows = []
    block_note = ""
    for label, block in blocks:
        summary: list[Any]
        if operating:
            start, end = block.get("start"), block.get("end")
            date_text = f"{start} 至 {end}" if start and end else f"截至 {end}" if end else ""
            summary = [date_text, block.get("basis") if block.get("basis") not in {"FY", "TTM"} else ""]
            prefix = [_operating_period_label(block, label)]
        else:
            summary = [f"估值数据日期 {str(block['as_of'])[:10]}" if block.get("as_of") else ""]
            prefix = []
        if block.get("source"):
            source = str(block["source"]).replace("（逐行标注）", "")
            summary.append(f"来源为{source}")
        if block.get("reference_only") or str(block.get("label") or "").startswith("旧期参考"):
            summary.append("仅供参考")
        summary.extend([block.get("reason"), *(block.get("errors") or [])])
        block_note = _footnote(notes, "。".join(dict.fromkeys(str(item).strip("。") for item in summary if item)))
        if operating:
            prefix[0] += block_note
        rows = _metric_rows(block, notes)
        if not rows:
            rows = [["暂无可比较指标", "—", "—", "—", "—"]]
        period_rows.extend([*prefix, *row] for row in rows)
    markers = [_footnote(notes, text) for text in remarks if text]
    if not operating and block_note:
        markers.insert(0, block_note)
    table_note = NOTE_SEPARATOR.join(dict.fromkeys(markers))
    columns = [*_METRIC_COLUMNS]
    if table_note:
        columns[0] += table_note
    if operating:
        columns.insert(0, "统计期间")
    content.table(columns, period_rows)
    for index, note in enumerate(notes, 1):
        content.text(f"{str(index).translate(_NOTE_DIGITS)} {note}。")


def peer_content(content: ReportContent, comparison: dict[str, Any], *, symbol: str = "", name: str = "",
                 current_price: dict[str, Any] | None = None, stock_pb: float | None = None) -> None:
    """生成三市场共用的同行表和角标，保留报告期及缺失原因。"""
    valuation = comparison.get("valuation") or {}
    show_companies = _company_table(content, valuation, symbol=symbol, name=name, current_price=current_price or {})
    first = 2 if show_companies else 1
    classification = str(comparison.get("classification_as_of") or "")[:10]
    stale = ""
    if classification:
        try:
            if (datetime.now().astimezone().date() - date.fromisoformat(classification)).days > 30:
                stale = f"行业名单截至 {classification}，成员可能已变化"
        except ValueError:
            stale = "行业名单日期未核实"
    pb = next((metric.get("target") for metric in (valuation.get("metrics") or [])
               if metric.get("key") == "pb"), None)
    basis_note = ("同行表和估值章节按各自数据源及日期列值"
                  if stock_pb is not None and pb is not None and is_finite_number(stock_pb)
                  and is_finite_number(pb) and abs(stock_pb - pb) >= 0.005 else "")
    _comparison_table(content, f"({first}) 估值对比", [("", valuation)],
                      remarks=("中位数和分位按每项指标的全部有效同行计算", stale, basis_note))
    periods = comparison.get("periods") or {}
    blocks = [(label, periods[key]) for key, label in (("annual", "完整年度"), ("latest", "最新一期")) if periods.get(key)]
    issues = tuple(dict.fromkeys(str(error) for error in comparison.get("errors") or []
                                 if error and not any(error == block.get("reason") for _, block in blocks)))
    _comparison_table(content, f"({first + 1}) 经营表现", blocks or [("最新一期", {})], operating=True, remarks=issues)
    special = comparison.get("financial_special") or {}
    if special.get("metrics"):
        _comparison_table(content, f"({first + 2}) 银行专项指标", [("报告期", special)], operating=True)


def format_peer_comparison_markdown(comparison: dict[str, Any], *, symbol: str = "", name: str = "",
                                    current_price: dict[str, Any] | None = None, stock_pb: float | None = None) -> str:
    content = ReportContent("")
    peer_content(content, comparison, symbol=symbol, name=name, current_price=current_price, stock_pb=stock_pb)
    return render_content(content.document, include_title=False).rstrip()
