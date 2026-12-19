"""首批全球指数的日线口径与市场本地时间。"""
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pandas as pd

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.schemas import IndexClosePriceData, IndexPriceData

GLOBAL_PRICE_SOURCE = "新浪全球指数历史"
GLOBAL_LONG_PRICE_SOURCE = "东方财富全球指数历史"
KOSPI_NAVER_SOURCE = "Naver 金融 KOSPI 价格指数日线"
KOSPI_NAVER_DAILY = "https://fchart.stock.naver.com/sise.nhn?symbol=KOSPI&timeframe=day&count=1500&requestType=0"
STOXX_PRICE_PAGE = "https://stoxx.com/index/sx5e/"
STOXX_PRICE_SOURCE = "STOXX 官方 EURO STOXX 50 欧元价格指数收盘"
GLOBAL_STUDY_SYMBOLS = frozenset({"000300", "SPX", "N225", "KOSPI", "FTSE", "SX5E"})
GLOBAL_EM_IDENTITIES = {
    "N225": ("日经225", "N225"),
    "KOSPI": ("韩国KOSPI", "KS11"),
    "FTSE": ("英国富时100", "FTSE"),
    "SX5E": ("欧洲斯托克50", "SX5E"),
}


@dataclass(frozen=True)
class GlobalIndexMarket:
    label: str
    timezone: str
    currency: str
    close_time: time

    def latest_possible_close(self, now: datetime) -> date:
        local = now.astimezone(ZoneInfo(self.timezone))
        day = local.date() if local.time() >= self.close_time else local.date() - timedelta(days=1)
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        return day


# 英国包含收盘竞价，欧元区按编制方指数发布时段，韩国兼顾高考日延时收盘。
GLOBAL_INDEX_MARKETS = {
    "jp": GlobalIndexMarket("日本指数", "Asia/Tokyo", "JPY", time(15, 30)),
    "kr": GlobalIndexMarket("韩国指数", "Asia/Seoul", "KRW", time(16, 30)),
    "uk": GlobalIndexMarket("英国指数", "Europe/London", "GBP", time(16, 35)),
    "eurozone": GlobalIndexMarket("欧元区指数", "Europe/Paris", "EUR", time(18)),
}


STUDY_CLOSE_MARKETS = {
    "000300": GlobalIndexMarket("沪深", "Asia/Shanghai", "CNY", time(15)),
    "SPX": GlobalIndexMarket("美国", "America/New_York", "USD", time(16)),
    **{code: GLOBAL_INDEX_MARKETS[market]
       for code, market in {"N225": "jp", "KOSPI": "kr", "FTSE": "uk", "SX5E": "eurozone"}.items()},
}


def market_now() -> datetime:
    return datetime.now(UTC)


def fetch_naver_kospi_frame() -> pd.DataFrame:
    response = collection_get(KOSPI_NAVER_DAILY, timeout=(4, 6))
    response.raise_for_status()
    chart = ElementTree.fromstring(response.content.decode("euc-kr")).find("./chartdata")
    if chart is None or chart.get("symbol") != "KOSPI" or chart.get("timeframe") != "day":
        raise ValueError("Naver 日线缺少 KOSPI 指数标识")
    rows = []
    for item in chart.findall("item"):
        fields = item.get("data", "").split("|")
        if len(fields) == 6 and len(fields[0]) == 8 and fields[0].isdecimal():
            day, opening, high, low, close, volume = fields
            rows.append((f"{day[:4]}-{day[4:6]}-{day[6:]}", opening, high, low, close, volume))
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])


def fetch_stoxx_daily_frame() -> pd.DataFrame:
    response = collection_get(STOXX_PRICE_PAGE, timeout=(3, 5))
    response.raise_for_status()
    html = response.text
    if "EU0009658145" not in html or "(SX5E)" not in html:
        raise ValueError("STOXX 图表缺少欧元价格指数标识")
    series = set(re.findall(r"window\.chart_data\s*=\s*(\[\[.*?\]\]);", html))
    if len(series) != 1:
        raise ValueError("STOXX 图表缺少唯一的日收盘序列")
    points = json.loads(series.pop())
    rows = [(datetime.fromtimestamp(stamp / 1000, UTC).date().isoformat(), close) for stamp, close in points]
    return pd.DataFrame(rows, columns=["date", "close"])


def attach_matching_ohlc(
    closes: list[IndexPriceData | IndexClosePriceData],
    supplemental: list[IndexPriceData | IndexClosePriceData],
) -> list[IndexPriceData | IndexClosePriceData]:
    """以编制方收盘为准，收盘一致时补充旧来源的开高低。"""
    ranges = {row.trade_date: row for row in supplemental if isinstance(row, IndexPriceData)}
    merged = []
    for row in closes:
        match = ranges.get(row.trade_date)
        if match and abs(match.close - row.close) <= 0.05 and match.low <= row.close <= match.high:
            merged.append(match.model_copy(update={"close": row.close, "change_pct": row.change_pct}))
        else:
            merged.append(row)
    return merged


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def normalize_global_prices(
    frame: Any, symbol: str, cutoff: date, *, source: str = GLOBAL_PRICE_SOURCE,
) -> list[IndexPriceData | IndexClosePriceData]:
    # 将全球指数行情按交易日归一并去掉无效记录，再用前一个有效收盘计算变化。
    by_day: dict[date, IndexPriceData | IndexClosePriceData] = {}
    for raw in frame.to_dict("records"):
        try:
            day = date.fromisoformat(str(raw["date"]))
        except (KeyError, ValueError):
            continue
        close = _positive(raw.get("close"))
        if close is None or day > cutoff or day.weekday() >= 5:
            continue
        opening = _positive(raw.get("open"))
        high = _positive(raw.get("high"))
        low = _positive(raw.get("low"))
        row: IndexPriceData | IndexClosePriceData
        if opening is not None and high is not None and low is not None and low <= min(opening, close) <= max(opening, close) <= high:
            row = IndexPriceData(symbol=symbol, trade_date=day, open=opening, high=high, low=low,
                                 close=close, volume=int(_positive(raw.get("volume")) or 0))
        else:
            row = IndexClosePriceData(symbol=symbol, trade_date=day, close=close)
        by_day[day] = row
    rows = [by_day[day] for day in sorted(by_day)]
    previous_close = None
    for row in rows:
        row._data_source = source
        if previous_close is not None:
            row.change_pct = (row.close / previous_close - 1) * 100
        previous_close = row.close
    return rows
