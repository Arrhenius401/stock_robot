"""黄金客观报告，仅包含观测值、指标及数据口径。"""
from typing import Any

from stock_robot.domains.gold.report import (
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
from stock_robot.report.content import ReportContent
from stock_robot.report.market_profile import build_disclaimer, profile_for
from stock_robot.report.table_notes import number_table_notes


def gold_content(payload: dict[str, Any]) -> ReportContent:
    # 把黄金分析结果组织为客观报告，保留两地行情的各自日期和收盘时点说明。
    content = ReportContent("黄金市场客观数据报告")
    content.text("生成时间：" + _generated_at(payload.get("generated_at")))
    markets = payload.get("markets") or {}
    pairs = [("国内 Au99.99", markets.get("domestic") or {}), ("国际 XAU（CFD）", markets.get("international") or {})]
    rules = payload.get("rules_snapshot") or {}
    fast, slow = rules.get("ma_fast", 20), rules.get("ma_slow", 60)
    slope_window = rules.get("ma_slope_window", 20)
    content.section("行情")
    timing = any(
        source.get("key") == "international" and any("未核验" in str(note) for note in source.get("notes") or [])
        for source in _records(payload.get("sources")))
    international_marker = "³" if timing else "²"
    content.table(["市场", "收盘价", "当日涨跌¹", "行情日期" + ("²" if timing else ""), "状态"], [
        [label + (international_marker if index == 1 else ""), f"{_number(market.get('latest_close'))} {market.get('unit') or '单位未提供'}",
         _pct(market.get("daily_change_pct")), market.get("as_of"),
         _coverage_status(market.get("status"), market.get("result_state"))] for index, (label, market) in enumerate(pairs)])
    content.text("¹ 按所列行情日收盘价，相对上一观察日计算涨跌幅。")
    if timing:
        content.text("² 国际日线结束时点未核验，已排除纽约当日及前一日。")
    content.text(f"{international_marker} XAU为CFD参考行情，非官方基准；两地收盘时点不同，非同步成交报价。")
    content.section("区间表现与技术指标")
    content.table(["市场¹", "近5日", "近20日", "近60日"], [
        [label, *[_pct(_market_return(market, window)) for window in ("5", "20", "60")]] for label, market in pairs])
    content.text("¹ 区间涨跌幅按各市场自己的观察日计算。")
    content.table(["市场", f"{fast}日均线", f"{slow}日均线", f"{slow}日均线近{slope_window}日变化", f"收盘减{fast}日均线", "单位"], [
        [label, _number(_mapping(market.get("indicators")).get("ma20")),
         _number(_mapping(market.get("indicators")).get("ma60")),
         _pct(_mapping(market.get("indicators")).get("slope_pct")),
         _number(_average_gap(market, "ma20")), market.get("unit")] for label, market in pairs])
    content.section("宏观与需求")
    observations = _records(payload.get("observations"))
    columns, rows, groups = macro_table(observations)
    values = dict.fromkeys([*columns, *(row[0] for row in rows)])
    annotated = number_table_notes(values, groups)
    labels = dict(zip(values, annotated["metrics"], strict=True))
    content.table([labels[column] for column in columns], [[labels[row[0]], *row[1:]] for row in rows])
    for note in annotated["notes"] if rows else []:
        content.text(note)
    content.section("数据覆盖与口径")
    sources = _records(payload.get("sources"))
    fx_note = any(source.get("key") == "fx" and source.get("status") == "ok" for source in sources)
    content.table(["数据", "来源", "最近观察日期", "状态"], [
        [str(source.get("name") or source.get("key")) + ("¹" if fx_note and source.get("key") == "fx" else ""), source.get("source"), source.get("as_of"),
         _coverage_status(source.get("status"), _mapping(source.get("collection_record")).get("result_state"))] for source in sources])
    if fx_note:
        content.text("¹ H.10为纽约中午参考汇率，按周发布，与黄金收盘时点不同。")
    limitations = []
    for source in sources:
        key, name = source.get("key"), source.get("name") or source.get("key")
        status = source.get("status")
        if key == "global_reserves" and status != "ok":
            note = "暂无可用的IMF全球持有数量序列。"
        elif status == "stale":
            note = f"本次刷新失败，保留 {source.get('as_of') or '原观察日期'} 的历史参考值。"
        elif status == "unavailable":
            note = "本次未取得可用数据。"
        elif _mapping(source.get("collection_record")).get("result_state") == "partial":
            note = "本次仅取得部分数据。"
        else:
            continue
        limitations.append({"dimension": str(name), "label": "数据限制", "value": note})
    for note in payload.get("notes") or []:
        if not str(note).startswith("部分来源缺失、数据不完整或更新失败"):
            limitations.append({"dimension": "整体", "label": "说明", "value": str(note)})
    content.quality_note(limitations)
    content.section("免责声明")
    for paragraph in build_disclaimer(profile_for("a-shares")):
        content.text(paragraph.replace("数据覆盖与时效", "数据覆盖与口径"))
    return content
