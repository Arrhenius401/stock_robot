"""按市场最近常规收盘日判断普通报告日线的时效。"""
from datetime import date, datetime, timedelta

from stock_robot.data.processing.market_hours import HONG_KONG, SHANGHAI

MAX_CLOSE_LAG = timedelta(days=7)


def close_day(market: str, now: datetime) -> date:
    """用当地时钟，不按服务器的午夜换日。未知休市日由宽限期吸收。"""
    if market == "us":
        from stock_robot.data.providers.nasdaq_index import latest_nasdaq_close

        return latest_nasdaq_close(now)
    if market not in {"hk", "a-shares"}:
        from stock_robot.data.processing.global_index import GLOBAL_INDEX_MARKETS

        if market in GLOBAL_INDEX_MARKETS:
            return GLOBAL_INDEX_MARKETS[market].latest_possible_close(now)
    local = now.astimezone(HONG_KONG if market == "hk" else SHANGHAI)
    day = local.date()
    if local.hour < (16 if market == "hk" else 15):
        day -= timedelta(days=1)
    return day - timedelta(days=max(day.weekday() - 4, 0))


def crossed_close(collected_at: datetime | None, market: str, now: datetime) -> bool:
    """盘前采集的快照即使仍在 TTL 内，也要在下一次收盘后刷新。"""
    if collected_at is None or collected_at.tzinfo is None:
        return False
    return close_day(market, collected_at) < close_day(market, now)


def price_issue(latest: date | None, market: str, now: datetime) -> str:
    """超过宽限期的历史序列不可代替当前行情。没有公告证据时不推断停牌。"""
    if latest is None:
        return "未取得有效日线"
    if latest > now.astimezone(SHANGHAI).date():
        return "行情日期晚于采集日期"
    if close_day(market, now) - latest > MAX_CLOSE_LAG:
        return f"行情过旧（截至 {latest.isoformat()}），可能停牌或来源延迟，仅作历史参考"
    return ""
