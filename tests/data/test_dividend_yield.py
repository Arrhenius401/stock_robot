"""三市场个股股息率接口的身份、单位和失败边界。"""
from datetime import date

import pandas as pd
import pytest

from data.dividend_yield import (
    a_share_dividend_yield,
    hk_dividend_yield,
    us_dividend_yield,
)


def test_a_share_sums_cash_per_share_before_cutoff(mocker):
    frame = pd.DataFrame([
        {"方案进度": "实施分配", "现金分红-现金分红比例": cash, "除权除息日": day}
        for cash, day in [(50, "2025-05-02"), (2, "2025-12-01"), (3, "2026-05-02"), (20, "2026-07-02")]
    ])
    mocker.patch("data.dividend_yield.ak.stock_fhps_detail_em", return_value=frame)
    result = a_share_dividend_yield("600519", as_of=date(2026, 6, 1), close=25)
    assert result.value == pytest.approx(2.0)
    assert result.as_of == date(2026, 6, 1)


@pytest.mark.parametrize(("description", "expected"), [("10转3.00", 0.0), ("10转4.50股", 0.0), ("10送1派2", None)])
def test_a_share_empty_response_and_no_cash_are_zero(mocker, description, expected):
    fetch = mocker.patch("data.dividend_yield.ak.stock_fhps_detail_em", return_value=pd.DataFrame())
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
    mocker.patch("data.dividend_yield.ak.stock_fhps_detail_em", side_effect=TypeError("result is None"))
    response = mocker.Mock()
    response.json.return_value = {"code": code, "message": message, "result": None}
    mocker.patch("data.dividend_yield.requests.get", return_value=response)
    assert a_share_dividend_yield("688981", as_of=date(2026, 6, 1), close=25).value == expected


def test_hk_f10_uses_latest_valid_report_period(mocker):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "result": {"data": [
                {"SECUCODE": "00700.HK", "REPORT_DATE": "2026-06-30", "DIVIDEND_RATE": 1.42},
                {"SECUCODE": "00700.HK", "REPORT_DATE": "2026-09-30", "DIVIDEND_RATE": 1.55},
            ]}}

    mocker.patch("data.dividend_yield.requests.get", return_value=Response())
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

    mocker.patch("data.dividend_yield.requests.get", return_value=Response())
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

    mocker.patch("data.dividend_yield.requests.get", return_value=Response())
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

    mocker.patch("data.dividend_yield.requests.get", return_value=Response())
    result = us_dividend_yield("AAPL")
    assert result.value is None
    assert "暂不可用" in result.reason
