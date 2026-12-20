"""普通个股报告实测估值的交易日证据和时效。"""
from datetime import date

from stock_robot.core.numbers import is_positive_finite
from stock_robot.data.freshness import price_issue
from stock_robot.data.schemas import AnalysisContext


def uses_measured_history(ctx: AnalysisContext) -> bool:
    """同一来源在充实、评分和展示时必须使用相同的历史口径。"""
    val = ctx.valuation_data
    return ctx.market in {"hk", "us"} or (
        val is not None and val.history_source.startswith(("百度", "东财", "BaoStock"))
    )


def traded_closes(ctx: AnalysisContext) -> dict[date, float]:
    """只认本标的有效日线。停牌占位行即使保留了收盘价，也不提供交易日证据。"""
    cutoff = ctx.collected_at.date()
    return {
        row.trade_date: row.close for row in ctx.price_data or []
        if row.symbol == ctx.symbol and row.trade_date <= cutoff and row.trade_date.weekday() < 5
        and row.volume > 0 and is_positive_finite(row.close)
    }


def valuation_reference_only(ctx: AnalysisContext) -> bool:
    """过期快照和历史参考不能通过股息率、负倍数或短历史例外重新参与评分。"""
    if ctx.hk_disclosures.get("suspension") or ("price" in ctx.reference_data and not ctx.price_data):
        return True
    # A 股适配器只在保留过期东财历史时设置此标志；港美股还可能仅是单项采集失败。
    if ctx.market == "a-shares" and ctx.valuation_data and ctx.valuation_data.cache_degraded:
        return True
    if any(record.cache_status == "stale" for key, record in ctx.collection_records.items()
           if key in {"price", "valuation"}):
        return True
    return bool(ctx.price_data and price_issue(
        max(row.trade_date for row in ctx.price_data), ctx.market, ctx.collected_at,
    ))
