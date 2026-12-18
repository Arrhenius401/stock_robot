from stock_robot.analysis.industry import IndustryAnalyzer
from stock_robot.data.schemas import (
    AnalysisContext,
    DataSufficiency,
    DimensionSufficiency,
    SufficiencyLevel,
)


def make_ctx(**kwargs) -> AnalysisContext:
    """构造充足度标记为 SUFFICIENT 的上下文，让分析器按自身数据逻辑判定状态"""
    ctx = AnalysisContext(**kwargs)
    ctx.sufficiency = DataSufficiency(
        price=DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT, sample_count=100, score_weight=1.0),
        financial=DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT, sample_count=4, score_weight=1.0),
        valuation=DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT, sample_count=100, score_weight=1.0),
        industry=DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT, sample_count=10, score_weight=1.0),
        sentiment=DimensionSufficiency(level=SufficiencyLevel.SUFFICIENT, sample_count=10, score_weight=1.0),
    )
    return ctx



class TestIndustryAnalyzer:
    def test_hk_fallback_is_partial_without_score(self):
        from stock_robot.data.providers.hk_hsics_peers import fallback_industry

        ctx = make_ctx(symbol="01234.HK", name="测试", market="hk",
                       industry_data=fallback_industry("01234.HK", {"f100": "软件服务"}))
        result = IndustryAnalyzer().analyze(ctx)
        assert result.status == "partial"
        assert result.score is None
        assert "东财行业（非恒生HSICS）" in result.summary
