from datetime import date

import pytest
from pydantic import ValidationError

from data.schemas import (
    DataCollectionRecord,
    FinancialData,
    PriceData,
    ValuationData,
)


class TestFinancialData:
    def test_missing_required_fields_raises_error(self):
        with pytest.raises(ValidationError):
            FinancialData(symbol="000001")  # pyright: ignore[reportCallIssue]

    def test_financial_data_allows_none_numeric_fields(self):
        fd = FinancialData(
            symbol="600350",
            fiscal_quarter=date(2025, 12, 31),
            revenue=None,
            net_profit=None,
            total_assets=None,
            total_equity=None,
            operating_cash_flow=None,
        )
        assert fd.revenue is None
        assert fd.net_profit is None
        assert fd.total_equity is None


class TestPriceData:
    def test_negative_price_raises_error(self):
        with pytest.raises(ValidationError):
            PriceData(
                symbol="000001",
                trade_date=date(2026, 7, 1),
                open=-12.50,
                high=12.80,
                low=12.30,
                close=12.65,
                volume=50_000_000,
            )


class TestValuationData:
    def test_optional_valuation_metrics(self):
        d = ValuationData(
            symbol="000001",
            date=date(2026, 7, 1),
            pe_ttm=None,
            pb=None,
            ps_ttm=None,
        )
        assert d.pe_ttm is None


def test_collection_record_result_state_roundtrip():
    record = DataCollectionRecord(result_state="partial", cache_state="degraded")
    restored = DataCollectionRecord.model_validate_json(record.model_dump_json())
    assert restored.result_state == "partial"
    assert restored.cache_state == "degraded"


def test_legacy_collection_record_without_result_state_is_unknown():
    record = DataCollectionRecord.model_validate_json(
        '{"source": "旧来源", "cache_state": "complete"}'
    )
    assert record.result_state == "unknown"
    assert record.cache_state == "complete"
