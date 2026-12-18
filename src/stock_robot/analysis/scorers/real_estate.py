"""房地产计分器 — 有息负债口径"""
from stock_robot.analysis.scorers.general import GeneralScorer
from stock_robot.data.schemas import AnalysisContext


class RealEstateScorer(GeneralScorer):
    def score_financial(self, ctx: AnalysisContext) -> tuple[float | None, str, list[str]]:
        score, detail, flags = super().score_financial(ctx)
        if not self.config["financial"]["debt_ratio"]["enabled"]:
            detail = f"{self._industry_note()} {detail}"
        return score, detail, flags

    def _industry_note(self) -> str:
        if not self.config["financial"]["debt_ratio"]["enabled"]:
            return "有息负债仅供展示，专项数据暂未接入。"
        return ("房地产行业采用有息负债口径评估偿债风险，"
                "不直接使用通用总资产负债率一刀切评判。")
