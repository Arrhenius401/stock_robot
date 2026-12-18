"""当前价格共用入口：收盘后必须查询，行情时间不能使用采集时间。"""
from datetime import datetime

import pytest

from stock_robot.data.providers.current_quote import collect_current_quote
from stock_robot.data.providers.latest_quote import load_hk_quote, price_presentation


@pytest.mark.parametrize("market,symbol,path,raw,price", [
    ("a-shares", "002714", "stock_robot.data.providers.latest_quote.load_latest_quote",
     {"status": "ok", "price": 45.82, "quoted_at": "2026-11-17T16:14:24+08:00", "source": "腾讯行情"}, 45.82),
    ("us", "NVDA", "stock_robot.data.providers.us_stock.us_quote",
     {"price": 156.14, "quoted_at": "2026-11-17 17:39:11", "close_time": "Nov 16 04:00PM EST",
      "after_hours_price": 155.4}, 156.14),
])
def test_non_open_sessions_still_fetch(mocker, market, symbol, path, raw, price):
    fetch = mocker.patch(path, return_value=raw)
    quote = collect_current_quote(market, symbol, daily_end="2026-11-16",
                                  now=datetime.fromisoformat("2026-11-17T17:40:00+08:00"))
    fetch.assert_called_once()
    assert quote["status"] == "ok" and quote["price"] == price
    assert quote["quoted_at"] != "2026-11-17T17:40:00+08:00"
    display = price_presentation(quote, 46.3, "2026-11-16")
    assert "UTC" in display["note"] and "来源" not in display["note"]
    assert ("未开盘" if market == "us" else "已收盘") in display["note"]


@pytest.mark.parametrize("stamp", ["2026-11-18T16:00:00+08:00", "2026-11-15T16:00:00+08:00", "2026-11-17T16:00:00"])
def test_invalid_quote_time_falls_back(mocker, stamp):
    mocker.patch("stock_robot.data.providers.latest_quote.load_latest_quote", return_value={
        "status": "ok", "price": 45.82, "quoted_at": stamp})
    quote = collect_current_quote("a-shares", "002714", daily_end="2026-11-16",
                                  now=datetime.fromisoformat("2026-11-17T17:40:00+08:00"))
    assert quote["status"] == "unavailable"
    assert price_presentation(quote, 46.3, "2026-11-16")["value"] == 46.3


@pytest.mark.parametrize("now, expected, market, symbol, path", [
    ("2026-11-17T08:00:00+08:00", "未开盘", "a-shares", "002714", "stock_robot.data.providers.latest_quote.load_latest_quote"),
    ("2026-11-17T10:00:00+08:00", "行情未更新（最近报价）", "a-shares", "002714", "stock_robot.data.providers.latest_quote.load_latest_quote"),
    ("2026-11-17T10:00:00+08:00", "行情未更新（最近报价）", "hk", "00700.HK", "stock_robot.data.providers.latest_quote.load_hk_quote"),
    ("2026-11-17T18:00:00+08:00", "休市（最近报价）", "hk", "00700.HK", "stock_robot.data.providers.latest_quote.load_hk_quote"),
])
def test_weekday_old_snapshot_does_not_claim_intraday_quote(mocker, market, symbol, path, now, expected):
    mocker.patch(path, return_value={"status": "ok", "price": 1,
                                    "quoted_at": "2026-11-16T16:00:00+08:00"})
    quote = collect_current_quote(market, symbol, now=datetime.fromisoformat(now))
    assert quote["status"] == "ok"
    assert quote["market_state"] == expected


@pytest.mark.parametrize("now,close,expected", [
    ("2026-07-07T08:00:00-04:00", "Jul 06 04:00PM EDT", "2026-07-06T16:00:00-04:00"),
    ("2027-01-01T08:00:00-05:00", "Dec 31 04:00PM EST", "2026-12-31T16:00:00-05:00"),
    ("2026-11-27T14:00:00-05:00", "Nov 27 01:00PM EST", "2026-11-27T13:00:00-05:00"),
])
def test_us_close_time_handles_dst_year_and_early_close(mocker, now, close, expected):
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={"price": 100, "close_time": close,
                                                       "after_hours_price": 999})
    quote = collect_current_quote("us", "NVDA", now=datetime.fromisoformat(now))
    assert quote["price"] == 100 and quote["quoted_at"] == expected
    assert "行情未更新" not in quote["market_state"]


def test_network_failure_preserves_daily_fallback(mocker):
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", side_effect=TimeoutError("模拟失败"))
    mocker.patch("stock_robot.data.providers.us_nasdaq.current_quote", side_effect=TimeoutError("备用失败"))
    quote = collect_current_quote("us", "NVDA", now=datetime.fromisoformat("2026-11-17T08:00:00-05:00"))
    display = price_presentation(quote, 90, "2026-11-16")
    assert display["value"] == 90 and display["kind"] == "close_fallback"
    assert display["note"] == "报价暂不可用，日线收盘价；截至 2026-11-16"


@pytest.mark.parametrize("as_of,stamp,expected", [
    ("2026-11-17T11:00:00+08:00", "10:45:00", "交易中"),
    ("2026-11-17T17:00:00+08:00", "16:08:00", "已收盘"),
])
def test_hk_uses_sina_when_tencent_unavailable(mocker, as_of, stamp, expected):
    mocker.patch("stock_robot.data.providers.latest_quote.load_hk_quote", side_effect=load_hk_quote)
    mocker.patch("stock_robot.data.providers.hk_alternatives.tencent_snapshot", side_effect=TimeoutError)
    body = f'var hq_str_rt_hk00700="TENCENT,腾讯控股,349,350,356,340,354,4,1.14,0,0,0,0,0,0,0,0,2026/11/17,{stamp},0";'
    mocker.patch("stock_robot.data.providers.latest_quote.collection_get", return_value=mocker.Mock(content=body.encode("gb18030")))
    quote = collect_current_quote("hk", "00700.HK", now=datetime.fromisoformat(as_of))
    assert quote["status"] == "ok" and quote["price"] == 354
    assert quote["market_state"] == expected
    assert quote["quoted_at"] == f"2026-11-17T{stamp}+08:00"
    assert "新浪" in quote["source"]
    assert "腾讯" in quote["attempts"][0]["source"]
    expired = collect_current_quote("hk", "00700.HK", now=datetime.fromisoformat("2026-11-18T17:00:00+08:00"),
                                    daily_end="2026-11-18")
    assert expired["status"] == "unavailable" and len(expired["attempts"]) == 2


def test_nasdaq_fallback_keeps_regular_close_and_uses_exact_stock_identity(mocker):
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", side_effect=TimeoutError)
    response = mocker.Mock()
    data = {
        "assetClass": "STOCKS", "symbol": "BRK.B",
        "primaryData": {"lastSalePrice": "$600", "lastTradeTimestamp": "Nov 17, 2026 8:00 AM ET"},
        "secondaryData": {"lastSalePrice": "$580", "lastTradeTimestamp": "Closed at Nov 16, 2026 4:00 PM ET"},
    }
    response.json.return_value = {"data": data}
    mocker.patch("stock_robot.data.providers.us_nasdaq.get", return_value=response)
    now = datetime.fromisoformat("2026-11-17T08:00:00-05:00")
    quote = collect_current_quote("us", "BRK.B", now=now, daily_end="2026-11-16")
    assert quote["price"] == 580 and quote["quoted_at"] == "2026-11-16T16:00:00-05:00"
    assert "Nasdaq" in quote["source"]
    data["symbol"] = "BRK.A"
    assert collect_current_quote("us", "BRK.B", now=now)["status"] == "unavailable"
