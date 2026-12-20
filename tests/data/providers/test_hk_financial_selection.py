"""港股财务整包选择、主备来源隔离和缓存往返。"""

import json
from datetime import date

import pytest

from stock_robot.data.providers.akshare import AkShareAdapter
from stock_robot.data.schemas import FinancialData

PERIOD = date(2026, 6, 30)
EARLIER = date(2025, 6, 30)


def income_rows(period, revenue, profit):
    common = {
        "SECUCODE": "00700.HK", "SECURITY_CODE": "00700",
        "REPORT_DATE": period.isoformat(), "START_DATE": f"{period.year}-01-01",
        "CURRENCY": "人民币",
    }
    return [
        {**common, "STD_ITEM_CODE": "004001001", "AMOUNT": revenue},
        {**common, "STD_ITEM_CODE": "004025002", "AMOUNT": profit},
        {**common, "STD_ITEM_CODE": "004027002", "AMOUNT": 1.0},
        {**common, "STD_ITEM_CODE": "004007999", "AMOUNT": revenue * 0.5},
        {**common, "STD_ITEM_CODE": "004001999", "AMOUNT": revenue},
    ]


def balance_rows(period, assets, equity):
    common = {
        "SECUCODE": "00700.HK", "SECURITY_CODE": "00700",
        "REPORT_DATE": period.isoformat(), "START_DATE": f"{period.year}-01-01",
    }
    return [
        {**common, "STD_ITEM_CODE": "004009999", "AMOUNT": assets},
        {**common, "STD_ITEM_CODE": "004036999", "AMOUNT": equity},
        {**common, "STD_ITEM_CODE": "004030999", "AMOUNT": equity},
    ]


def cash_rows(period, amount):
    common = {
        "SECUCODE": "00700.HK", "SECURITY_CODE": "00700",
        "REPORT_DATE": period.isoformat(), "START_DATE": f"{period.year}-01-01",
    }
    return [{**common, "STD_ITEM_CODE": "003999", "AMOUNT": amount}]


def directory_rows():
    return [
        {
            "SECUCODE": "00700.HK", "SECURITY_CODE": "00700",
            "REPORT_DATE": period.isoformat(), "START_DATE": f"{period.year}-01-01",
            "CURRENCY": "人民币", "ACCOUNT_STANDARD": "国际会计准则",
        }
        for period in (EARLIER, PERIOD)
    ]


def install(mocker, *, cash=True):
    income = income_rows(EARLIER, 90, 9) + income_rows(PERIOD, 100, 10)
    balance = balance_rows(EARLIER, 450, 270) + balance_rows(PERIOD, 500, 300)
    cash_values = cash_rows(EARLIER, 18) + cash_rows(PERIOD, 20) if cash else []
    statement = mocker.patch(
        "stock_robot.data.providers.akshare.financial_statement",
        side_effect=[income, balance, cash_values],
    )
    directory = mocker.patch(
        "stock_robot.data.providers.akshare.financial_report_directory",
        return_value=directory_rows(),
    )
    return statement, directory


def test_hk_financial_uses_single_source_and_marks_complete(mocker):
    statement, directory = install(mocker)
    alternate = mocker.patch("stock_robot.data.providers.hk_ths_financial.get")
    rows = AkShareAdapter().fetch("00700.HK", market="hk", data_type="financial")
    latest = max(rows, key=lambda row: row.fiscal_quarter)
    assert len(rows) == 2
    assert latest.revenue == 100
    assert latest.financial_source == "东方财富港股财报"
    assert latest.financial_selection_status == "complete"
    assert latest.financial_selection_note == "完整来源包"
    assert statement.call_count == 3
    directory.assert_called_once()
    alternate.assert_not_called()


def test_missing_cash_flow_keeps_values_but_marks_partial(mocker):
    install(mocker, cash=False)
    latest = max(
        AkShareAdapter().fetch("00700.HK", market="hk", data_type="financial"),
        key=lambda row: row.fiscal_quarter,
    )
    assert latest.operating_cash_flow is None
    assert latest.financial_selection_status == "partial"
    assert "未能提供完整财务包" in latest.financial_selection_note


def test_hk_provenance_survives_cache_roundtrip(mocker):
    install(mocker)
    row = max(
        AkShareAdapter().fetch("00700.HK", market="hk", data_type="financial"),
        key=lambda item: item.fiscal_quarter,
    )
    restored = FinancialData.model_validate(row.model_dump())
    assert restored.financial_source == row.financial_source
    assert restored.financial_selection_status == "complete"
    assert restored.financial_selection_note == "完整来源包"


def test_old_hk_cache_without_provenance_stays_unknown():
    restored = FinancialData.model_validate({
        "symbol": "00700.HK", "fiscal_quarter": "2026-06-30", "revenue": 1.0,
    })
    assert restored.financial_selection_status == "unknown"
    assert restored.financial_source == ""
    assert restored.financial_selection_note == ""


def alternate_page(mocker, *, code="0700", currency="人民币", unit="元", profit_unit=None, wrong_latest=False):
    """仿同花顺港股 F10 表头，现金流故意缺一期，验证按日期而非列号合并。"""
    def section(name, fields):
        days = ["2026-06-30", "2025-12-31", "2025-06-30"]
        if name == "cash":
            days.pop(1)
        values = [("报表年结日", "", "12-31"), ("原始货币", "", currency), *fields]
        data = {"title": ["时间\\科目", *[[label, scale] for label, scale, _ in values]],
                "report": [days, *[[value] * len(days) for _, _, value in values]]}
        if wrong_latest and name == "debt":
            data["report"][2][0] = "美元"
        return f'<p id="{name}">{json.dumps(data)}</p>'

    html = (
        f"<title>示例(HK{code}) 财务分析_F10_同花顺金融服务网</title>"
        + section("keyindex", [("营业收入", unit, 115), ("归母净利润", unit, -12)])
        + section("benefit", [("*营业收入", unit, 115), ("*归属于母公司股东利润", profit_unit or unit, -12),
                              ("基本每股收益", unit, -0.1)])
        + section("debt", [("*资产合计", unit, 200), ("*权益合计", unit, 150)])
        + section("cash", [("*经营活动现金流量净额", unit, 32), ("资本开支", unit, 99)])
    )
    mocker.patch("stock_robot.data.providers.hk_ths_financial.get").return_value.content = html.encode("gbk")


def test_hk_primary_timeout_uses_independent_package_in_original_currency(mocker, verified_fx):
    from stock_robot.data.processing.hk_cny import financial_cny

    mocker.patch("stock_robot.data.providers.akshare.financial_statement", side_effect=TimeoutError)
    alternate_page(mocker, code="0005", currency="美元", unit="美元")
    result = AkShareAdapter().fetch_result("00005.HK", market="hk", data_type="financial")
    assert result.record and result.record.source == "同花顺港股财报"
    assert result.record.error_kind == "timeout" and result.record.collected_at
    assert len(result.rows) == 3 and result.rows[1].operating_cash_flow is None
    latest = result.rows[-1]
    assert latest.report_currency == "USD"
    assert financial_cny(latest)[1]["amount_currency_override"] is None
    assert latest.net_profit == -12 and latest.operating_cash_flow == 32
    assert latest.capital_expenditure is None and latest.free_cash_flow is None


def test_hk_directory_gap_selects_one_package_without_mixing_fields(mocker):
    _, directory = install(mocker)
    missing = {**directory_rows()[0], "REPORT_DATE": "2025-12-31"}
    directory.return_value = [*directory_rows(), missing]
    alternate_page(mocker)
    rows = AkShareAdapter().fetch("00700.HK", market="hk", data_type="financial")
    assert {row.fiscal_quarter for row in rows} == {EARLIER, date(2025, 12, 31), PERIOD}
    assert {row.financial_source for row in rows} == {"同花顺港股财报"}
    assert all(row.revenue == 115 and row.common_equity is None for row in rows)


@pytest.mark.parametrize("bad", [
    {"code": "1448"}, {"currency": "美元", "unit": "美元"}, {"profit_unit": "万元"}, {"wrong_latest": True},
])
def test_hk_wrong_identity_currency_or_unit_keeps_partial_primary(mocker, bad):
    install(mocker, cash=False)
    alternate_page(mocker, **bad)
    result = AkShareAdapter().fetch_result("00700.HK", market="hk", data_type="financial")
    latest = result.rows[-1]
    assert latest.financial_source == "东方财富港股财报" and latest.revenue == 100
    assert latest.operating_cash_flow is None and latest.financial_selection_status == "partial"
    assert result.record and "同花顺" in result.record.error_message
