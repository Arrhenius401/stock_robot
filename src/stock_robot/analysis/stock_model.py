"""A 股三维模型定义及实际生效配置的可追溯标识。"""
import hashlib
import json
from copy import deepcopy
from typing import Any

from stock_robot.analysis.config_loader import ConfigLoader
from stock_robot.data.processing.dividend_yield import A_TTM_BASIS
from stock_robot.data.schemas import AnalysisContext

A_SHARE_SCORING_METHOD = "a-share-three-dimension-v4"
A_SHARE_WEIGHTS = {"financial": 0.30, "technical": 0.20, "valuation": 0.25}
DIVIDEND_FULL_YIELD = 5.0
DIVIDEND_MAX_SCORE = 2


def load_stock_scoring_config(ctx: AnalysisContext, loader: ConfigLoader) -> dict:
    """由报告管道和回测共同解析模板，并保存实际交给分析器的配置。"""
    config = loader.load_for_context(ctx)
    if ctx.market == "a-shares":
        ctx.stock_scoring_config = deepcopy(config)
    return config


def stock_model_identity(ctx: AnalysisContext, thresholds: dict | None) -> dict[str, Any] | None:
    config = ctx.stock_scoring_config
    if ctx.market != "a-shares" or config is None or not ctx.extra_analysis_enabled:
        return None
    definition = {
        "version": A_SHARE_SCORING_METHOD,
        "weights": dict(A_SHARE_WEIGHTS),
        "thresholds": dict(thresholds) if thresholds is not None else None,
        "missing_policy": "有效维度按原相对权重归一，信号使用三维数据质量门槛",
        "short_valuation_history": {"minimum_points": 120, "ipo_days": 365, "ipo_fraction": 0.5, "mature_fraction": 0},
        "annual_roe_not_applicable": {"verified_item_score": 0, "preserve_weight": True},
        "negative_valuation": {"verified_item_score": 0, "preserve_weight": True, "negative_pb_cap": "watch"},
        "dividend": {"full_yield_pct": DIVIDEND_FULL_YIELD, "max_score": DIVIDEND_MAX_SCORE,
                     "basis": A_TTM_BASIS},
        "template": deepcopy(config),
    }
    canonical = json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {**definition, "fingerprint": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}
