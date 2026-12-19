"""Nasdaq 公开个股页面的美股报价与公司总市值。"""
from datetime import datetime, time, timedelta
from typing import Any

from stock_robot.core.numbers import is_positive_finite, parse_cn_number
from stock_robot.data.collection_runtime import get, memoized
from stock_robot.data.providers.us_industry import normalize_us_code

SOURCE = "Nasdaq 个股行情"
_URL = "https://api.nasdaq.com/api/quote"
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*", "Referer": "https://www.nasdaq.com/"}


def _request(ticker: str, section: str) -> dict[str, Any]:
    def fetch() -> dict[str, Any]:
        response = get(f"{_URL}/{ticker}/{section}", headers=_HEADERS, params={"assetclass": "stocks"},
                       timeout=(5, 8))
        response.raise_for_status()
        raw = response.json()
        data = raw.get("data") if isinstance(raw, dict) else None
        if (not isinstance(data, dict) or normalize_us_code(data.get("symbol")) != ticker
                or str(data.get("assetClass", "")).lower() != "stocks"):
            raise ValueError("Nasdaq 未返回对应股票")
        return data

    return memoized(("Nasdaq", ticker, section), fetch)


def _regular_quote(block: Any, now: datetime, session: str) -> dict[str, Any] | None:
    # 解析 Nasdaq 常规时段报价，识别收盘时间标记和计价币种后再返回价格。
    from stock_robot.data.providers.us_stock import (
        US_TZ,
        us_market_early_closes,
        us_market_holidays,
    )

    if not isinstance(block, dict):
        return None
    stamp_text = str(block.get("lastTradeTimestamp") or "")
    closing = stamp_text.startswith("Closed at ")
    price_text = str(block.get("lastSalePrice") or "")
    currency = block.get("currency")
    if (not stamp_text.endswith(" ET") or closing != (session != "open")
            or not price_text.startswith("$") or currency not in (None, "", "USD")):
        return None
    try:
        stamp = datetime.strptime(stamp_text.removeprefix("Closed at ").removesuffix(" ET"),
                                  "%b %d, %Y %I:%M %p").replace(tzinfo=US_TZ)
    except ValueError:
        return None
    day = stamp.date()
    cutoff = time(13) if day in us_market_early_closes(day.year) else time(16)
    if (stamp > now + timedelta(minutes=2) or stamp < now - timedelta(days=14)
            or day.weekday() >= 5 or day in us_market_holidays(day.year)
            or (closing and stamp.time() != cutoff)
            or (not closing and (day != now.date() or not time(9, 30) <= stamp.time() <= cutoff))):
        return None
    price = parse_cn_number(price_text.removeprefix("$"))
    if not is_positive_finite(price):
        return None
    change_pct = parse_cn_number(str(block.get("percentageChange") or "").removesuffix("%"))
    source = SOURCE if block.get("isRealTime") is True else f"{SOURCE}（延迟）"
    return {"status": "ok", "price": price, "change_pct": change_pct,
            "quoted_at": stamp.isoformat(), "source": source}


def current_quote(ticker: str, *, now: datetime, session: str) -> dict[str, Any]:
    ticker = normalize_us_code(ticker)
    data = _request(ticker, "info")
    for section in ("primaryData", "secondaryData"):
        quote = _regular_quote(data.get(section), now, session)
        if quote is not None:
            return {"symbol": ticker, **quote}
    raise ValueError("Nasdaq 未返回有效的美股常规时段报价")


def market_cap(ticker: str, *, now: datetime) -> tuple[float, datetime]:
    """页面说明总市值按最新成交价计算，取同一证券的主报价日期。"""
    from stock_robot.data.providers.us_stock import us_market_session

    ticker = normalize_us_code(ticker)
    info = _request(ticker, "info")
    quote = _regular_quote(info.get("primaryData"), now, us_market_session(now))
    if quote is None:
        raise ValueError("Nasdaq 总市值缺少可核实的常规行情日期")
    summary = _request(ticker, "summary").get("summaryData")
    cap = summary.get("MarketCap") if isinstance(summary, dict) else None
    value = parse_cn_number(cap.get("value")) if isinstance(cap, dict) else None
    if value is None or not is_positive_finite(value):
        raise ValueError("Nasdaq 总市值无效")
    return value, datetime.fromisoformat(quote["quoted_at"])


def indicated_dividend_yield(ticker: str, *, now: datetime) -> tuple[float, datetime]:
    """以 Nasdaq 年化现金股息和该股常规行情计算指示股息率。"""
    from stock_robot.data.providers.us_stock import (
        us_market_holidays,
        us_market_session,
    )

    ticker = normalize_us_code(ticker)
    summary = _request(ticker, "summary").get("summaryData")
    annual = summary.get("AnnualizedDividend") if isinstance(summary, dict) else None
    text = str(annual.get("value") or "") if isinstance(annual, dict) else ""
    amount = parse_cn_number(text.removeprefix("$")) if text.startswith("$") else None
    if amount is None or not is_positive_finite(amount):
        raise ValueError("Nasdaq 未披露可核实的美元年化股息")
    info = _request(ticker, "info")
    trade = info.get("primaryData")
    session = us_market_session(now)
    quote = _regular_quote(trade, now, session)
    if quote is not None:
        return amount / quote["price"] * 100, datetime.fromisoformat(quote["quoted_at"])
    if not isinstance(trade, dict) or info.get("marketStatus") != "Closed" or session == "open":
        raise ValueError("Nasdaq 缺少可核实的常规行情")
    stamp = datetime.strptime(str(trade.get("lastTradeTimestamp")), "%b %d, %Y").replace(tzinfo=now.tzinfo)
    price = str(trade.get("lastSalePrice") or "")
    close = parse_cn_number(price.removeprefix("$")) if price.startswith("$") else None
    if (close is None or not is_positive_finite(close) or trade.get("currency") not in (None, "", "USD")
            or not 0 <= (now.date() - stamp.date()).days <= 7 or stamp.weekday() >= 5
            or stamp.date() in us_market_holidays(stamp.year)):
        raise ValueError("Nasdaq 收盘价日期、币种或金额无效")
    return amount / close * 100, stamp
