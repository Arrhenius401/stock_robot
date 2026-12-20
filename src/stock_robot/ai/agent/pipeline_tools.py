"""Pipeline 工具包装 — 将存量 Pipeline/IndexPipeline 包装为 ToolProtocol

不修改存量代码，仅通过包装器暴露为 Agent 可调用的统一工具。
Pipeline 一律由外部注入（bootstrap 组装），工具自身不构建管道，避免事件循环阻塞与重复组装。
"""
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

from stock_robot.ai.agent.tools import ToolResult

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 内部适配器 — 将 Pipeline.run(symbol, name, market) 包装为 targets 接口
# ---------------------------------------------------------------------------

@dataclass
class _PipelineAdapterResult:
    """统一的管道执行结果，供 pipeline_tools 使用"""
    reports: list = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class _TargetsRunner(Protocol):
    """run(targets=[...]) 风格的管道接口 — 存量 Pipeline 适配器与 IndexPipeline 均满足"""
    def run(self, targets: list[Any]) -> Any: ...


class _SnapshotProvider(Protocol):
    """提供指数估值快照的管道接口 — IndexPipeline 满足"""
    def get_snapshot(self, symbol: str) -> dict | None: ...


def _wrap_pipeline(pipeline) -> _TargetsRunner:
    """将真实 Pipeline 包装为支持 run(targets=[...]) → _PipelineAdapterResult 的适配器

    真实 Pipeline.run() 签名为 (symbol, name, market) → (results, commentary, ctx)，
    此适配器将其转换为统一的 targets 接口，与 mock 注入的测试接口一致。
    """
    class _Adapter:
        def run(self, targets):
            # 逐个运行标的流水线，并把成功结果和异常汇入同一个响应，便于批量调用方保留已完成的成果。
            result = _PipelineAdapterResult()
            for target in targets:
                try:
                    results, commentary, ctx = pipeline.run(
                        target.symbol, target.name, target.market
                    )
                    from types import SimpleNamespace

                    from stock_robot.report.commentary import (
                        CommentaryContext,
                        commentary_store,
                    )
                    from stock_robot.report.formatter import ReportFormatter
                    from stock_robot.report.payload import build_stock_payload
                    from stock_robot.report.scoring import build_report
                    from stock_robot.report.signal import load_signal_config

                    config = getattr(pipeline, "_config", None)
                    signal_config = load_signal_config(config) if config is not None else None
                    no_llm = not getattr(pipeline, "_llm_enabled", True)
                    registry = getattr(pipeline, "_registry", None)
                    provider = config.get("llm.provider", "openai") if config is not None else "openai"
                    llm_available = registry is not None and registry.get_llm_backend(provider) is not None
                    payload = build_stock_payload(
                        target.symbol, target.name, results, commentary, ctx,
                        no_llm=no_llm, signal_cfg=signal_config, llm_available=llm_available,
                    )
                    markdown = build_report(
                        target.symbol, target.name, results, commentary, ctx,
                        no_llm=no_llm, signal_cfg=signal_config,
                    )
                    saved = ReportFormatter.save(
                        markdown, target.symbol, category="stock", stock_payload=payload,
                    )
                    if payload["commentary_status"] == "failed":
                        payload["commentary_retry_id"] = commentary_store.remember(CommentaryContext(
                            target.symbol, target.name, results, commentary, ctx,
                            signal_config, output_path=saved,
                        ))
                    report = SimpleNamespace(**payload, payload=payload)
                    result.reports.append(report)
                except Exception as e:  # noqa: BLE001 — 单目标失败不影响批量结果
                    logger.error(f"分析 {target.symbol} 失败: {e}")
                    result.errors.append(f"{target.symbol}: {e}")
            return result

    return _Adapter()


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------

class AnalyzeStockTool:
    """单股全维度分析工具"""
    name = "analyze_stock"
    description = (
        "对单只 A 股、港股或美股进行全面分析，返回财务、技术面、估值、行业、舆情五个维度的分析报告。"
        "美股行业使用东财美股 F10 分类；额外分析模式可按有效数据评分，行业不足不生成信号，舆情本期未计分。"
        "适用于需要深入了解某只股票的完整画像时使用。"
        "参数: symbol(A 股 6 位代码、港股 5 位代码或美股字母代码，如 600519、00700.HK、AAPL)"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "A 股 6 位代码、港股 5 位代码或美股字母代码，如 000001、00700.HK、AAPL、MSFT、BRK.B"},
        },
        "required": ["symbol"],
    }
    tags = ["pipeline", "stock", "analysis"]
    source = "pipeline"

    def __init__(self, pipeline: _TargetsRunner | None = None):
        self._pipeline = pipeline

    async def execute(self, **kwargs) -> ToolResult:
        # 先按市场归一化股票代码，再调用分析流水线，将报告和工具可展示的摘要一起返回。
        symbol = str(kwargs.get("symbol", "")).strip()
        if not symbol:
            return ToolResult(status="error", error="股票代码不能为空",
                             metadata={"source": "pipeline"})

        if self._pipeline is None:
            return ToolResult(status="error", error="Pipeline 未注入，无法执行分析",
                             metadata={"source": "pipeline"})

        from stock_robot.core.symbols import normalize_symbol, symbol_market
        from stock_robot.data.schemas import AnalysisTarget

        try:
            normalized_symbol = normalize_symbol(symbol)
            target = AnalysisTarget(
                target_type="stock", symbol=normalized_symbol,
                name=normalized_symbol, market=symbol_market(normalized_symbol),
            )
            pipe_result = await asyncio.to_thread(
                self._pipeline.run, targets=[target]
            )
            errors = pipe_result.errors
            reports = pipe_result.reports

            if errors:
                return ToolResult(status="error", error="; ".join(errors),
                                 metadata={"source": "pipeline", "symbol": normalized_symbol})
            if not reports:
                return ToolResult(status="error",
                                 error=f"未能生成 {normalized_symbol} 的分析报告",
                                 metadata={"source": "pipeline", "symbol": normalized_symbol})

            report = reports[0]
            return ToolResult(
                status="success",
                data=getattr(report, "payload", None) or {
                    "code": report.code,
                    "name": report.name,
                    "overview": report.overview,
                    "comments": getattr(report, "comments", []),
                    "dimensions": getattr(report, "dimensions", {}),
                },
                metadata={"source": "pipeline", "symbol": normalized_symbol},
            )
        except Exception as e:  # noqa: BLE001 — 工具执行隔离，失败以 ToolResult 返回
            logger.error(f"analyze_stock 执行失败: {e}")
            return ToolResult(status="error", error=str(e),
                             metadata={"source": "pipeline", "symbol": symbol})


class AnalyzeIndexTool:
    """指数分析工具"""
    name = "analyze_index"
    description = (
        "分析指数，返回技术面、估值、资金面、宏观、舆情五个维度的判断。"
        "适用于判断大盘走势、板块强弱、市场情绪。"
        "参数: symbol(指数代码，如 000300 沪深300)"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "指数代码，如 000300（沪深300）、000905（中证500）"},
        },
        "required": ["symbol"],
    }
    tags = ["pipeline", "index", "analysis"]
    source = "pipeline"

    def __init__(self, index_pipeline: _TargetsRunner | None = None):
        self._pipeline = index_pipeline

    async def execute(self, **kwargs) -> ToolResult:
        # 先从指数目录解析标的，再构造指数分析目标。目录提供市场和指数类型，供下游选择分析口径。
        symbol = str(kwargs.get("symbol", "")).strip()
        if not symbol:
            return ToolResult(status="error", error="指数代码不能为空",
                             metadata={"source": "pipeline"})

        if self._pipeline is None:
            return ToolResult(status="error", error="IndexPipeline 未注入，无法执行分析",
                             metadata={"source": "pipeline"})

        from stock_robot.data.schemas import AnalysisTarget
        from stock_robot.data.storage.index_mapping import IndexMapping

        try:
            mapping = IndexMapping()
            entry = mapping.resolve(symbol)
            if entry is None or not entry.supported:
                return ToolResult(status="error", error=f"无法确定指数 {symbol} 的市场，请先选择已核验目录项",
                                  metadata={"source": "pipeline", "symbol": symbol})
            target = AnalysisTarget(
                target_type="index", symbol=entry.symbol, name=entry.name,
                market=entry.market, index_style=entry.index_style,
                return_type=(entry.return_type or "price") if entry is not None else "unknown",
            official_index_code=entry.price_symbol if entry.market == "hk" and entry.provider == "hsi" else None,
            )
            result = await asyncio.to_thread(self._pipeline.run, targets=[target])

            if result.errors:
                return ToolResult(status="error", error="; ".join(result.errors),
                                 metadata={"source": "pipeline", "symbol": symbol})
            if not result.reports:
                return ToolResult(status="error",
                                 error=f"未能生成指数 {symbol} 的分析报告",
                                 metadata={"source": "pipeline", "symbol": symbol})

            report = result.reports[0]
            from stock_robot.domains.index.archives import save_index_report
            save_index_report(report)
            return ToolResult(status="success", data=report.model_dump(mode="json"),
                              metadata={"source": "pipeline", "symbol": symbol})
        except Exception as e:  # noqa: BLE001 — 工具执行隔离，失败以 ToolResult 返回
            logger.error(f"analyze_index 执行失败: {e}")
            return ToolResult(status="error", error=str(e),
                             metadata={"source": "pipeline", "symbol": symbol})


class GetSnapshotTool:
    """指数估值快照工具 — 轻量查询，不走完整管道"""
    name = "get_snapshot"
    description = (
        "快速获取指数当前估值快照（PE、PE分位数），不执行完整分析。"
        "适用于快速估值判断或个股联动。"
        "参数: symbol(指数代码)"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "指数代码"},
        },
        "required": ["symbol"],
    }
    tags = ["pipeline", "index", "valuation", "quick"]
    source = "pipeline"

    def __init__(self, index_pipeline: _SnapshotProvider | None = None):
        self._pipeline = index_pipeline

    async def execute(self, **kwargs) -> ToolResult:
        # 校验标的和流水线可用性后读取行情快照，将失败转成工具可以返回的状态。
        symbol = str(kwargs.get("symbol", "")).strip()
        if not symbol:
            return ToolResult(status="error", error="指数代码不能为空",
                             metadata={"source": "pipeline"})

        if self._pipeline is None:
            return ToolResult(status="error", error="IndexPipeline 未注入，无法查询快照",
                             metadata={"source": "pipeline"})

        try:
            data = await asyncio.to_thread(self._pipeline.get_snapshot, symbol)
            if data is None:
                return ToolResult(
                    status="error",
                    error=f"无法获取指数 {symbol} 的估值快照，可能该指数不支持估值查询",
                    metadata={"source": "pipeline", "symbol": symbol},
                )
            return ToolResult(status="success", data=data,
                             metadata={"source": "pipeline", "symbol": symbol})
        except Exception as e:  # noqa: BLE001 — 工具执行隔离，失败以 ToolResult 返回
            logger.error(f"get_snapshot 执行失败: {e}")
            return ToolResult(status="error", error=str(e),
                             metadata={"source": "pipeline", "symbol": symbol})


class ScreenStocksTool:
    """股票筛选工具"""
    name = "screen_stocks"
    description = (
        "按行业筛选 A 股标的。参数: industry(行业名称，如 新能源、医药、银行)"
    )
    parameters = {
        "type": "object",
        "properties": {
            "industry": {"type": "string", "description": "行业名称"},
        },
        "required": ["industry"],
    }
    tags = ["pipeline", "stock", "screening"]
    source = "pipeline"

    async def execute(self, **kwargs) -> ToolResult:
        # 把行业查询交给数据层，再将结果或失败原因统一包装为工具响应。
        industry = str(kwargs.get("industry", "")).strip()
        if not industry:
            return ToolResult(status="error", error="行业名称不能为空",
                             metadata={"source": "pipeline"})

        try:
            from stock_robot.data.processing.industry_classifier import (
                IndustryClassifier,
            )
            classifier = IndustryClassifier()

            matching = [
                {
                    "symbol": entry.symbol,
                    "sw_level1": entry.sw_level1 or "",
                    "sw_level2": entry.sw_level2 or "",
                    "style_category": entry.style_category,
                }
                for entry in classifier.get_stocks_by_industry(industry)
            ]

            if not matching:
                return ToolResult(
                    status="error",
                    error=f"未找到行业「{industry}」对应的标的。请确认行业名称正确。",
                    metadata={"source": "pipeline", "industry": industry},
                )

            return ToolResult(
                status="success",
                data={"stocks": matching, "industry": industry, "count": len(matching)},
                metadata={"source": "pipeline", "industry": industry},
            )
        except FileNotFoundError:
            return ToolResult(
                status="error",
                error="行业映射数据文件未找到，无法完成筛选",
                metadata={"source": "pipeline", "industry": industry},
            )
        except Exception as e:  # noqa: BLE001 — 工具执行隔离，失败以 ToolResult 返回
            logger.error(f"screen_stocks 执行失败: {e}")
            return ToolResult(status="error", error=str(e),
                             metadata={"source": "pipeline"})
