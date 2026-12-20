"""华尔街见闻 XAU/USD 独立日线。与新浪报价的收盘定义不同，整段取用。"""
import json
from datetime import UTC, date, datetime

from stock_robot.data.collection_runtime import get
from stock_robot.domains.gold.models import GoldBar

SOURCE = "华尔街见闻 XAU/USD 参考行情"
URL = ("https://api-ddc-wscn.awtmt.com/market/kline?prod_code=XAUUSD&tick_count=1500"
       "&period_type=86400&fields=tick_at,open_px,close_px,high_px,low_px")


def fetch_international(cutoff: date, end: date) -> list[GoldBar]:
    response = get(URL, timeout=7, headers={"User-Agent": "Mozilla/5.0"})
    response.raise_for_status()
    return parse_international(response.content, cutoff, end)


def parse_international(content: bytes, cutoff: date, end: date) -> list[GoldBar]:
    """按响应字段名解析，UTC 零点标记交易日期，不表示该时刻已收盘。"""
    try:
        raw = json.loads(content)
        data = raw["data"]
        fields = data["fields"]
        quotes = data["candle"]["XAUUSD"]
        required = {"open_px", "close_px", "high_px", "low_px", "tick_at"}
        if (raw["code"] != 20000 or quotes["securities_type"] != "commodity"
                or not isinstance(fields, list) or set(fields) != required or len(fields) != len(required)):
            raise ValueError("XAU/USD 代码或列名不符")
        bars = []
        seen = set()
        for row in quotes["lines"]:
            if not isinstance(row, list) or any(type(x) not in (float, int) for x in row):
                raise ValueError("XAU/USD 价格字段异常")
            values = dict(zip(fields, row, strict=True))
            stamp = values["tick_at"]
            if type(stamp) is not int or stamp % 86400:
                raise ValueError("XAU/USD 交易日标记异常")
            day = datetime.fromtimestamp(stamp, UTC).date()
            if not cutoff <= day <= end:
                continue
            if day in seen:
                raise ValueError("XAU/USD 交易日重复")
            seen.add(day)
            bar = GoldBar(trade_date=day, open=values["open_px"], high=values["high_px"],
                          low=values["low_px"], close=values["close_px"])
            # 数据商在部分休市日填入四价相同的占位行，不能计入收益率或均线。
            if bar.high != bar.low:
                bars.append(bar)
        return sorted(bars, key=lambda item: item.trade_date)
    except (TypeError, KeyError, OverflowError, OSError) as error:
        raise ValueError("华尔街见闻 XAU/USD 日线结构异常") from error
