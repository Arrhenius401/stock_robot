"""黄金客观报告，仅包含观测值、指标及数据口径。"""
from typing import Any

from gold.report import (
    _average_gap,
    _coverage_status,
    _generated_at,
    _mapping,
    _market_return,
    _number,
    _pct,
    _records,
    macro_table,
)
from report.content import ReportContent


def gold_content(payload: dict[str, Any]) -> ReportContent:
    content = ReportContent("黄金市场客观数据报告")
    content.text("生成时间：" + _generated_at(payload.get("generated_at")))
    markets = payload.get("markets") or {}
    pairs = [("国内 Au99.99", markets.get("domestic") or {}), ("国际 XAU（CFD）", markets.get("international") or {})]
    rules = payload.get("rules_snapshot") or {}
    fast, slow = rules.get("ma_fast", 20), rules.get("ma_slow", 60)
    slope_window = rules.get("ma_slope_window", 20)
    content.section("行情")
    content.table(["市场", "收盘价", "当日涨跌", "行情日期", "状态"], [
        [label, f"{_number(market.get('latest_close'))} {market.get('unit') or '单位未提供'}",
         _pct(market.get("daily_change_pct")), market.get("as_of"),
         _coverage_status(market.get("status"), market.get("result_state"))] for label, market in pairs])
    content.text("两地按各自收盘时点记录，即使行情日期相同，报价时点也可能不同。国际 XAU 为 CFD 参考行情，不是官方基准或同步可成交报价。")
    content.section("区间表现与技术指标")
    content.table(["市场", "近5日", "近20日", "近60日"], [
        [label, *[_pct(_market_return(market, window)) for window in ("5", "20", "60")]] for label, market in pairs])
    content.text("区间涨跌幅按各市场自己的观察日计算。")
    content.table(["市场", f"{fast}日均线", f"{slow}日均线", f"{slow}日均线近{slope_window}日变化", f"收盘减{fast}日均线", "单位"], [
        [label, _number(_mapping(market.get("indicators")).get("ma20")),
         _number(_mapping(market.get("indicators")).get("ma60")),
         _pct(_mapping(market.get("indicators")).get("slope_pct")),
         _number(_average_gap(market, "ma20")), market.get("unit")] for label, market in pairs])
    content.section("宏观与需求")
    observations = _records(payload.get("observations"))
    columns, rows, groups = macro_table(observations)
    content.table(columns, rows)
    for notes in groups.values():
        for note in notes:
            content.text(note)
    content.section("数据覆盖与口径")
    sources = _records(payload.get("sources"))
    content.table(["数据", "来源", "最近观察日期", "状态"], [
        [source.get("name") or source.get("key"), source.get("source"), source.get("as_of"),
         _coverage_status(source.get("status"), _mapping(source.get("collection_record")).get("result_state"))] for source in sources])
    for source in sources:
        notes = list(source.get("notes") or [])
        if source.get("error"):
            notes.append(source["error"])
        for note in notes:
            content.text(f"{source.get('name') or source.get('key')}：{note}")
    for note in payload.get("notes") or []:
        content.text(note)
    content.text("技术指标用于描述历史价格与波动，择时效果尚未验证。")
    content.text(f"计算口径版本：{payload.get('rules_version') or '未提供'}")
    return content
