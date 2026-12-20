import json
from datetime import date
from pathlib import Path

import pytest

from stock_robot.data.providers.us_sec import parse_company_concept, single_quarters


def payload():
    return json.loads((Path(__file__).parents[2] / "resources/us_sec/brk-b-revenues-20261124.json").read_text(encoding="utf-8"))["payload"]


def test_parse_and_derive_single_quarters():
    facts = parse_company_concept(payload(), "RevenueFromContractWithCustomerExcludingAssessedTax")
    quarters = single_quarters(facts)
    q3 = next(item for item in quarters if item.end == date(2026, 9, 30))
    assert q3.value == pytest.approx(74322000000)
    assert q3.basis == "累计差额"
    assert q3.currency == "USD"


def test_sec_rejects_wrong_concept():
    data = payload()
    data["tag"] = "Revenues"
    with pytest.raises(ValueError, match="概念"):
        parse_company_concept(data, "RevenueFromContractWithCustomerExcludingAssessedTax")


def test_sec_direct_and_derived_quarters_must_agree():
    data = payload()
    for row in data["units"]["USD"]:
        if row.get("start") == "2026-07-01" and row.get("end") == "2026-09-30":
            row["val"] += 1000000000
    with pytest.raises(ValueError, match="冲突"):
        single_quarters(parse_company_concept(data, "RevenueFromContractWithCustomerExcludingAssessedTax"))


def test_failed_sec_refresh_keeps_success_with_stale_marker(mocker):
    from stock_robot.data.providers.us_sec import load_brk_revenue
    response = mocker.Mock()
    response.json.return_value = payload()
    mocker.patch("stock_robot.data.providers.us_sec.get", return_value=response)
    first = load_brk_revenue()
    mocker.patch("stock_robot.data.providers.us_sec.get", side_effect=ConnectionError("SEC失败"))
    stale = load_brk_revenue(refresh=True)
    assert stale[-1].value == first[-1].value and stale[-1].filed == first[-1].filed
    assert stale[-1].cache_stale


def test_companyfacts_fallback_preserves_usd_and_cash_flow_period(mocker, tmp_path):
    from stock_robot.core.config import Config
    from stock_robot.core.pipeline import Pipeline
    from stock_robot.core.registry import Registry
    from stock_robot.data.providers.akshare import AkShareAdapter

    def fact(start, end, amount, accession, filed):
        return {"start": start, "end": end, "val": amount, "form": "10-Q", "filed": filed, "accn": accession}

    first = "0000019617-26-000001"
    second = "0000019617-26-000002"
    end = "2026-09-30"
    filed = "2026-11-03"

    def usd(*rows):
        return {"units": {"USD": rows}}

    concepts = {
        "NetIncomeLoss": usd(fact("2026-07-01", end, 15305, second, filed)),
        "NetCashProvidedByUsedInOperatingActivities": usd(
            fact("2026-01-01", "2026-06-30", -237044, first, "2026-08-04"),
            fact("2026-01-01", end, -203883, second, filed),
        ),
        "Assets": usd(fact(None, end, 5091545, second, filed)),
        "StockholdersEquity": usd(fact(None, end, 372368, second, filed)),
        "RevenuesNetOfInterestExpense": usd(fact("2026-07-01", end, 50172, second, filed)),
    }
    response = mocker.Mock()
    response.json.return_value = {"cik": 19617, "facts": {"us-gaap": concepts}}
    mocker.patch("stock_robot.data.providers.us_stock.us_financials", side_effect=TimeoutError)
    request = mocker.patch("stock_robot.data.providers.us_sec.get", return_value=response)
    registry = Registry()
    registry.register_data_source(AkShareAdapter())
    pipeline = Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)
    first_result = pipeline.collect("JPM", "摩根大通", market="us", data_types=["financial"])
    assert first_result.financial_data
    row = first_result.financial_data[-1]
    assert row.report_currency == "USD" and row.fiscal_quarter == date(2026, 9, 30)
    assert row.operating_cash_flow == 33161 and row.cash_flow_period_start == date(2026, 7, 1)
    assert row.total_assets == 5091545 and row.parent_equity == 372368
    assert row.revenue is None and row.total_equity is None
    assert row.disclosed_on == date(2026, 11, 3)
    assert f"{second} 减 {first}" in row.field_sources["operating_cash_flow"]
    first_record = first_result.collection_records["financial"]
    assert first_record.source == "SEC XBRL" and first_record.result_state == "partial"
    cached = pipeline.collect("JPM", "摩根大通", market="us", data_types=["financial"])
    assert cached.collection_records["financial"].cache_status == "cache"
    assert cached.collection_records["financial"].collected_at == first_record.collected_at
    concepts["NetIncomeLoss"]["units"]["USD"][0]["val"] = 15500
    refreshed = pipeline.collect("JPM", "摩根大通", market="us", data_types=["financial"], refresh_cache=True)
    assert refreshed.financial_data and refreshed.financial_data[-1].net_profit == 15500
    assert refreshed.collection_records["financial"].cache_status == "live"
    assert request.call_count == 2
