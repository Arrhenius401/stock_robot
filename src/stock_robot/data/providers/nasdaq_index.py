"""Nasdaq 官方图表只采纳已收盘且身份一致的收盘点位。"""
import logging
import math
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from typing import Any

import requests

from stock_robot.core.numbers import is_positive_finite
from stock_robot.data.base import CollectionResult
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_runtime import post as collection_post
from stock_robot.data.collection_state import make_record
from stock_robot.data.processing.global_index import STUDY_CLOSE_MARKETS, market_now
from stock_robot.data.providers.us_stock import (
    US_TZ,
    us_market_holidays,
    us_market_session,
)
from stock_robot.data.schemas import (
    IndexClosePriceData,
    IndexDividendPoints,
    IndexPriceData,
    IndexRangePriceData,
)

logger = logging.getLogger(__name__)

_HISTORY_URL = "https://indexes.nasdaq.com/Index/HistoryChartData"
_HISTORY_PAGE = "https://indexes.nasdaq.com/Index/History"
NASDAQ_PRICE_SOURCE = "Nasdaq 官方指数收盘（USD）"
US_INDEX_MARKET = STUDY_CLOSE_MARKETS["SPX"]
NASDAQ_BASE_DATES = {
    symbol: (day, f"https://indexes.nasdaq.com/docs/{document}.pdf")
    for symbols, day, document in (
        (("NDXSE", "NDXSEN", "NDXSET"), "2025-06-23", "NDXSE_Versions"),
        (("NQDVRISN",), "2025-03-19", "Index_Versions_NQDVRIS"),
        (("CELSE", "CELSEN", "CELSET"), "2025-03-24", "Index_Versions_CELSE"),
        (("ASOX",), "2024-09-04", "ASOX_Versions"),
        (("NQCAPSG", "NQCAPSGN", "NQCAPSGT"), "2022-09-26", "NQCAPSG_Versions_update"),
    )
    for symbol in symbols
}
_SINA_SYMBOLS = frozenset({"NDX", "SOX", "NBI", "NDXT", "NDXX", "IXCO", "IXTC", "CELS"})
_SINA_HISTORY = "https://stock.finance.sina.com.cn/usstock/api/json.php/US_MinKService.getDailyK"


def is_nasdaq_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in us_market_holidays(day.year)


def latest_nasdaq_close(now: datetime) -> date:
    local = now.astimezone(US_TZ)
    day = local.date()
    if us_market_session(local) != "closed":
        day -= timedelta(days=1)
    while not is_nasdaq_trading_day(day):
        day -= timedelta(days=1)
    return day


def _parse_history(payload: Any, symbol: str, end: date) -> list[IndexClosePriceData]:
    # 按交易日整理 Nasdaq 收盘与日内区间字段，构造可计算相邻交易日变化的历史序列。
    if not isinstance(payload, list):
        raise TypeError("Nasdaq 指数历史响应格式无效")
    closes: dict[date, float] = {}
    ranges: dict[date, tuple[float, float]] = {}
    for item in payload:
        if not isinstance(item, dict) or item.get("FPSymbol") != symbol:
            raise ValueError("Nasdaq 指数历史身份不匹配")
        timestamp = item.get("x")
        close = item.get("y")
        if timestamp is None or close is None or not (is_positive_finite(timestamp) and is_positive_finite(close)):
            continue
        # x 是 UTC 零点编码的交易日标签，不是美国当地的成交时间。
        day = datetime.fromtimestamp(timestamp / 1000, tz=UTC).date()
        if day > end or not is_nasdaq_trading_day(day):
            continue
        if day in closes and closes[day] != close:
            raise ValueError("Nasdaq 指数历史存在同日点位冲突")
        closes[day] = close
        high, low = item.get("High"), item.get("Low")
        if (high is not None and low is not None and is_positive_finite(high)
                and is_positive_finite(low) and low <= close <= high and low < high):
            ranges[day] = (high, low)
    if len(closes) < 2:
        raise ValueError("Nasdaq 指数历史不足两个有效交易日")
    rows = []
    previous = None
    for day, close in sorted(closes.items()):
        change = (close / previous - 1) * 100 if previous else None
        if day in ranges:
            high, low = ranges[day]
            rows.append(IndexRangePriceData(symbol=symbol, trade_date=day, close=close,
                                           high=high, low=low, change_pct=change))
        else:
            rows.append(IndexClosePriceData(symbol=symbol, trade_date=day, close=close, change_pct=change))
        previous = close
    return rows


def _with_open(symbol: str, rows: list[IndexClosePriceData]) -> list[IndexPriceData | IndexClosePriceData]:
    # 按日期把新浪行情的开盘信息补到已有序列中，保留已有指数收盘数据。
    response = collection_get(_SINA_HISTORY, params={"symbol": f".{symbol}"}, timeout=(2, 4))
    response.raise_for_status()
    quotes = {q["d"]: q for q in response.json()}
    result: list[IndexPriceData | IndexClosePriceData] = []
    for row in rows:
        quote = quotes.get(row.trade_date.isoformat())
        if quote and isinstance(row, IndexRangePriceData):
            try:
                opening = float(quote["o"])
                # 新浪点位按两位小数发布，逐日核验收盘及区间身份。
                if row.low <= opening <= row.high and all(
                    abs(float(quote[k]) - value) <= 0.01
                    for k, value in (("h", row.high), ("l", row.low), ("c", row.close))
                ):
                    result.append(IndexPriceData(**row.model_dump(), open=opening, volume=int(quote["v"])))
                    continue
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                logger.debug("新浪 %s %s 日线字段无效：%s", symbol, row.trade_date, error)
        result.append(row)
    return result


def _dividend_points(symbol: str, rows: list[IndexClosePriceData]) -> IndexDividendPoints:
    # 在指定年度范围收集分红证据，用行情日期对齐计算所需的收盘价。
    end = rows[-1].trade_date
    anniversary = end.replace(year=end.year - 1, day=min(end.day, monthrange(end.year - 1, end.month)[1]))
    start = anniversary + timedelta(days=1)
    expected = {day for offset in range((end - start).days + 1)
                if is_nasdaq_trading_day(day := start + timedelta(days=offset))}
    closes = {row.trade_date: row.close for row in rows}
    response = collection_post(
        "https://indexes.nasdaq.com/Index/HistoryData",
        data={"id": symbol, "startDate": f"{start}T00:00:00", "endDate": f"{end}T00:00:00", "timeOfDay": ""},
        headers={"Referer": f"{_HISTORY_PAGE}/{symbol}", "X-Requested-With": "XMLHttpRequest"}, timeout=(4, 8))
    response.raise_for_status()
    points = {}
    for item in response.json()["aaData"]:
        day = date.fromisoformat(item["TradeDate"][:10])
        if day not in expected:
            continue
        value, cash, divisor, close = (item[key] for key in ("Idp", "DividendMarketValue", "Divisor", "Value"))
        if (day in points or item["Currency"] != "USD" or day not in closes
                or not all(type(v) in (int, float) and math.isfinite(v) for v in (value, cash, divisor, close))
                or divisor <= 0 or cash < 0 or value < 0 or abs(value - cash / divisor) > 0.00011
                or abs(close - closes[day]) > 0.001):
            raise ValueError(f"{day} 股息点数或指数收盘校验失败")
        points[day] = value
    if points.keys() != expected:
        raise ValueError("股息点数未覆盖完整十二个月交易日")
    return IndexDividendPoints(start_date=start, end_date=end, trading_days=len(points), points=math.fsum(points.values()))


def fetch_history(symbol: str, *, include_dividends: bool = False) -> CollectionResult:
    # 根据 Nasdaq 已完成的最近交易日确定历史范围，按需要附加股息资料或开盘字段。
    now = market_now()
    end = latest_nasdaq_close(now)
    start = end - timedelta(days=1835)
    try:
        response = collection_post(
            _HISTORY_URL,
            data={"id": symbol, "startDate": f"{start}T00:00:00", "endDate": f"{end}T00:00:00"},
            headers={"Referer": f"{_HISTORY_PAGE}/{symbol}", "X-Requested-With": "XMLHttpRequest"},
            timeout=(4, 8),
        )
        response.raise_for_status()
        rows = _parse_history(response.json(), symbol, end)
    except (requests.RequestException, TypeError, ValueError, OverflowError, OSError) as error:
        logger.warning("Nasdaq %s 收盘历史不可用：%s", symbol, error)
        return CollectionResult([], make_record(NASDAQ_PRICE_SOURCE, "failed", collected_at=now,
                                error_kind="fetch_failed", error_message="Nasdaq 官方收盘历史未取得或响应无效"))
    if include_dividends:
        try:
            rows[-1].dividend_points_12m = _dividend_points(symbol, rows)
        except (requests.RequestException, KeyError, TypeError, ValueError, OverflowError) as error:
            logger.info("Nasdaq %s 十二个月股息点数不可用：%s", symbol, error)
    if symbol in _SINA_SYMBOLS:
        try:
            supplemented = _with_open(symbol, rows)
            if any(isinstance(row, IndexPriceData) for row in supplemented):
                return CollectionResult(supplemented, make_record(
                    NASDAQ_PRICE_SOURCE + "；新浪美股日线补充经同日核验的开盘点位",
                    "complete", collected_at=now))
        except (requests.RequestException, KeyError, TypeError, ValueError) as error:
            logger.debug("新浪 %s 补充日线不可用：%s", symbol, error)
    return CollectionResult(rows, make_record(NASDAQ_PRICE_SOURCE, "complete", collected_at=now))
