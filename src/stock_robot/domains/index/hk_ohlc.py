"""以恒生官方交易日和收盘为唯一价格基准，补充开高低。"""
import logging
from datetime import date
from typing import Any

import requests

from stock_robot.data.providers.hk_alternatives import tencent_history
from stock_robot.data.providers.hk_eastmoney import finite_number
from stock_robot.data.schemas import IndexClosePriceData, IndexPriceData

logger = logging.getLogger(__name__)


def match_hk_ohlc(official: list[IndexClosePriceData], quotes: list[list[Any]],
                      *, source: str = "腾讯") -> list[IndexPriceData] | None:
    # 逐日把恒生官方收盘与同日行情匹配，只有匹配的日期才补入开盘与区间字段。
    expected = {row.trade_date for row in official}
    by_day = {}
    for quote in quotes:
        if not isinstance(quote, list) or len(quote) < 5:
            return None
        try:
            day = date.fromisoformat(quote[0])
        except (ValueError, TypeError):
            return None
        if day not in expected:
            continue
        if day in by_day:
            return None
        by_day[day] = quote
    result = []
    for row in official:
        quote = by_day.get(row.trade_date)
        if quote is None:
            return None
        opening, close, high, low = (finite_number(value) for value in quote[1:5])
        if opening is None or close is None or high is None or low is None:
            return None
        if abs(close - row.close) > 0.005:
            return None
        # 新浪收盘偶有浮点尾差，仍以已核验的官方收盘校验价格区间。
        bounds_close = row.close if source == "新浪" else close
        if not 0 < low <= min(opening, row.close, bounds_close) <= max(opening, row.close, bounds_close) <= high:
            return None
        item = IndexPriceData(**row.model_dump(), open=opening, high=high, low=low,
                              volume=0)
        item._data_source = f"恒生官方收盘 + {source} OHLC"
        result.append(item)
    return result


def _sina_quotes(symbol: str) -> list[list[Any]]:
    import akshare as ak

    frame: Any = ak.stock_hk_index_daily_sina(symbol=symbol)
    return [[str(row["date"])[:10], row["open"], row["close"], row["high"], row["low"]]
            for row in frame.to_dict("records")]


def fetch_hk_ohlc(symbol: str, official: list[IndexClosePriceData]) -> list[IndexPriceData] | None:
    if not official:
        return None
    first, last = min(row.trade_date for row in official), max(row.trade_date for row in official)
    try:
        quotes = [quote for year in range(first.year, last.year + 1) for quote in tencent_history(
            symbol, str(max(first, date(year, 1, 1))), str(min(last, date(year, 12, 31))), 400)]
        matched = match_hk_ohlc(official, quotes)
        if matched is not None:
            return matched
    except (requests.RequestException, TypeError, ValueError) as error:
        logger.warning("%s 腾讯 OHLC 请求失败: %s", symbol, error)
    try:
        return match_hk_ohlc(official, _sina_quotes(symbol), source="新浪")
    except Exception as error:  # noqa: BLE001 — 隔离 AkShare 备用请求
        logger.warning("%s 新浪 OHLC 请求失败: %s", symbol, type(error).__name__)
        return None
