"""深度事实专用的历史行情。只保留可复核的月末价格、派息和失配区间。"""

import hashlib
import logging
from collections import defaultdict
from datetime import UTC, date, datetime
from math import isclose, isfinite
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from stock_robot.data.collection_runtime import get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.deep_research import Security
from stock_robot.data.providers.hk_alternatives import tencent_history
from stock_robot.data.schemas import DataCollectionRecord
from stock_robot.data.storage.source_files import json_digest

logger = logging.getLogger(__name__)

# 仅对应普通股票柜台，不能根据财报币种猜测交易币种。
MARKETS = {
    "CN": ("000001.SS", "上证综指", "CNY", "Asia/Shanghai"),
    "HK": ("^HSI", "恒生指数", "HKD", "Asia/Hong_Kong"),
    "US": ("^GSPC", "标普 500", "USD", "America/New_York"),
}
SOURCE = "Yahoo Finance 日线及公司行动"


class Month(BaseModel):
    """close 已折算拆并股但未计现金股息。cash 对应上月末之后、本月末及以前。"""

    day: date
    index: float = Field(gt=0, allow_inf_nan=False)
    close: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    cash: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class Holding(BaseModel):
    symbol: str
    market: str
    day: date
    close: float
    months: dict[int, Month]
    conflicts: list[date]
    splits: list[date]
    receipts: dict[str, str]
    record: DataCollectionRecord


def month(day: date) -> int:
    return day.year * 12 + day.month


def ticker(s: Security) -> str:
    if s.market == "CN":
        return s.symbol + {"XSHG": ".SS", "XSHE": ".SZ", "XBSE": ".BJ"}[s.venue]
    if s.market == "HK":
        return s.symbol.removesuffix(".HK").lstrip("0").zfill(4) + ".HK"
    return s.symbol.replace(".", "-")


def _chart(code: str) -> tuple[dict, str]:
    response = get(
        "https://query1.finance.yahoo.com/v8/finance/chart/" + code,
        params={"range": "10y", "interval": "1d", "events": "div,splits,capitalGains"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(3, 7),
    )
    response.raise_for_status()
    chart = response.json()["chart"]
    if chart.get("error") or len(chart["result"]) != 1:
        raise ValueError("行情来源响应不完整")
    return chart["result"][0], hashlib.sha256(response.content).hexdigest()


def _number(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not isfinite(value)
    ):
        raise ValueError("行情字段不是有效数值")
    return float(value)


def _daily(
    raw: dict, code: str, market: str, asof: date, index: bool
) -> dict[date, tuple[float, float, bool]]:
    # 按市场时区将行情时间戳换成交易日期，并根据标的或指数选择对应收盘口径。
    meta = raw["meta"]
    _, _, currency, zone = MARKETS[market]
    if (
        meta["symbol"] != code
        or meta["currency"] != currency
        or meta["exchangeTimezoneName"] != zone
        or meta["instrumentType"] != ("INDEX" if index else "EQUITY")
        or meta["dataGranularity"] != "1d"
    ):
        raise ValueError("证券、币种、市场或日线口径不匹配")
    tz = ZoneInfo(zone)
    quote = raw["indicators"]["quote"][0]
    closes = quote["close"]
    adj = closes if index else raw["indicators"]["adjclose"][0]["adjclose"]
    rows = {}
    for stamp, c, a, v in zip(
        raw["timestamp"], closes, adj, quote["volume"], strict=True
    ):
        d = datetime.fromtimestamp(_number(stamp), tz).date()
        if d > asof:
            continue
        if d in rows or d.weekday() >= 5:
            raise ValueError("重复交易日或日期异常")
        close, adjusted = (_number(x) if x is not None else 0.0 for x in (c, a))
        rows[d] = (close, adjusted, index or (v is not None and _number(v) > 0))
    if not rows or max(rows) != asof or rows[asof][0] <= 0 or not rows[asof][2]:
        raise ValueError("历史行情未对齐本次收盘日")
    return rows


def _events(raw: dict, market: str, day: date) -> tuple[dict[date, float], set[date]]:
    # 按市场时区归集现金分派与拆股日期，供持有期收益计算分别处理。
    _, _, currency, zone = MARKETS[market]
    tz = ZoneInfo(zone)
    events = raw.get("events", {})
    cash: dict[date, float] = {}
    splits = set()
    for kind, group in events.items():
        for row in group.values():
            d = datetime.fromtimestamp(_number(row["date"]), tz).date()
            if d > day:
                # 后续拆股会改变整条曲线的每股口径，不能用于较早的快照。
                if kind == "splits":
                    raise ValueError("存在观察日后的拆股")
                continue
            if (
                kind == "splits"
                and min(_number(row["numerator"]), _number(row["denominator"])) > 0
                and d not in splits
            ):
                splits.add(d)
            elif (
                kind == "dividends"
                and d not in cash
                and row.get("currency", currency) == currency
                and _number(row["amount"]) > 0
            ):
                cash[d] = _number(row["amount"])
            else:
                raise ValueError("公司行动重复、币种不符或类型不支持")
    return cash, splits


def _reconcile(
    prices: dict[date, tuple[float, float, bool]],
    cash: dict[date, float],
    splits: set[date],
) -> set[date]:
    """复权价只用来校验除息变化，回放始终用拆股折算价加一次现金。"""
    conflicts = (set(cash) | splits) - prices.keys()
    prior = None
    for d, (price, adjusted, traded) in sorted(prices.items()):
        if price <= 0 or adjusted <= 0:
            conflicts.add(d)
            prior = None
            continue
        if prior:
            close, adj = prior
            implied = close - adj * price / adjusted
            # 容忍报价浮点舍入。因子变化缺少对应事件时同样拦截。
            if not isclose(
                implied, cash.get(d, 0), rel_tol=0.002, abs_tol=close * 0.00001
            ):
                conflicts.add(d)
            if d in splits and (not traded or not 0.5 < price / close < 1.5):
                conflicts.add(d)
        elif d in cash or d in splits:
            conflicts.add(d)
        prior = (price, adjusted)
    return conflicts


def _confirm_hk(
    code: str,
    prices: dict[date, tuple[float, float, bool]],
    days: list[date],
    receipts: dict[str, str],
) -> dict[date, float]:
    """半日市可能只有零量占位。核实当日成交及相邻交易日的折算口径，禁止直接沿用前收。"""
    verified = {}
    for year in sorted({d.year for d in days}, reverse=True):
        try:
            rows = tencent_history(code, f"{year - 1}-12-15", f"{year + 1}-01-15", 420)
            traded = {
                date.fromisoformat(r[0]): float(r[2]) for r in rows if float(r[5]) > 0
            }
            if len(traded) != sum(float(r[5]) > 0 for r in rows):
                continue
            ordered = sorted(traded)
            for i, d in enumerate(ordered[1:-1], 1):
                if d.year != year or d not in days or not 0 < traded[d] < float("inf"):
                    continue
                if all(
                    k in prices
                    and prices[k][2]
                    and isclose(traded[k], prices[k][0], rel_tol=0.0001)
                    for k in (ordered[i - 1], ordered[i + 1])
                ):
                    verified[d] = traded[d]
                    receipts["腾讯港股日线" + str(year)] = json_digest(rows)
        except Exception as exc:  # noqa: BLE001 — 补查单年失败不能覆盖此前已核实的月末
            logger.warning("%s %s 月末成交未核实 %s", code, year, type(exc).__name__)
    return verified


def collect_holding(
    security: Security, day: date, close: float
) -> ValueResult[Holding]:
    """按当地基准确认已结束月份。停牌不沿用前一个交易日的价格。"""
    market = security.market
    code = ticker(security)
    index = MARKETS[market][0]
    raw, stock_hash = _chart(code)
    prices = _daily(raw, code, market, day, False)
    if not isclose(prices[day][0], close, rel_tol=0.0001, abs_tol=0.0001):
        raise ValueError("历史行情与独立收盘价不一致")
    cash, splits = _events(raw, market, day)
    conflicts = _reconcile(prices, cash, splits)
    ref, index_hash = _chart(index)
    benchmark = _daily(ref, index, market, day, True)
    dates: dict[int, list[date]] = defaultdict(list)
    for d in sorted(benchmark):
        if month(d) < month(day):
            dates[month(d)].append(d)
    receipts = {code: stock_hash, index: index_hash}
    missing = [
        days[-1]
        for k, days in dates.items()
        if k >= month(day) - 73 and days[-1] in prices and not prices[days[-1]][2]
    ]
    confirmed = (
        _confirm_hk(security.symbol[:5], prices, missing, receipts)
        if market == "HK"
        else {}
    )
    months = {}
    first = min(prices)
    for key, days in dates.items():
        end = days[-1]
        if end < first or len(days) < 10 or end.day < 20 or benchmark[end][0] <= 0:
            continue
        price, _, active = prices.get(end, (0, 0, False))
        if end in confirmed and end not in cash and end not in splits:
            price, active = confirmed[end], True
        # 行情缺日或拆股、派息对不上时，切断经过该月的路径，不把缺口算成零股息。
        valid = all(d in prices for d in days) and not any(
            month(d) == key for d in conflicts
        )
        months[key] = Month(
            day=end,
            index=benchmark[end][0],
            close=price if active and price > 0 else None,
            cash=sum(v for d, v in cash.items() if month(d) == key) if valid else None,
        )
    if not months:
        raise ValueError("尚无完整月末行情")
    record = make_record(
        SOURCE,
        "partial" if conflicts else "complete",
        collected_at=datetime.now(UTC),
        error_message="部分除息变化与公司行动不符" if conflicts else "",
    )
    result = Holding(
        symbol=security.symbol,
        market=market,
        day=day,
        close=close,
        months=months,
        conflicts=sorted(conflicts),
        splits=sorted(splits),
        receipts=receipts,
        record=record,
    )
    return ValueResult(result, record)
