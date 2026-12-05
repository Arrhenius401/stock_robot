"""Nasdaq 官方图表只采纳已收盘且身份一致的收盘点位。"""
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

import requests

from data.base import CollectionResult
from data.collection_state import make_record
from data.global_index import STUDY_CLOSE_MARKETS, market_now
from data.schemas import IndexClosePriceData
from data.us_stock import US_TZ, us_market_holidays, us_market_session
from utils.numbers import is_positive_finite

logger = logging.getLogger(__name__)

_HISTORY_URL = "https://indexes.nasdaq.com/Index/HistoryChartData"
_HISTORY_PAGE = "https://indexes.nasdaq.com/Index/History"
NASDAQ_PRICE_SOURCE = "Nasdaq 官方指数收盘（USD）"
US_INDEX_MARKET = STUDY_CLOSE_MARKETS["SPX"]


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
    if not isinstance(payload, list):
        raise TypeError("Nasdaq 指数历史响应格式无效")
    closes: dict[date, float] = {}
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
    if len(closes) < 2:
        raise ValueError("Nasdaq 指数历史不足两个有效交易日")
    rows = []
    previous = None
    for day, close in sorted(closes.items()):
        rows.append(IndexClosePriceData(symbol=symbol, trade_date=day, close=close,
                                        change_pct=(close / previous - 1) * 100 if previous else None))
        previous = close
    return rows


def fetch_history(symbol: str) -> CollectionResult:
    now = market_now()
    end = latest_nasdaq_close(now)
    start = end - timedelta(days=1835)
    try:
        response = requests.post(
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
    return CollectionResult(rows, make_record(NASDAQ_PRICE_SOURCE, "complete", collected_at=now))
