"""管道端到端集成测试"""


class TestPipelineIntegration:
    def test_pipeline_all_dimensions(self):
        """完整五维度分析（不含 LLM 调用）"""
        from stock_robot.analysis.financial import FinancialAnalyzer
        from stock_robot.analysis.industry import IndustryAnalyzer
        from stock_robot.analysis.sentiment import SentimentAnalyzer
        from stock_robot.analysis.technical import TechnicalAnalyzer
        from stock_robot.analysis.valuation import ValuationAnalyzer
        from stock_robot.core.config import Config
        from stock_robot.core.pipeline import Pipeline
        from stock_robot.core.registry import Registry
        from stock_robot.data.providers.akshare import AkShareAdapter

        reg = Registry()
        reg.register_data_source(AkShareAdapter())
        reg.register_analysis_module(FinancialAnalyzer())
        reg.register_analysis_module(TechnicalAnalyzer())
        reg.register_analysis_module(ValuationAnalyzer())
        reg.register_analysis_module(IndustryAnalyzer())
        reg.register_analysis_module(SentimentAnalyzer())

        config = Config()
        pipeline = Pipeline(registry=reg, config=config, llm_enabled=False)

        results, _, ctx = pipeline.run("000001", "平安银行")

        assert len(results) == 5
        dimensions = {r.dimension for r in results}
        assert dimensions == {"financial", "technical", "valuation", "industry", "sentiment"}
        assert ctx.sufficiency is not None
        assert ctx.sufficiency.price is not None
