"""将黄金确定性事实渲染为可独立归档的中文 Markdown。"""

from __future__ import annotations

import html
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

_STATUS = {"ok": "正常", "stale": "旧缓存/过期", "unavailable": "不可用"}
_STATE_LABELS = {"ok": "有效", "stale": "旧缓存/过期", "unavailable": "不可用", "partial": "部分可用"}
_RISK_LABELS = {
    "oversold": "RSI 进入超卖区间",
    "historical_high": "价格处于历史样本较高位置",
    "risk_data_missing": "部分风险观察数据不足",
}
_MISSING = "数据缺失"


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [dict(_mapping(item), key=key) for key, item in value.items()]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, dict)]
    return []


def _finite(value: Any) -> int | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _cell(value: Any, missing: str = _MISSING) -> str:
    """上游文本只作为单行文本展示，不透传 HTML 或 Markdown 结构。"""
    plain = missing if value is None else str(value)
    if isinstance(value, float) and not math.isfinite(value):
        plain = missing
    single_line = re.sub(r"[\s\x00-\x1f\x7f]+", " ", plain).strip() or missing
    text = html.escape(single_line, quote=True)
    text = re.sub(r"([\\`*_\[\](){}#!|~])", lambda match: f"&#{ord(match[0])};", text)
    return re.sub(
        r"^(?:[-+](?=\s)|-{3,}$|\d+\.(?=\s))",
        lambda match: "".join(f"&#{ord(char)};" if char in "-+." else char for char in match[0]),
        text,
    )


def _number(value: Any, *, decimals: int = 2) -> str:
    number = _finite(value)
    return f"{number:,.{decimals}f}" if number is not None else _MISSING


def _pct(value: Any) -> str:
    number = _finite(value)
    return f"{number:+.2f}%" if number is not None else _MISSING


def _generated_at(value: Any) -> str:
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            return _cell(value)
        if timestamp.tzinfo is not None:
            return timestamp.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M（北京时间）")
    return _cell(value, "未提供")


def _coverage_status(value: Any, result_state: Any) -> str:
    status = _STATUS.get(str(value), "状态未提供")
    return status + "（部分数据）" if value == "ok" and result_state == "partial" else status


def _market_return(market: dict[str, Any], window: str) -> int | float | None:
    return _finite(_mapping(_mapping(market.get("performance")).get(window)).get("return_pct"))


def _average_gap(market: dict[str, Any], field: str) -> int | float | None:
    close = _finite(market.get("latest_close"))
    average = _finite(_mapping(market.get("indicators")).get(field))
    if market.get("status") != "ok" or close is None or average is None:
        return None
    return close - average


def _relation(delta: float) -> str:
    return "高于" if delta > 0 else "低于" if delta < 0 else "等于"


def _market_summary(pairs: list[tuple[str, dict[str, Any]]], fast: str) -> str:
    changes = [_market_return(market, "5") if market.get("status") == "ok" else None for _, market in pairs]
    headline = "**本期行情。**"
    domestic, international = changes
    if domestic is not None and international is not None and domestic * international < 0:
        headline = "**国内与国际金价近 5 日走势分化。**"
    details = []
    for (label, market), change in zip(pairs, changes, strict=True):
        gap = _average_gap(market, "ma20")
        parts = []
        if change is not None:
            parts.append(f"近 5 个观察日 **{_pct(change)}**")
        if gap is not None:
            parts.append(f"收盘{_relation(gap)} {fast} 日均线")
        if parts:
            details.append(f"{label} " + "，".join(parts) + "。")
    if all(
        market.get("status") == "ok" and all(
            (change := _market_return(market, window)) is not None and change < 0
            for window in ("20", "60")
        )
        for _, market in pairs
    ):
        details.append("拉长到近 20 和 60 个观察日，两地金价都在下跌。")
    return " ".join([headline, *details]) if details else "行情过期或样本不足，暂无法判断当前走势。"


def _technical_lines(
    pairs: list[tuple[str, dict[str, Any]]], fast: str, slow: str, slope_window: str
) -> list[str]:
    lines = []
    high_volatility = []
    for label, market in pairs:
        if market.get("status") != "ok":
            lines.append(f"- **{label}**的行情过期或不可用，无法判断当前技术状态和风险。")
            continue
        indicators = _mapping(market.get("indicators"))
        unit = _cell(market.get("unit"), "")
        relations = []
        for field, days in (("ma20", fast), ("ma60", slow)):
            gap = _average_gap(market, field)
            if gap is not None:
                value = f"{_number(indicators[field])} {unit}".rstrip()
                relations.append(f"{_relation(gap)} {days} 日均线（{value}）")
        detail = "收盘" + "，".join(relations) if relations else "均线数据不足，无法判断收盘位置"
        slope = _finite(indicators.get("slope_pct"))
        if slope is not None:
            trend = "上涨" if slope > 0 else "下降" if slope < 0 else "持平"
            detail += f"，{slow} 日均线近 {slope_window} 个观察日{trend} {abs(slope):.2f}%"
        lines.append(f"- **{label}**{detail}。")
        risks = [risk.get("key") for risk in _records(market.get("risks")) if risk.get("active") is True]
        if "high_volatility" in risks:
            high_volatility.append(label)
        captions = [_RISK_LABELS[key] for key in risks if isinstance(key, str) and key in _RISK_LABELS]
        if captions:
            lines.append(f"- **{label}**" + "、".join(captions) + "。")
    if high_volatility:
        label = "两地" if len(high_volatility) == len(pairs) else high_volatility[0]
        lines.append(f"- **波动风险**方面，{label}近期波动率处于各自历史样本的较高位置。")
    return [*lines, ""]


def _observation_status(obs: dict[str, Any]) -> str:
    state = str(obs.get("state") or "状态未提供")
    status = _STATE_LABELS.get(state, state)
    if obs.get("source_status") == "stale":
        return "旧缓存/过期"
    return status + "（部分数据）" if obs.get("result_state") == "partial" else status


def _window_value(record: dict[str, Any], monthly: bool) -> str:
    window = _finite(record.get("window"))
    change = _finite(record.get("change"))
    if change is None or window is None:
        return _MISSING
    unit = record.get("unit")
    span = f"近 {window:g} {'个月' if monthly else '日'}"
    if unit == "%":
        return f"{span} {_pct(change)}"
    suffix = "基点" if unit == "bp" else str(unit or "")
    amount = f"{change:+,.2f}".rstrip("0").rstrip(".")
    return f"{span} {amount} {suffix}".rstrip()


def _current_change(obs: dict[str, Any], window: str) -> int | float | None:
    if obs.get("source_status") in ("stale", "unavailable") or obs.get("state") not in ("有效", "ok", "数据不足"):
        return None
    return _finite(_mapping(obs.get(window)).get("change"))


def _macro_summary(by_key: dict[str, dict[str, Any]]) -> str:
    overview = []
    macro_changes = [
        _current_change(by_key.get(key, {}), window)
        for key in ("real_yield", "dollar") for window in ("main", "marginal")
    ]
    if all(change is not None and change > 0 for change in macro_changes):
        overview.append("**实际利率和美元在两个观察窗口都走高。**")
    elif all(change is not None and change < 0 for change in macro_changes):
        overview.append("**实际利率和美元在两个观察窗口都回落。**")
    holdings = by_key.get("holdings", {})
    longer, shorter = (_current_change(holdings, window) for window in ("main", "marginal"))
    if longer is not None and shorter is not None and longer * shorter < 0:
        long_label, short_label = ("增加", "减少") if longer > 0 else ("减少", "增加")
        overview.append(f"SPDR 黄金 ETF 持仓在较长窗口{long_label}、较短窗口{short_label}。")
    reserves = by_key.get("china_reserves", {})
    if all((change := _current_change(reserves, window)) is not None and change > 0 for window in ("main", "marginal")):
        overview.append("中国官方黄金储备在两个窗口均增加。")

    return " ".join(overview)


def macro_table(observations: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]], dict]:
    """黄金两种交付共用的宏观事实表，过期值与当前变化遵循同一口径。"""
    rows = []
    groups: dict[tuple[str, ...], list[str]] = {
        ("较长窗口变化", "较短窗口变化"): ["表中的「日」指各指标自己的观察日。"]
    }
    sample_notes = {
        "china_reserves": "中国官方黄金储备是单一国家的月度数据。",
        "holdings": "SPDR 是单只黄金 ETF 的持仓样本。",
    }
    for obs in observations:
        key = obs.get("key")
        latest = _finite(obs.get("latest_value"))
        if key == "global_reserves" and latest is None:
            continue
        name = str(obs.get("name") or key or "指标未命名")
        monthly = key in ("china_reserves", "global_reserves")
        value = _MISSING
        if latest is not None:
            unit = str(obs.get("unit") or "")
            formatted = _number(latest, decimals=0 if monthly and latest == int(latest) else 2)
            value = formatted + ("%" if unit == "%" else f" {unit}".rstrip())
            if obs.get("source_status") not in ("ok", None) or obs.get("state") == "数据缺失":
                value = f"历史参考值 {value}"
                if obs.get("as_of"):
                    value += f"，观察日期 {obs['as_of']}"
        status = _observation_status(obs)
        if status != "有效":
            value += f"（{status}）"
        changes = [
            _window_value(_mapping(obs.get(window)), monthly)
            if _current_change(obs, window) is not None else _MISSING
            for window in ("main", "marginal")
        ]
        rows.append([name, value, *changes, obs.get("as_of") or "未记录"])
        if isinstance(key, str) and key in sample_notes:
            groups[(name,)] = [sample_notes[key]]
    return ["指标", "最新值", "较长窗口变化", "较短窗口变化", "观察日期"], rows, groups


def _next_lines(domestic: dict[str, Any], international: dict[str, Any], holdings: dict[str, Any], fast: str) -> list[str]:
    lines = []
    international_gap = _average_gap(international, "ma20")
    if international_gap is not None:
        question = "能否维持在" if international_gap > 0 else "能否回到"
        lines.append(f"- **国际金价{question} {fast} 日均线上方？** 对照下期收盘价与当期均线。")
    domestic_gap = _average_gap(domestic, "ma20")
    if domestic_gap is not None:
        unit = _cell(domestic.get("unit"), "")
        position = f"{_relation(domestic_gap)}均线 **{_number(abs(domestic_gap))} {unit}**"
        if domestic_gap == 0:
            position = "与均线持平"
        lines.append(f"- **国内金价与 {fast} 日均线的距离如何变化？** 本期收盘{position}。")
    holdings_change = _current_change(holdings, "marginal")
    window = _finite(_mapping(holdings.get("marginal")).get("window"))
    if holdings_change is not None and window is not None:
        change = "降幅是否收窄" if holdings_change < 0 else "增幅是否延续" if holdings_change > 0 else "变化如何"
        lines.append(f"- **SPDR 持仓近 {window:g} 个观察日{change}？** 同时关注实际利率和美元的最新读数。")
    return [*(lines or ["等待新行情和宏观数据更新，再比较各指标的变化。"]), ""]


def render_gold_markdown(payload: dict[str, Any]) -> str:
    """共用客观内容；黄金简报另外保留既有规则摘要与后续观察。"""
    from gold.objective import gold_content

    def rule_text(value: str) -> str:
        # 旧摘要函数含展示转义；内容模型保存原文，统一出口负责转义。
        return html.unescape(value).replace("**", "")

    content = gold_content(payload)
    content.document["title"] = "黄金市场观察简报"
    sections = content.document["sections"]
    markets = _mapping(payload.get("markets"))
    domestic, international = _mapping(markets.get("domestic")), _mapping(markets.get("international"))
    pairs = [("国内 Au99.99", domestic), ("国际 XAU（CFD）", international)]
    rules = _mapping(payload.get("rules_snapshot"))
    fast, slow, slope = (str(rules.get(key, default)) for key, default in (("ma_fast", 20), ("ma_slow", 60), ("ma_slope_window", 20)))
    sections[1]["title"] = "一、行情与本期摘要"
    sections[1]["blocks"].append({"type": "text", "text": rule_text(_market_summary(pairs, fast))})
    sections[2]["title"] = "二、区间表现与技术依据"
    sections[2]["blocks"].append({"type": "text", "text": rule_text("\n".join(_technical_lines(pairs, fast, slow, slope)))})
    sections[3]["title"] = "三、宏观与需求"
    observations = _records(payload.get("observations"))
    by_key = {str(obs.get("key")): obs for obs in observations}
    # 宏观摘要来自原规则，事实表只由 macro_table 组装一次。
    macro = _macro_summary(by_key)
    if macro:
        sections[3]["blocks"].insert(0, {"type": "text", "text": rule_text(macro)})
    sections[4]["title"] = "五、数据覆盖与口径"
    sections.insert(4, {"level": 2, "title": "四、下一期看什么", "blocks": [
        {"type": "text", "text": rule_text("\n".join(_next_lines(domestic, international, by_key.get("holdings", {}), fast)))}]})
    return content.markdown()
