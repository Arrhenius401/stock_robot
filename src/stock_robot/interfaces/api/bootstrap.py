"""Agent 核心组装 — CLI chat 与 API 共用的依赖装配"""
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from stock_robot.ai.agent.pipeline_tools import (
    AnalyzeIndexTool,
    AnalyzeStockTool,
    GetSnapshotTool,
    ScreenStocksTool,
    _wrap_pipeline,
)
from stock_robot.ai.agent.tools import ToolRegistry
from stock_robot.ai.llm.base import LLMBackend
from stock_robot.core.registry import Registry

if TYPE_CHECKING:
    from stock_robot.core.pipeline import Pipeline
    from stock_robot.domains.index.pipeline import IndexPipeline

logger = logging.getLogger(__name__)


@dataclass
class AgentCore:
    """Agent 运行所需的核心依赖集合"""
    registry: ToolRegistry
    pipeline: "Pipeline"          # 真实 Pipeline（run(symbol, name, market) 接口）
    index_pipeline: "IndexPipeline"
    llm: LLMBackend | None = None
    model: object | None = None   # LangChain 聊天模型（agent 层 tool calling / 闲聊）


def build_llm(config, strict: bool = False) -> LLMBackend | None:
    """按配置构建 LLM 后端；默认在初始化失败时降级为 None。"""
    provider = config.get("llm.provider", "openai")
    api_key = config.get("llm.api_key", "")
    base_url = config.get("llm.base_url", "") or None
    retry_times = config.get("llm.retry_times", 2)
    timeout = config.get("llm.timeout_seconds", 60)

    if not api_key:
        return None
    try:
        if provider == "openai":
            from stock_robot.ai.llm.openai import OpenAIAdapter
            return OpenAIAdapter(
                api_key=api_key,
                model=config.get("llm.model", "gpt-4o"),
                temperature=config.get("llm.temperature", 0.3),
                max_tokens=config.get("llm.max_tokens"),
                base_url=base_url,
                timeout=timeout,
                retry_times=retry_times,
            )
        elif provider == "claude":
            from stock_robot.ai.llm.claude import ClaudeAdapter
            return ClaudeAdapter(
                api_key=api_key,
                model=config.get("llm.model", "claude-sonnet-4-6"),
                temperature=config.get("llm.temperature", 0.3),
                max_tokens=config.get("llm.max_tokens"),
                base_url=base_url,
                timeout=timeout,
                retry_times=retry_times,
            )
        else:
            logger.warning("未知 LLM provider: %s，LLM 不可用", provider)
    except Exception:  # noqa: BLE001 — LLM SDK 初始化边界无法穷举异常类型
        logger.warning("LLM 后端初始化失败，LLM 不可用")
        if strict:
            raise RuntimeError("LLM 后端初始化失败") from None
    return None


def build_analysis_registry() -> Registry:
    """为分析管道注册默认数据源和分析模块。"""
    from stock_robot.analysis.financial import FinancialAnalyzer
    from stock_robot.analysis.industry import IndustryAnalyzer
    from stock_robot.analysis.sentiment import SentimentAnalyzer
    from stock_robot.analysis.technical import TechnicalAnalyzer
    from stock_robot.analysis.valuation import ValuationAnalyzer
    from stock_robot.data.providers.akshare import AkShareAdapter
    from stock_robot.data.providers.hk_hsics_peers import HKIndustryAdapter

    reg = Registry()
    reg.register_data_source(AkShareAdapter())
    reg.register_data_source(HKIndustryAdapter())
    reg.register_analysis_module(FinancialAnalyzer())
    reg.register_analysis_module(TechnicalAnalyzer())
    reg.register_analysis_module(ValuationAnalyzer())
    reg.register_analysis_module(IndustryAnalyzer())
    reg.register_analysis_module(SentimentAnalyzer())
    return reg


def build_agent_core(
    config=None,
    llm_enabled: bool | None = None,
    strict_llm: bool = False,
) -> AgentCore:
    """组装 Agent 完整依赖：Pipeline、工具注册表、LLM

    Pipeline/IndexPipeline 各构建一次并注入工具，消除每次工具调用重建的开销。
    """
    from stock_robot.core.config import Config
    from stock_robot.core.pipeline import Pipeline
    from stock_robot.data.collection_runtime import CollectionRuntime
    from stock_robot.domains.index.pipeline import IndexPipeline

    config = config or Config()
    llm = build_llm(config, strict=strict_llm)

    reg = build_analysis_registry()
    if llm is not None:
        reg.register_llm_backend(llm, provider=config.get("llm.provider", "openai"))

    if llm_enabled is None:
        llm_enabled = config.get("llm.enabled", True)
    pipeline = Pipeline(registry=reg, config=config,
                        llm_enabled=llm_enabled and llm is not None, runtime=CollectionRuntime())
    index_pipeline = IndexPipeline(registry=reg, config=config, llm=llm, llm_enabled=llm_enabled)

    registry = ToolRegistry()
    registry.register(AnalyzeStockTool(pipeline=_wrap_pipeline(pipeline)))
    registry.register(AnalyzeIndexTool(index_pipeline=index_pipeline))
    from stock_robot.domains.gold.service import GoldService
    from stock_robot.domains.gold.tool import AnalyzeGoldTool

    registry.register(AnalyzeGoldTool(GoldService(config=config, llm=llm)))
    registry.register(GetSnapshotTool(index_pipeline=index_pipeline))
    registry.register(ScreenStocksTool())

    # RAG 工具（ChromaDB 不可用则静默跳过，与 CLI 原行为一致）
    try:
        from stock_robot.ai.agent.rag_tools import RAGListSourcesTool, RAGSearchTool
        from stock_robot.ai.rag.engine import RAGEngine

        rag_engine = RAGEngine()
        registry.register(RAGSearchTool(engine=rag_engine))
        registry.register(RAGListSourcesTool(engine=rag_engine))
        logger.info("RAG 工具已注册 (embedding=%s)", rag_engine.embedding_name)
    except Exception as e:  # noqa: BLE001 — RAG 不可用时降级为无 RAG 工具
        logger.warning("RAG 工具不可用，跳过注册: %s", e)

    from stock_robot.ai.agent.model_factory import create_chat_model

    return AgentCore(registry=registry, pipeline=pipeline,
                     index_pipeline=index_pipeline, llm=llm,
                     model=create_chat_model(config))
