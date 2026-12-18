"""指数充实器测试"""
from datetime import datetime, timedelta

from stock_robot.data.schemas import (
    AnalysisTarget,
    IndexAnalysisContext,
    IndexValuationData,
)
from stock_robot.domains.index.enricher import (
    IndexValuationEnricher,
    compute_percentile,
    tag_valuation,
)


class TestComputePercentile:
    def test_percentile_empty(self):
        assert compute_percentile(50, []) is None

    def test_percentile_single(self):
        assert compute_percentile(50, [50]) == 50.0


class TestTagValuation:
    def test_overvalued(self):
        assert tag_valuation(85) == "overvalued"

    def test_invalid_none(self):
        assert tag_valuation(None) == "invalid"


class TestIndexValuationEnricher:
    def test_enrich_does_not_infer_percentiles_from_undated_values(self):
        target = AnalysisTarget(
            target_type="index", symbol="000300",
            name="沪深300", market="a-shares", index_style="broad"
        )
        ctx = IndexAnalysisContext(target=target)
        ctx.valuation_data = IndexValuationData(
            symbol="000300", date=datetime.now().astimezone().astimezone().date(),
            pe_ttm=12.5, pb=1.4,
        )
        daily = []
        base = datetime.now().astimezone().astimezone().date() - timedelta(days=1200)
        for i in range(1000):
            daily.append(base + timedelta(days=i))

        enricher = IndexValuationEnricher()
        daily_pe = [10.0 + (i % 10) for i in range(1000)]
        result = enricher.enrich(ctx, daily_pe_values=daily_pe, daily_pb_values=[])

        val = result.valuation_data
        assert val is not None
        assert val.pe_percentile is None
