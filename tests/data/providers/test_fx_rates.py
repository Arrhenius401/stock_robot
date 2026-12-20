"""合成日频样本验证日期、平均值和失败边界，不依赖在线汇率。"""
from datetime import date

import pytest
from requests.exceptions import SSLError

from stock_robot.data.providers import fx_rates
from stock_robot.data.providers.fx_rates import _request_ecb


def test_ecb_fallback_uses_matching_days_and_keeps_provenance(mocker):
    mocker.patch("stock_robot.data.providers.fx_rates._request_ecb", side_effect=_request_ecb)
    mocker.patch("stock_robot.data.providers.fx_rates._request", side_effect=ValueError("模拟 Frankfurter 不可用"))
    response = mocker.Mock(text=(
        "FREQ,CURRENCY,CURRENCY_DENOM,TIME_PERIOD,OBS_VALUE\n"
        "D,HKD,EUR,2025-01-02,8\nD,CNY,EUR,2025-01-02,7.2\n"
        "D,HKD,EUR,2025-01-03,8\nD,CNY,EUR,2025-01-03,7.6\n"
        "D,CNY,EUR,2025-01-04,8.9\n"
    ))
    mocker.patch("stock_robot.data.providers.fx_rates.collection_get", return_value=response)
    spot = fx_rates.rate_on("HKD", day=date(2025, 1, 5))
    period = fx_rates.average_rate("HKD", date(2025, 1, 1), date(2025, 1, 5))
    assert spot.rate == pytest.approx(0.95) and spot.dates == (date(2025, 1, 3),)
    assert period.rate == pytest.approx(0.925) and period.dates == (date(2025, 1, 2), date(2025, 1, 3))
    assert spot.source == period.source == fx_rates.ECB_SOURCE


def test_single_day_and_success_cache(mocker):
    currency, rate = ("HKD", 0.9)
    request = mocker.patch("stock_robot.data.providers.fx_rates._request", return_value={
        "amount": 1.0, "base": currency, "date": "2025-01-03", "rates": {"CNY": rate}})
    result = fx_rates.rate_on(currency, day=date(2025, 1, 3))
    assert result.rate == rate and result.dates == (date(2025, 1, 3),)
    assert result.source == "ECB reference rates via Frankfurter"
    assert fx_rates.rate_on(currency, day=date(2025, 1, 3)) == result
    request.assert_called_once()


def test_average_uses_only_actual_dates_in_period(mocker):
    mocker.patch("stock_robot.data.providers.fx_rates._request", return_value={"amount": 1.0, "base": "HKD", "rates": {
        "2025-01-02": {"CNY": 0.8}, "2025-01-03": {"CNY": 1.0}, "2024-12-31": {"CNY": 9}}})
    result = fx_rates.average_rate("HKD", date(2025, 1, 1), date(2025, 1, 5))
    assert result.rate == pytest.approx(0.9)
    assert result.dates == (date(2025, 1, 2), date(2025, 1, 3))


def test_weekend_keeps_actual_reference_date(mocker):
    mocker.patch("stock_robot.data.providers.fx_rates._request", return_value={
        "amount": 1.0, "base": "HKD", "date": "2025-01-03", "rates": {"CNY": 0.9}})
    result = fx_rates.rate_on("HKD", day=date(2025, 1, 5))
    assert result.dates == (date(2025, 1, 3),)
    assert "2025-01-03" in result.note() and "2025-01-05" not in result.note()


@pytest.mark.parametrize("payload", [{}, {"amount": 1.0, "base": "HKD", "rates": {}},
    {"amount": 1.0, "base": "USD", "date": "2025-01-03", "rates": {"CNY": 7.0}},
    {"amount": 1.0, "base": "HKD", "date": "2025-01-06", "rates": {"CNY": 0.9}}])
def test_no_data_or_wrong_pair_or_future_date(mocker, payload):
    mocker.patch("stock_robot.data.providers.fx_rates._request", return_value=payload)
    result = fx_rates.rate_on("HKD", day=date(2025, 1, 5))
    assert result.rate is None and result.reason
    assert "汇率未核实" in result.note()


def test_network_failure_keeps_technical_details_in_logs(mocker, caplog):
    mocker.patch.object(fx_rates, "_load", side_effect=SSLError("握手中断"))
    day = date(2025, 1, 3)
    for result in (fx_rates.rate_on("HKD", day=day), fx_rates.average_rate("USD", day, day)):
        assert result.rate is None
        assert result.reason == "汇率数据获取失败"
    assert "握手中断" in caplog.text


def test_partial_period_coverage_is_rejected(mocker):
    mocker.patch("stock_robot.data.providers.fx_rates._request", return_value={"amount": 1.0, "base": "USD", "rates": {
        "2025-01-20": {"CNY": 7.0}}})
    result = fx_rates.average_rate("USD", date(2025, 1, 1), date(2025, 1, 31))
    assert result.rate is None and "覆盖" in result.reason


def test_internal_gap_does_not_become_period_average(mocker):
    mocker.patch("stock_robot.data.providers.fx_rates._request", return_value={"amount": 1.0, "base": "USD", "rates": {
        "2025-01-02": {"CNY": 7.0}, "2025-12-31": {"CNY": 6.0}}})
    result = fx_rates.average_rate("USD", date(2025, 1, 1), date(2025, 12, 31))
    assert result.rate is None and "覆盖" in result.reason


def test_cny_passthrough_needs_no_source():
    assert fx_rates.rate_on("CNY", day=date(2025, 1, 5)).rate == 1
    assert fx_rates.average_rate("CNY", date(2025, 1, 1), date(2025, 1, 5)).rate == 1
