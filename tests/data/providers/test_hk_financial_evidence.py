from datetime import date

import pytest
from requests.exceptions import ChunkedEncodingError

from stock_robot.data.schemas import FinancialData


def hk_row(**overrides):
    row = FinancialData(
        symbol="00700.HK", fiscal_quarter=date(2026, 9, 30),
        period_start=date(2026, 1, 1), period_basis="cumulative",
        reporting_basis="东方财富港股财报-报告期-国际会计准则",
        report_currency="HKD", amount_currency_verified=True,
        revenue=1000, net_profit=200, operating_cash_flow=300,
        cash_flow_basis="reported", cash_flow_period_start=date(2026, 1, 1),
        field_precision={"revenue": "source_native", "net_profit": "source_native",
                         "operating_cash_flow": "source_native"},
        field_sources={"revenue": "东方财富港股财报", "net_profit": "东方财富港股财报",
                       "operating_cash_flow": "东方财富港股财报"},
        field_positions={
            "revenue": {"definition": "revenue", "unit": "currency", "currency": "HKD",
                        "start": "2026-01-01", "basis": "cumulative", "scope": "consolidated",
                        "accounting": "国际会计准则", "revision": "当前源快照", "calculation": "reported"},
            "net_profit": {"definition": "parent_net_profit", "unit": "currency", "currency": "HKD",
                           "start": "2026-01-01", "basis": "cumulative", "scope": "consolidated",
                           "accounting": "国际会计准则", "revision": "当前源快照", "calculation": "reported"},
            "operating_cash_flow": {"definition": "operating_cash_flow", "unit": "currency",
                                    "currency": "HKD", "start": "2026-01-01", "basis": "cumulative",
                                    "scope": "consolidated", "accounting": "国际会计准则",
                                    "revision": "当前源快照", "calculation": "reported"},
        },
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def test_hk_positions_make_cashflow_compatible():
    from stock_robot.analysis.financial_scoring import cashflow_compatible

    assert cashflow_compatible(hk_row())


def test_hk_net_margin_is_derived_with_basis():
    row = hk_row(net_margin=0.2, net_margin_basis="计算值：净利润÷营业收入（报告期口径）")
    assert row.net_margin == 0.2
    assert "计算值" in row.net_margin_basis


def test_hk_capex_requires_both_annual_components():
    from stock_robot.data.providers.akshare import _hk_capex
    assert _hk_capex({'005005': -100, '005007': 50}) == 150
    assert _hk_capex({'005005': 100}) is None
    assert _hk_capex({'005007': 50}) is None
    assert _hk_capex({'005005': 0, '005007': 0}) == 0


@pytest.mark.parametrize("variant", ["valid", "wrong_stock", "wrong_period", "mixed_currency"])
def test_original_filing_cash_flow_requires_its_own_evidence(monkeypatch, variant):
    from types import SimpleNamespace

    from stock_robot.data.providers import hk_financial_filings
    from stock_robot.data.providers.hk_cashflow_filings import parse_cash_flows

    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self, **_kwargs):
            return self.text

    code = "3333" if variant == "wrong_stock" else "2222"
    header = "CONSOLIDATED STATEMENT OF CASH FLOWS\nFOR THE YEAR ENDED DECEMBER 31, 2024\n"
    years = "2023  2022" if variant == "wrong_period" else "2024  2023"
    mixed = "HK$’000  HK$’000" if variant == "mixed_currency" else "RMB’000  RMB’000"
    pages = [
        Page(f"Stock code: {code}"),
        Page(f"{header}{years}\nRMB’000  RMB’000\nOPERATING ACTIVITIES\n"
             "Net cash from operating activities  500  400"),
        Page(f"{header}{years}\n{mixed}\nINVESTING ACTIVITIES\n"
             "Purchase of property and equipment  (50)  (45)\n"
             "Prepayments and purchase of computer software  (12)  —"),
    ]
    monkeypatch.setattr(hk_financial_filings, "PdfReader", lambda _: SimpleNamespace(pages=pages))
    if variant != "valid":
        with pytest.raises(ValueError):
            parse_cash_flows(b"", "02222.HK", date(2024, 12, 31))
        return
    current, prior = parse_cash_flows(b"", "02222.HK", date(2024, 12, 31))
    assert (current.capital_expenditure, prior.capital_expenditure) == (62000, 45000)
    assert current.pages == [2, 3]


def test_original_filing_uses_its_own_currency_period_and_operating_cash_flow(monkeypatch, tmp_path):
    from datetime import datetime

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.collection_runtime import CollectionRuntime
    from stock_robot.data.processing.financial_ttm import financial_ttm
    from stock_robot.data.processing.hk_cny import financial_cny
    from stock_robot.data.providers import hk_cashflow_filings as filings
    from stock_robot.data.providers.akshare import AkShareAdapter
    from stock_robot.data.providers.hk_news import HK_TZ

    symbol = "02222.HK"
    year = date(2024, 12, 31)
    url = "https://www1.hkexnews.hk/listedco/listconews/sehk/2025/0422/sample.pdf"
    values = {
        date(2024, 6, 30): (200, 20),
        year: (500, 62),
        date(2025, 6, 30): (300, 30),
    }
    primary = [FinancialData(symbol=symbol, fiscal_quarter=end, report_currency="HKD",
                             net_profit=7, operating_cash_flow=999) for end in values]
    monkeypatch.setattr(AkShareAdapter, "_fetch_hk_eastmoney_financial",
                        lambda *_: [row.model_copy(deep=True) for row in primary])
    def candidates(_symbol, end, _as_of, **_kwargs):
        month = 4 if end == year else 9
        return [{"url": url, "published_at": datetime(2025, month, 22, tzinfo=HK_TZ)}]

    monkeypatch.setattr(filings, "filing_candidates", candidates)
    monkeypatch.setattr(filings, "download_pdf", lambda _url: b"%PDF-sample")

    def parse(_raw, _symbol, end):
        dates = [end, date(2024, 6, 30)] if end == date(2025, 6, 30) else [end]
        return [filings.CashFlow(start=date(day.year, 1, 1), end=day, currency="CNY", scale=1,
                                 operating_cash_flow=values[day][0], capital_expenditure=values[day][1],
                                 pages=[5]) for day in dates]

    monkeypatch.setattr(filings, "parse_cash_flows", parse)
    cache = CacheManager(tmp_path / "cache.db")
    with CollectionRuntime() as runtime, runtime.scope(cache=cache):
        result = AkShareAdapter().fetch_result(symbol, market="hk", data_type="financial")
        monkeypatch.setattr(filings, "download_pdf", lambda _: pytest.fail("已核验快照应直接复用"))
        cached = AkShareAdapter().fetch_result(symbol, market="hk", data_type="financial")
    assert result.record and result.record.result_state == "complete"
    assert cached.record and cached.record.cache_status == "cache"
    assert all(row.operating_cash_flow == 999 for row in result.rows)
    converted = [financial_cny(row)[0] for row in cached.rows]
    assert financial_ttm(converted, "capital_expenditure", "hk", require_precision=True) == 72
    assert financial_ttm(converted, "free_cash_flow", "hk", require_precision=True) == 528
    assert converted[-1].field_positions["free_cash_flow"]["source_url"] == url


@pytest.fixture
def cashflow_reports(monkeypatch, tmp_path):
    """按语言和财期区分原件，复用实际的按期快照校验与发布逻辑。"""
    from datetime import datetime

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.providers import hk_cashflow_filings as filings

    cache = CacheManager(tmp_path / "cashflow.db")
    interim, annual, prior = date(2025, 6, 30), date(2024, 12, 31), date(2024, 6, 30)
    queries = []

    def candidates(_symbol, end, _as_of, *, language):
        queries.append((end, language))
        url = f"https://www1.hkexnews.hk/listedco/listconews/sehk/{end}-{language}.pdf"
        return [{"url": url, "published_at": datetime(2025, 9, 20, tzinfo=filings.HK_TZ)}]

    def parse(_raw, _symbol, end):
        dates = [end, prior] if end == interim else [end]
        return [filings.CashFlow(start=date(day.year, 1, 1), end=day, currency="CNY", scale=1,
                                 operating_cash_flow=100, capital_expenditure=12, pages=[5]) for day in dates]

    monkeypatch.setattr(filings, "filing_candidates", candidates)
    monkeypatch.setattr(filings, "parse_cash_flows", parse)
    return filings, cache, [interim, annual, prior], queries


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionResetError, ChunkedEncodingError])
def test_hk_cashflow_retry_follows_both_primary_attempts_and_reuses_candidate(
    monkeypatch, cashflow_reports, failure,
):
    filings, cache, periods, queries = cashflow_reports
    calls = []

    def download(url):
        calls.append(url)
        if str(periods[0]) in url and calls.count(url) == 1:
            raise failure()
        return b"%PDF-sample"

    monkeypatch.setattr(filings, "download_pdf", download)
    result = filings.collect_cash_flows(cache, "01448.HK", periods)
    assert result.record.result_state == "complete" and not result.errors
    assert set(result.value) == set(periods) and result.value[periods[2]][1].period == periods[0]
    assert len(calls) == 3 and calls[0] != calls[1] and str(periods[0]) in calls[-1]
    assert len(queries) == 2
    again = filings.collect_cash_flows(cache, "01448.HK", periods)
    assert again.record.cache_status == "cache" and len(calls) == 3


def test_hk_cashflow_query_timeout_retries_without_using_download_slot(mocker, cashflow_reports):
    import requests

    filings, cache, periods, _ = cashflow_reports
    original = filings.filing_candidates
    doc = original("01448.HK", periods[1], None, language="EN")
    query = mocker.patch.object(filings, "filing_candidates", side_effect=[requests.Timeout(), doc])
    download = mocker.patch.object(filings, "download_pdf", return_value=b"%PDF-sample")
    result = filings.collect_cash_flows(cache, "01448.HK", periods[1:2])
    assert result.record.result_state == "complete" and query.call_count == 2
    download.assert_called_once()


def test_hk_cashflow_refresh_failures_keep_old_snapshot_and_three_download_limit(mocker, cashflow_reports):
    import requests

    filings, cache, periods, _ = cashflow_reports
    download = mocker.patch.object(filings, "download_pdf", return_value=b"%PDF-sample")
    first = filings.collect_cash_flows(cache, "01448.HK", periods)
    mocker.patch.object(filings, "refresh_requested", return_value=True)
    download.reset_mock()
    download.side_effect = requests.ConnectionError()
    restored = filings.collect_cash_flows(cache, "01448.HK", periods)
    assert download.call_count == 3 and restored.value == first.value
    assert restored.record.cache_status == "stale" and restored.record.result_state == "partial"
    assert restored.record.collected_at == first.record.collected_at
    assert len(restored.errors) == 2


def test_hk_cashflow_outer_deadline_prevents_retry(mocker, cashflow_reports):
    from stock_robot.data import collection_runtime

    filings, cache, periods, _ = cashflow_reports
    clock = mocker.Mock(return_value=1.0)
    mocker.patch.object(collection_runtime, "time", monotonic=clock)

    def timeout(_url):
        clock.return_value = 3.0
        raise TimeoutError

    download = mocker.patch.object(filings, "download_pdf", side_effect=timeout)
    with collection_runtime.request_deadline(2.0):
        result = filings.collect_cash_flows(cache, "01448.HK", periods[:1])
    assert result.record.result_state == "failed" and "超时" in result.record.error_message
    download.assert_called_once()
