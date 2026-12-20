"""IndexPipeline — 指数分析管道编排"""
import logging
from dataclasses import dataclass, field

from stock_robot.core.pipeline import ProgressCallback
from stock_robot.core.registry import Registry
from stock_robot.data.collection_state import make_record
from stock_robot.data.freshness import price_issue
from stock_robot.data.processing.global_index import (
    GLOBAL_INDEX_MARKETS,
    GLOBAL_STUDY_SYMBOLS,
    market_now,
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


def _current_context(ctx: IndexAnalysisContext) -> IndexAnalysisContext:
    """让技术、对比和解读共享同一时效边界。旧值只在覆盖说明中保留。"""
    now = market_now()
    current = ctx.model_copy(update={"collection_records": dict(ctx.collection_records),
                                     "risk_flags": list(ctx.risk_flags)})
    for kind, attr, label in (("index_price", "price_data", "指数"),
                               ("benchmark", "benchmark_prices", "基准"),
                               ("etf", "etf_prices", "ETF")):
        rows = getattr(ctx, attr)
        last = max(rows, key=lambda row: row.trade_date, default=None)
        if last is None:
            continue
        previous = ctx.collection_records.get(kind)
        issue = price_issue(last.trade_date, ctx.target.market, now)
        if not issue and not (previous and previous.cache_status == "stale"):
            continue
        note = f"{label}历史参考：{last.trade_date} 收盘 {last.close:g}，共 {len(rows)} 条，不参与当前分析"
        reason = "；".join(dict.fromkeys(filter(None, (previous.error_message if previous else "", issue, note))))
        current.collection_records[kind] = make_record(
            previous.source if previous else last._data_source or "指数行情", "partial", diagnostic=previous,
            cache_status=previous.cache_status if previous else "unknown",
            collected_at=previous.collected_at if previous else None,
            error_kind=previous.error_kind if previous and previous.error_kind else "source_delayed",
            error_message=reason)
        setattr(current, attr, [])
        if kind != "index_price":
            current.risk_flags.append(reason)
    for kind, attr in (("index_valuation", "valuation_data"), ("index_macro", "macro"),
                        ("index_capital_flow", "capital_flow"), ("index_sentiment", "news_items")):
        previous = ctx.collection_records.get(kind)
        if previous and previous.cache_status == "stale":
            fact = getattr(ctx, attr)
            day = getattr(fact, "date", None) or getattr(fact, "fetch_date", None) or previous.collected_at
            if day:
                current.collection_records[kind] = previous.model_copy(update={
                    "error_message": f"{previous.error_message}；历史参考日期 {day}，不参与当前分析"})
            setattr(current, attr, [] if kind == "index_sentiment" else None)
    return current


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
                # 无行情时先评估独立采集的估值、宏观或专项事实，再决定是否有报告可交付。
                price_error = ""
                if target.market == "hk" and not ctx.price_data:
                    price_error = "未取得港股指数行情，请重试或选择其他指数"
                elif target.index_style == "strategy" and len(ctx.price_data) < 2:
                    price_error = "策略指数真实行情不足，官方及独立回退源未取得可分析序列"
                    ctx = ctx.model_copy(update={"price_data": []})
                elif not ctx.price_data:
                    entry = IndexMapping().lookup(target.symbol) if target.market == "us" else None
                    if target.market in GLOBAL_INDEX_MARKETS or (entry and entry.provider == "nasdaq"):
                        record = ctx.collection_records.get("index_price")
                        detail = f"（{record.error_message}）" if record and record.error_message else ""
                        price_error = f"未取得{target.name}已收盘日线，请重试{detail}"

                ctx = _current_context(ctx)
                if not ctx.price_data:
                    ctx.risk_flags.append("行情受限，缺少有效近期点位，不计算技术指标、区间表现或指数对比")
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
                if price_error and report.data_quality.get("status") == "unavailable":
                    raise ValueError(price_error)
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
        elif len(reports) >= 2 and any(not ctx.price_data for ctx in contexts):
            errors.append("有指数缺少有效当前行情，未生成对比")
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
            ctx = _current_context(self._collector.collect(target))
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
