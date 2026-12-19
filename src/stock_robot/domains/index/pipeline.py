"""IndexPipeline — 指数分析管道编排"""
import logging
from dataclasses import dataclass, field

from stock_robot.core.pipeline import ProgressCallback
from stock_robot.core.registry import Registry
from stock_robot.data.processing.global_index import (
    GLOBAL_INDEX_MARKETS,
    GLOBAL_STUDY_SYMBOLS,
)
from stock_robot.data.schemas import (
    AnalysisResult,
    AnalysisTarget,
    IndexAnalysisContext,
    IndexReport,
)
from stock_robot.data.storage.index_mapping import IndexMapping
from stock_robot.domains.index.build_compare import (
    CompareTable,
    IndexCompareReportBuilder,
)
from stock_robot.domains.index.build_single import IndexReportBuilder
from stock_robot.domains.index.collector import IndexDataCollector
from stock_robot.domains.index.enricher import IndexValuationEnricher

logger = logging.getLogger(__name__)

INDEX_DIMENSION_LABELS = {
    "index_technical": "技术面分析",
    "index_valuation": "估值分析",
    "index_capital_flow": "资金面分析",
    "index_macro": "宏观分析",
    "index_sentiment": "舆情分析",
    "index_strategy": "策略专项分析",
    "index_performance": "风险收益分析",
}

# dimension → 适用的 index_style
INDEX_DIMENSION_STYLES = {
    "index_technical": ("broad", "sector", "overseas", "strategy"),
    "index_valuation": ("broad", "sector", "overseas", "strategy"),
    "index_capital_flow": ("broad", "sector"),
    "index_macro": ("broad", "overseas"),
    "index_sentiment": ("broad", "sector", "overseas"),
    "index_strategy": ("strategy",),
    "index_performance": ("broad", "sector", "overseas", "strategy"),
}


@dataclass
class IndexPipelineResult:
    reports: list[IndexReport] = field(default_factory=list)
    compare: CompareTable | None = None
    errors: list[str] = field(default_factory=list)


class IndexPipeline:
    def __init__(self, registry: Registry | None = None, config=None, llm=None, llm_enabled: bool | None = None):
        if registry is None:
            registry = Registry()
        self._config = config
        from stock_robot.analysis.mode import extra_analysis_enabled

        self._extra_analysis_enabled = extra_analysis_enabled(config)
        self._llm = llm
        self._llm_enabled = bool(config.get("llm.enabled", True)) if config is not None and llm_enabled is None else bool(llm_enabled)
        self._registry = registry
        self._llm_enabled = self._llm_enabled and self._extra_analysis_enabled
        self._collector = IndexDataCollector(registry)
        self._enricher = IndexValuationEnricher()
        self._report_builder = IndexReportBuilder()
        self._compare_builder = IndexCompareReportBuilder()
        self._analysis_modules = self._init_analysis_modules()

    def _init_analysis_modules(self) -> list:
        from stock_robot.domains.index.analysis.capital_flow import CapitalFlowAnalyzer
        from stock_robot.domains.index.analysis.macro import MacroAnalyzer
        from stock_robot.domains.index.analysis.performance import (
            IndexPerformanceAnalyzer,
        )
        from stock_robot.domains.index.analysis.sentiment import IndexSentimentAnalyzer
        from stock_robot.domains.index.analysis.strategy import IndexStrategyAnalyzer
        from stock_robot.domains.index.analysis.technical import IndexTechnicalAnalyzer
        from stock_robot.domains.index.analysis.valuation import IndexValuationAnalyzer

        return [
            IndexTechnicalAnalyzer(),
            IndexValuationAnalyzer(),
            CapitalFlowAnalyzer(),
            MacroAnalyzer(),
            IndexSentimentAnalyzer(),
            IndexStrategyAnalyzer(),
            IndexPerformanceAnalyzer(),
        ]

    def run(self, targets: list[AnalysisTarget],
            on_progress: ProgressCallback = None, *, refresh_cache: bool = False) -> IndexPipelineResult:
        # 逐个构造指数报告并汇总错误，多目标齐备时再按适用规则生成对比结果。
        reports: list[IndexReport] = []
        contexts: list[IndexAnalysisContext] = []
        errors: list[str] = []

        for target in targets:
            try:
                ctx = self._collector.collect(target, on_progress=on_progress, refresh_cache=True) if refresh_cache else self._collector.collect(target, on_progress=on_progress)
                ctx.extra_analysis_enabled = self._extra_analysis_enabled
                if target.market == "hk" and not ctx.price_data:
                    raise ValueError("未取得港股指数行情，请重试或选择其他指数")
                if target.index_style == "strategy" and len(ctx.price_data) < 2:
                    raise ValueError("策略指数真实行情不足，官方及独立回退源未取得可分析序列")

                if not ctx.price_data:
                    entry = IndexMapping().lookup(target.symbol) if target.market == "us" else None
                    if target.market in GLOBAL_INDEX_MARKETS or (entry and entry.provider == "nasdaq"):
                        record = ctx.collection_records.get("index_price")
                        detail = f"（{record.error_message}）" if record and record.error_message else ""
                        raise ValueError(f"未取得{target.name}已收盘日线，请重试{detail}")

                # 按市场和指数类别过滤适用的分析模块
                applicable_modules = [
                    m for m in self._analysis_modules
                    if (target.market == "hk" and m.dimension != "index_strategy")
                    or (target.market in GLOBAL_INDEX_MARKETS and m.dimension in {"index_technical", "index_performance", "index_macro", "index_valuation", "index_sentiment"})
                    or (target.market not in {"hk", *GLOBAL_INDEX_MARKETS}
                        and target.index_style in INDEX_DIMENSION_STYLES.get(m.dimension, ()))
                ]
                if not applicable_modules:
                    logger.warning(f"指数 {target.symbol} 的 index_style={target.index_style} "
                                   "无适用分析模块")
                total = len(applicable_modules)

                results: list[AnalysisResult] = []
                for i, module in enumerate(applicable_modules):
                    try:
                        result = module.analyze(ctx)
                        results.append(result)
                    except Exception as e:  # noqa: BLE001 — 单模块失败不影响其他维度
                        logger.error(f"分析模块 {module.dimension} 失败: {e}")
                        results.append(AnalysisResult(
                            dimension=module.dimension, status="unavailable",
                            summary=f"分析模块异常: {e}", metrics={}
                        ))
                    if on_progress:
                        on_progress("analyze", i + 1, total,
                                   INDEX_DIMENSION_LABELS.get(module.dimension) or module.dimension)

                if not self._extra_analysis_enabled:
                    from stock_robot.analysis.mode import objective_results

                    results = objective_results(results)
                report = self._report_builder.build(ctx, results)
                from stock_robot.domains.index.commentary import apply_commentary
                if self._extra_analysis_enabled:
                    apply_commentary(report, ctx, results, self._llm, self._llm_enabled)
                reports.append(report)
                contexts.append(ctx)

            except Exception as e:  # noqa: BLE001 — 单指数失败不影响批量结果
                logger.error(f"指数 {target.symbol} 分析失败: {e}")
                errors.append(f"{target.symbol}: {e}")

        compare = None
        six_market_study = len(targets) == len(GLOBAL_STUDY_SYMBOLS) and {target.symbol for target in targets} == GLOBAL_STUDY_SYMBOLS
        if six_market_study and len(reports) != len(targets):
            errors.append("六市场对比缺少部分指数行情")
        elif len(reports) >= 2:
            compare = self._compare_builder.build(contexts, reports)
            if six_market_study and compare is not None and not compare.rows:
                errors.append(compare.valuation_cutoff)
                compare = None

        return IndexPipelineResult(reports=reports, compare=compare, errors=errors)

    def get_snapshot(self, symbol: str) -> dict | None:
        """轻量快照接口 — 仅供个股联动使用，不跑完整指数管道"""
        try:
            entry = IndexMapping().resolve(symbol)
            if entry is None or entry.market not in ("a-shares", "hk", "us"):
                logger.warning("指数快照市场未核验：%s", symbol)
                return None
            target = AnalysisTarget(
                target_type="index", symbol=entry.symbol, name=entry.name,
                market=entry.market, index_style=entry.index_style,
                return_type=entry.return_type or "price",
                official_index_code=entry.price_symbol if entry.market == "hk" and entry.provider == "hsi" else None,
            )
            ctx = self._collector.collect(target)
            if ctx.valuation_data is None:
                return None
            val = ctx.valuation_data
            return {
                "symbol": symbol,
                "pe_ttm": val.pe_ttm,
                "pe_percentile": val.pe_percentile,
                "valuation_valid": val.valuation_valid,
            }
        except Exception as e:  # noqa: BLE001 — 快照为辅助数据，失败返回 None
            logger.warning(f"获取指数快照失败 {symbol}: {e}")
            return None
