"""三市场个股股息率接口的身份、单位和失败边界。"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import requests

from stock_robot.data.processing.dividend_yield import (
    A_TTM_BASIS,
    a_share_dividend_yield,
    hk_dividend_yield,
    us_dividend_yield,
)


def test_a_share_sums_cash_per_share_before_cutoff(mocker):
    frame = pd.DataFrame([
        {"方案进度": "实施分配", "现金分红-现金分红比例": cash, "除权除息日": day}
        for cash, day in [(50, "2025-05-02"), (2, "2025-12-01"), (3, "2026-05-02"), (20, "2026-07-02")]
    ])
    mocker.patch("stock_robot.data.processing.dividend_yield.ak.stock_fhps_detail_em", return_value=frame)
    result = a_share_dividend_yield("600519", as_of=date(2026, 6, 1), close=25)
    assert result.value == pytest.approx(2.0)
    assert result.as_of == date(2026, 6, 1)


@pytest.mark.parametrize(("description", "expected"), [("10转3.00", 0.0), ("10送1派2", None)])
def test_a_share_empty_response_and_no_cash_are_zero(mocker, description, expected):
    mocker.patch("stock_robot.data.processing.dividend_yield._sina_dividends", side_effect=ValueError)
    fetch = mocker.patch("stock_robot.data.processing.dividend_yield.ak.stock_fhps_detail_em", return_value=pd.DataFrame())
    day = date(2026, 6, 1)
    assert a_share_dividend_yield("688981", as_of=day, close=25).value == 0
    fetch.return_value = pd.DataFrame([{
        "方案进度": "实施分配", "现金分红-现金分红比例": None,
        "现金分红-现金分红比例描述": description, "除权除息日": "2026-05-02",
    }])
    assert a_share_dividend_yield("600519", as_of=day, close=25).value == expected


@pytest.mark.parametrize(("code", "message", "expected"), [
    (9201, "返回数据为空", 0.0),
    (9999, "接口异常", None),
])
def test_a_share_distinguishes_eastmoney_no_data_from_failure(mocker, code, message, expected):
    mocker.patch("stock_robot.data.processing.dividend_yield.ak.stock_fhps_detail_em", side_effect=TypeError("result is None"))
    response = mocker.Mock()
    response.json.return_value = {"code": code, "message": message, "result": None}
    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", return_value=response)
    assert a_share_dividend_yield("688981", as_of=date(2026, 6, 1), close=25).value == expected


@pytest.mark.parametrize("implemented", [True, False])
def test_a_share_sina_fallback_counts_only_proven_cash_dividends(mocker, implemented):
    from stock_robot.analysis.valuation_rules import a_share_scoring_yield
    from stock_robot.data.providers.akshare import AkShareAdapter
    from stock_robot.data.schemas import AnalysisContext, PriceData, ValuationData

    day = date(2026, 10, 21)
    mocker.patch("stock_robot.data.providers.akshare._ak_daily", side_effect=TimeoutError)
    mocker.patch("stock_robot.data.providers.akshare._ak_hist", return_value=pd.DataFrame([
        {"日期": "2026-10-22", "收盘": 9}, {"日期": "2026-10-21", "收盘": 7.0},
    ]))
    mocker.patch("stock_robot.data.processing.dividend_yield.a_share_dividend_records", side_effect=TimeoutError)
    headers = pd.MultiIndex.from_tuples([
        ("分红", "公告日期", "公告日期"), ("分红", "进度", "进度"),
        ("分红", "除权除息日", "除权除息日"), ("分红", "分红方案(每10股)", "派息(税前)(元)"),
    ])
    frame = pd.DataFrame([
        ("2025-06-20", "实施", "2025-07-03", 2),
        ("2026-05-07", "实施" if implemented else "预案", "2026-05-13", 1.689),
        ("2026-10-15", "实施" if implemented else "预案", "2026-10-21", 1.511),
        ("2026-10-19", "预案", None, 2),
    ], columns=headers)
    response = mocker.Mock(content=frame.to_html(index=False, table_id="sharebonus_1").encode("gb18030"))
    response.url = "https://vip.stock.finance.sina.com.cn/corp/go.php/vISSUE_ShareBonus/stockid/601398.phtml"
    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", return_value=response)
    as_of, close, source = AkShareAdapter._a_dividend_close("601398", day, day)
    result = a_share_dividend_yield("601398", as_of=as_of, close=close, close_source=source)
    if implemented:
        assert result.as_of == day and result.value == pytest.approx(0.32 / 7 * 100)
        assert result.basis == A_TTM_BASIS and result.source == "新浪分红明细／东方财富不复权收盘"
        context = AnalysisContext(
            symbol="601398", name="工商银行", collected_at=datetime(2026, 10, 21, 18, tzinfo=ZoneInfo("Asia/Shanghai")),
            valuation_data=ValuationData(symbol="601398", date=day, dividend_yield=result.value,
                                        dividend_yield_as_of=result.as_of, dividend_yield_basis=result.basis),
            price_data=[PriceData(symbol="601398", trade_date=day, open=7, high=7, low=7, close=7, volume=1)],
        )
        assert a_share_scoring_yield(context) == result.value
    else:
        assert result.value is None


def test_hk_f10_uses_latest_valid_report_period(mocker):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "result": {"data": [
                {"SECUCODE": "00700.HK", "REPORT_DATE": "2026-06-30", "DIVIDEND_RATE": 1.42},
                {"SECUCODE": "00700.HK", "REPORT_DATE": "2026-09-30", "DIVIDEND_RATE": 1.55},
            ]}}

    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", return_value=Response())
    result = hk_dividend_yield("00700")
    assert result.value == pytest.approx(1.55)
    assert result.as_of == date(2026, 9, 30)


def test_hk_f10_rejects_wrong_identity(mocker):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "result": {"data": [
                {"SECUCODE": "00005.HK", "REPORT_DATE": "2026-09-30", "DIVIDEND_RATE": 1.55},
            ]}}

    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", return_value=Response())
    result = hk_dividend_yield("00700")
    assert result.value is None
    assert "未提供" in result.reason


def test_us_tencent_quote_reads_field_52_with_identity_and_currency(mocker):
    fields = ["0"] * 53
    fields[2] = "AAPL.OQ"
    fields[30] = "2026-11-23 16:00:01"
    fields[35] = "USD"
    fields[52] = "0.31"

    class Response:
        content = ('v_usAAPL="' + "~".join(fields) + '";').encode("gbk")
        def raise_for_status(self):
            return None

    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", return_value=Response())
    result = us_dividend_yield("AAPL")
    assert result.value == pytest.approx(0.31)
    assert result.as_of == date(2026, 11, 23)
    assert "快照" in result.basis


def test_us_tencent_quote_rejects_wrong_currency(mocker):
    fields = ["0"] * 53
    fields[2] = "AAPL.OQ"
    fields[30] = "2026-11-23 16:00:01"
    fields[35] = "HKD"
    fields[52] = "0.31"

    class Response:
        content = ('v_usAAPL="' + "~".join(fields) + '";').encode("gbk")
        def raise_for_status(self):
            return None

    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", return_value=Response())
    result = us_dividend_yield("AAPL")
    assert result.value is None
    assert "暂不可用" in result.reason


@pytest.mark.parametrize(("amount", "expected"), [
    ("末期息5.3港元;", 5.3 / 349.4 * 100),
    ("末期息0.45美元;相当于3.522942港元;", None),
])
def test_hk_fallback_requires_implemented_hkd_cash_and_unadjusted_close(mocker, amount, expected):
    closed = datetime.now(ZoneInfo("Asia/Hong_Kong")).date() - timedelta(days=1)
    old, new, future = (closed + timedelta(days=offset) for offset in (-410, -140, 1))
    captured_url = "https://stock.finance.sina.com.cn/hkstock/dividends/700.html"
    page = f"""
    <title>腾讯控股(00700)_分红派息_新浪财经</title><table class="tab05">
    <tr><td>公布日期</td><td>派息内容</td><td>方式</td><td>除净日</td><td>派息日期</td></tr>
    <tr><td>{closed}</td><td>末期息9.9港元;</td><td>现金</td><td>{closed}</td><td>{future}</td></tr>
    <tr><td>{new}</td><td>{amount}</td><td>现金</td><td>{new}</td><td>{new}</td></tr>
    <tr><td>{old}</td><td>末期息4.5港元;</td><td>现金</td><td>{old}</td><td>{old}</td></tr>
    </table>"""
    response = mocker.Mock(url=captured_url, content=page.encode("gb18030"))
    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", side_effect=[requests.Timeout(), response])
    mocker.patch("stock_robot.data.providers.hk_alternatives.tencent_history", return_value=[[str(closed), "349", "349.4"]])
    result = hk_dividend_yield("00700")
    if expected is None:
        assert result.value is None
    else:
        assert result.value == pytest.approx(expected) and result.as_of == closed
        assert "已除净且派发" in result.basis and "不复权" in result.source


def test_us_fallback_calculates_indicated_yield_from_same_stock(mocker):
    now = datetime.now(ZoneInfo("America/New_York"))
    closed = now.date() - timedelta(days=1)
    while closed.weekday() >= 5:
        closed -= timedelta(days=1)
    mocker.patch("stock_robot.data.providers.us_stock.us_market_session", return_value="pre")
    mocker.patch("stock_robot.data.providers.us_stock.us_market_holidays", return_value=set())
    mocker.patch("stock_robot.data.processing.dividend_yield.requests.get", side_effect=requests.Timeout)

    def request(url, **kwargs):
        if url.endswith("/summary"):
            data = {"summaryData": {"AnnualizedDividend": {"value": "$3.92"}, "Yield": {"value": "0.86%"}}}
        else:
            data = {"marketStatus": "Closed", "primaryData": {
                "lastSalePrice": "$441.28", "lastTradeTimestamp": closed.strftime("%b %d, %Y")}}
        response = mocker.Mock()
        response.json.return_value = {"data": {"symbol": "MSFT", "assetClass": "STOCKS", **data}}
        return response

    mocker.patch("stock_robot.data.providers.us_nasdaq.get", side_effect=request)
    result = us_dividend_yield("MSFT")
    assert result.value == pytest.approx(3.92 / 441.28 * 100) and result.as_of == closed
    assert "Nasdaq" in result.source and "指示股息率" in result.basis
