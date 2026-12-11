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
    content.table(["市场", "收盘价", "当日涨跌", "行情日期¹", "状态"], [
        [label, f"{_number(market.get('latest_close'))} {market.get('unit') or '单位未提供'}",
         _pct(market.get("daily_change_pct")), market.get("as_of"),
         _coverage_status(market.get("status"), market.get("result_state"))] for label, market in pairs])
    timing = ("日线结束时点尚未核验，按现有规则保守排除纽约当前日和前一日。" if any(
        source.get("key") == "international" and any("未核验" in str(note) for note in source.get("notes") or [])
        for source in _records(payload.get("sources"))) else "")
    content.text("¹ 当日涨跌按各市场对应行情日期的收盘价相对上一观察日计算。两地收盘时点不同；国际XAU为CFD参考行情，不是官方基准或同步可成交报价。" + timing)
    content.section("区间表现与技术指标")
    content.table(["市场", "近5日", "近20日", "近60日¹"], [
        [label, *[_pct(_market_return(market, window)) for window in ("5", "20", "60")]] for label, market in pairs])
    content.text("¹ 区间涨跌幅按各市场自己的观察日计算。")
    content.table(["市场", f"{fast}日均线", f"{slow}日均线", f"{slow}日均线近{slope_window}日变化", f"收盘减{fast}日均线", "单位"], [
        [label, _number(_mapping(market.get("indicators")).get("ma20")),
         _number(_mapping(market.get("indicators")).get("ma60")),
         _pct(_mapping(market.get("indicators")).get("slope_pct")),
         _number(_average_gap(market, "ma20")), market.get("unit")] for label, market in pairs])
    content.section("宏观与需求")
    observations = _records(payload.get("observations"))
    columns, rows, _groups = macro_table(observations)
    columns[0] += "¹"
    content.table(columns, rows)
    content.text("¹ 表中的「日」指各指标自己的观察日。储备为中国官方月度数量，SPDR为单只黄金ETF持仓样本。")
    content.section("数据覆盖与口径")
    sources = _records(payload.get("sources"))
    content.table(["数据", "来源", "最近观察日期", "状态"], [
        [source.get("name") or source.get("key"), source.get("source"), source.get("as_of"),
         _coverage_status(source.get("status"), _mapping(source.get("collection_record")).get("result_state"))] for source in sources])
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
        elif key == "fx":
            note = "H.10记录纽约中午参考汇率，按周发布，与黄金收盘时点不同。"
        elif key == "holdings":
            note = "仅反映该基金持仓变化，不能代表全球资金总体或持有人所在地。"
        elif _mapping(source.get("collection_record")).get("result_state") == "partial":
            note = "本次仅取得部分数据。"
        else:
            continue
        limitations.append({"dimension": str(name), "label": "数据限制", "value": note})
    for note in payload.get("notes") or []:
        if not str(note).startswith("部分来源缺失、数据不完整或更新失败"):
            limitations.append({"dimension": "整体", "label": "说明", "value": str(note)})
    content.quality_note(limitations)
    content.text("技术指标用于描述历史价格与波动，择时效果尚未验证。")
    content.text(f"计算口径版本：{payload.get('rules_version') or '未提供'}")
    return content
