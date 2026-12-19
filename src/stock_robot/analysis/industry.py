"""行业分析模块 — 行业分类与同业对比"""
from typing import Any, Literal

from stock_robot.analysis.base import AnalysisModule
from stock_robot.analysis.industry_scoring import score_industry_comparison
from stock_robot.data.providers.hk_hsics_industry import (
    HsicsIndustryError,
    load_connect_symbols,
    load_hsics_members,
)
from stock_robot.data.schemas import AnalysisContext, AnalysisResult, SufficiencyLevel


class IndustryAnalyzer(AnalysisModule):
    @property
    def dimension(self) -> Literal["industry"]:
        return "industry"

    def _hk_unavailable(self, summary: str) -> AnalysisResult:
        return AnalysisResult(
            dimension=self.dimension, status="unavailable", summary=summary,
            metrics={}, score=None, score_detail="行业对比不计分",
        )

    def _analyze_hk(self, context: AnalysisContext) -> AnalysisResult:
        # 根据港股行业来源和港股通归类决定可用的比较范围。资料不完整时保留行业信息和核验状态。
        data = context.industry_data
        if data is not None and data.peer_scope == "东财行业（非恒生HSICS）":
            return AnalysisResult(dimension=self.dimension, status="partial", score=None,
                                  summary=f"东财行业（非恒生HSICS）：{data.industry}",
                                  metrics={"industry": data.industry, "peer_scope": data.peer_scope},
                                  score_detail="非港股通/未映射HSICS，不做同行对比")
        try:
            connect = load_connect_symbols()
            members = load_hsics_members()
        except (HsicsIndustryError, OSError):
            return self._hk_unavailable("港股通名单或恒生行业快照不可用")
        if not members:
            return self._hk_unavailable("恒生行业快照不可用")
        if context.symbol not in {code + ".HK" for code in connect}:
            return self._hk_unavailable("非港股通标的，不参与港股行业对比")
        member = members.get(context.symbol)
        if member is None or member.status != "mapped":
            return self._hk_unavailable("港股通标的，恒生行业待补齐")
        ind_data = context.industry_data
        if ind_data is None or not ind_data.industry:
            return self._hk_unavailable("恒生行业数据不可用")

        display_peers = ind_data.peers[:10]
        peer_total = len(ind_data.peers)
        metrics: dict[str, Any] = {
            "industry": ind_data.industry,
            "sector": ind_data.sector,
            "peers": display_peers,
            "peer_names": {
                symbol: name for symbol, name in ind_data.peer_names.items()
                if symbol in display_peers
            },
            "peer_total": peer_total,
            "peer_scope": ind_data.peer_scope,
            "peer_industry": ind_data.peer_industry,
            "classification_scheme": "恒生HSICS",
            "industry_source": "东财 F10 + 恒生每日成分 PDF",
            "industry_data_date": getattr(ind_data, "_data_date", ""),
            "industry_scheme_note": "分类口径：恒生HSICS二级（东财F10转载；HSCI PDF校验）",
            "target_pe": getattr(ind_data, "_target_pe", None),
            "target_pb": getattr(ind_data, "_target_pb", None),
        }
        if peer_total > 10:
            metrics["peer_display_note"] = f"仅展示前10家，统计基于全部{peer_total}家港股通同行"
        enriched = context.enriched_industry
        if enriched is not None:
            metrics.update({
                "peer_count": enriched.peer_count,
                "industry_median_pe": enriched.industry_median_pe,
                "industry_median_pb": enriched.industry_median_pb,
                "target_pe_premium": enriched.target_pe_premium,
                "target_pe_percentile": enriched.target_pe_percentile,
                "target_pb_percentile": enriched.target_pb_percentile,
                "peer_pe_sample": enriched.peer_pe_sample,
                "peer_pb_sample": enriched.peer_pb_sample,
                "top_peers": [peer.model_dump() for peer in enriched.top_peers],
            })
        comparison = getattr(enriched, "comparison", {}) if enriched is not None else {}
        if comparison:
            metrics["comparison"] = comparison
        if comparison and context.extra_analysis_enabled:
            metrics["comparison"] = comparison
            score, score_detail, score_basis = score_industry_comparison(comparison)
            metrics["industry_scoring"] = score_basis
            return AnalysisResult(
                dimension=self.dimension, status=self._comparison_status(comparison),
                summary=f"恒生二级：{ind_data.industry}（{ind_data.sector}）", metrics=metrics,
                score=score, score_detail=score_detail,
                industry_note="分类口径：恒生HSICS二级（东财F10转载；HSCI PDF校验）",
            )
        enough = (
            enriched is not None and enriched.peer_count >= 5
            and (enriched.industry_median_pe is not None
                 or enriched.industry_median_pb is not None)
        )
        status = self._comparison_status(comparison) if comparison else "ok" if enough else "partial"
        summary = (
            f"恒生二级：{ind_data.industry}（{ind_data.sector}）"
            if enough else f"恒生二级同行样本不足：{ind_data.industry}"
        )
        return AnalysisResult(
            dimension=self.dimension, status=status, summary=summary,
            metrics=metrics, score=None, score_detail="行业对比不计分",
            industry_note="分类口径：恒生HSICS二级（东财F10转载；HSCI PDF校验）",
        )

    @staticmethod
    def _comparison_status(comparison: dict[str, Any]) -> Literal["ok", "partial"]:
        """逐项保留可用事实；来源失败或任一指标不足均明确标为部分可用。"""
        sections = [comparison.get("valuation", {})]
        sections.extend(period for period in comparison.get("periods", {}).values() if not period.get("reference_only"))
        metrics = [metric for section in sections for metric in section.get("metrics", [])]
        complete = bool(metrics) and all(metric.get("status") == "ok" for metric in metrics)
        return "ok" if complete and not comparison.get("errors") else "partial"

    def analyze(self, context: AnalysisContext,
                config: dict[str, Any] | None = None) -> AnalysisResult:
        # 按市场选择行业展示和比较路径，再记录同业样本与指标口径。缺少行业数据时保留明确状态。
        from stock_robot.data.processing.hk_cny import cny_context

        context = cny_context(context)
        if context.market == "hk":
            return self._analyze_hk(context)
        ind_data = context.industry_data
        if ind_data is None:
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary="行业数据不可用", metrics={},
                                  score_detail="行业对比不计分")

        metrics: dict[str, Any] = {
            "industry": ind_data.industry,
            "sector": ind_data.sector,
            "peers": ind_data.peers,
            # 仅供报告展示层将代码渲染为“公司名（代码）”，不单独展示。
            "peer_names": ind_data.peer_names,
            "peer_scope": ind_data.peer_scope,
            "peer_industry": ind_data.peer_industry,
        }
        status = "ok" if ind_data.industry and ind_data.industry != "未知" else "partial"
        summary = f"所属行业: {ind_data.industry}" if status == "ok" else "行业分类数据有限"
        industry_note = ""
        if context.market == "us":
            summary = f"东财美股行业：{ind_data.industry}"
            if context.symbol.upper() in {"BRK.B", "BRK-B"}:
                summary += "；BRK.B 通用营业口径不适用，SEC 收入仅展示"
            industry_note = "分类口径：东财美股 F10 行业（BELONG_INDUSTRY），不是 GICS/申万分类；经营指标为 TTM 派生"
            metrics["industry_basis"] = industry_note

        enriched = context.enriched_industry
        comparison = getattr(enriched, "comparison", {}) if enriched is not None else {}
        if enriched is not None:
            metrics.update({
                "peer_count": enriched.peer_count,
                "industry_median_pe": enriched.industry_median_pe,
                "industry_median_pb": enriched.industry_median_pb,
                "target_pe_premium": enriched.target_pe_premium,
                "target_pe_percentile": enriched.target_pe_percentile,
                "target_pb_percentile": enriched.target_pb_percentile,
                "peer_pe_sample": enriched.peer_pe_sample,
                "peer_pb_sample": enriched.peer_pb_sample,
                "top_peers": [peer.model_dump() for peer in enriched.top_peers],
            })
        if comparison:
            metrics["comparison"] = comparison
        if comparison and context.extra_analysis_enabled:
            metrics["comparison"] = comparison
            score, score_detail, score_basis = score_industry_comparison(comparison)
            metrics["industry_scoring"] = score_basis
            return AnalysisResult(
                dimension=self.dimension, status=self._comparison_status(comparison),
                summary=summary, metrics=metrics, score=score, score_detail=score_detail, industry_note=industry_note,
            )

        if context.sufficiency and context.sufficiency.industry.level == SufficiencyLevel.INSUFFICIENT:
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary="行业数据不足", metrics=metrics, industry_note=industry_note,
                                  score=None, score_detail="行业对比不计分")

        return AnalysisResult(dimension=self.dimension, status=status, summary=summary,
                              metrics=metrics, score=None, score_detail="行业对比不计分", industry_note=industry_note)
