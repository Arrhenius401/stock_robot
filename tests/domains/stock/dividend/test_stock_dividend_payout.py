"""分红支付率的完整性、股类覆盖与研究计算边界。"""

from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

from stock_robot.domains.stock.dividend.dividend_payout import evaluate_company

AS_OF = date(2026, 10, 14)
SOURCE = "https://example.com/implemented"


def company(profits=(100, 100, 100), dividends=(30, 30, 30)):
    return {
        "symbol": "600900", "name": "样本", "required_share_classes": ["A"],
        "profits": [{"year": year, "amount_yuan": str(profit), "currency": "CNY",
                     "scope": "company_ordinary", "source_url": SOURCE,
                     "disclosed_on": "2026-05-18"}
                    for year, profit in zip((2023, 2024, 2025), profits, strict=True)],
        "coverage": [{"year": year, "complete": True, "source_url": SOURCE,
                      "disclosed_on": "2026-07-20"} for year in (2023, 2024, 2025)],
        "events": [{"event_id": f"{year}-annual", "fiscal_year": year, "share_class": "A",
                    "amount_yuan": str(dividend), "currency": "CNY", "source_url": SOURCE,
                    "disclosed_on": f"{year + 1}-07-01", "paid_on": f"{year + 1}-07-19"}
                   for year, dividend in zip((2023, 2024, 2025), dividends, strict=True)],
    }


def assert_pending(record):
    result = evaluate_company(record, AS_OF)
    assert result["status"] == "pending_verification"
    assert result["meets_reference_condition"] is None
    assert result["reasons"]
    assert result["rule_enabled"] is False
    return result


def test_cypc_verified_actual_amounts_and_evidence():
    record = company(("27244616815.27", "32496172808.65", "34502809176.39"),
                     ("20063938527.12", "23073529306.19", "24468217716"))
    record["name"] = "长江电力"
    result = evaluate_company(record, AS_OF)
    assert result["status"] == "complete"
    assert result["annual"][0]["dividend_yuan"] == "20063938527.12"
    assert Decimal(result["annual_average"]).quantize(Decimal("0.0001")) == Decimal("0.7185")
    assert result["meets_reference_condition"] is True
    assert result["rule_enabled"] is False
    assert result["evidence"]["events"] == record["events"]


def test_minsheng_ordinary_share_profit_scope():
    record = company((31507000000, 27980000000, 27451000000),
                     (9457000000, 8406000000, 8274000000))
    record["required_share_classes"] = ["A", "H"]
    for event in record["events"]:
        event["share_class"] = "ALL"
    result = evaluate_company(record, AS_OF)
    assert Decimal(result["annual_average"]).quantize(Decimal("0.0001")) == Decimal("0.3007")
    assert result["meets_reference_condition"] is True
    record["profits"][0]["scope"] = "parent_total_including_preferred"
    assert_pending(record)


def test_annual_average_is_not_ratio_of_cumulative_amounts():
    result = evaluate_company(company((1, 100, 100), ("2.1", 50, 50)), AS_OF)
    assert Decimal(result["annual_average"]) > 1
    assert Decimal(result["cumulative_ratio"]) < 1
    assert result["meets_reference_condition"] is False


@pytest.mark.parametrize("dividends", [(0, 0, 0), (100, 100, 100), (20, 20, 100)])
def test_strict_zero_and_one_reference_boundaries(dividends):
    result = evaluate_company(company(dividends=dividends), AS_OF)
    assert result["status"] == "complete"
    assert result["meets_reference_condition"] is False


def test_multiple_events_and_exact_duplicate_do_not_double_count():
    record = company()
    extra = deepcopy(record["events"][0])
    extra.update(event_id="2023-interim", amount_yuan="10")
    record["events"].extend([extra, deepcopy(extra)])
    result = evaluate_company(record, AS_OF)
    assert result["annual"][0]["dividend_yuan"] == "40"
    assert len(result["evidence"]["events"]) == 4


def test_a_h_coverage_per_event_not_just_per_year():
    record = company()
    record["required_share_classes"] = ["A", "H"]
    assert_pending(record)
    for event in list(record["events"]):
        other = deepcopy(event)
        other.update(share_class="H", amount_yuan="5")
        record["events"].append(other)
    assert evaluate_company(record, AS_OF)["annual"][0]["dividend_yuan"] == "35"
    record["events"].pop()
    assert_pending(record)


def test_verified_complete_year_without_dividend_can_be_rejected():
    record = company()
    record["events"] = []
    result = evaluate_company(record, AS_OF)
    assert result["status"] == "complete"
    assert result["meets_reference_condition"] is False


def test_later_report_can_prove_earlier_paid_event():
    record = company()
    record["events"][0]["disclosed_on"] = "2026-05-18"
    assert evaluate_company(record, AS_OF)["status"] == "complete"
