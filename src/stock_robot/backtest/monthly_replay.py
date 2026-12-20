"""以可追溯的月末分析上下文离线回放三维报告信号。"""
import json
from datetime import date, datetime, time
from typing import Literal, Self, cast
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    model_validator,
)

from stock_robot.analysis.config_loader import ConfigLoader
from stock_robot.analysis.financial import FinancialAnalyzer
from stock_robot.analysis.stock_model import load_stock_scoring_config
from stock_robot.analysis.technical import TechnicalAnalyzer
from stock_robot.analysis.valuation import ValuationAnalyzer
from stock_robot.backtest.models import BacktestRequest
from stock_robot.backtest.monthly import MonthlyDay, simulate_monthly
from stock_robot.backtest.runner import BacktestRunner
from stock_robot.data.schemas import AnalysisContext
from stock_robot.report.scoring import (
    A_SHARE_SCORING_METHOD,
    A_SHARE_WEIGHTS,
    assess_report_signal,
)
from stock_robot.report.signal import Signal, SignalConfig

SHANGHAI = ZoneInfo("Asia/Shanghai")
RULE_VERSION = A_SHARE_SCORING_METHOD


class ReviewSnapshot(BaseModel):
    """已重建的月末事实。可用时间是三维输入中最晚的披露或可用时间。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    day: date
    available_at: AwareDatetime
    source: str = Field(min_length=1)
    context: AnalysisContext

    @model_validator(mode="after")
    def validate_cutoff(self) -> Self:
        cutoff = datetime.combine(self.day, time(15), tzinfo=SHANGHAI)
        if self.available_at > cutoff:
            raise ValueError("月末快照包含收盘后才可用的数据")
        if any(row.trade_date > self.day or row.symbol != self.context.symbol
               for row in self.context.price_data or []):
            raise ValueError("月末快照有未来行情或行情标的不一致")
        if any(row.fiscal_quarter > self.day for row in self.context.financial_data or []):
            raise ValueError("月末快照包含未来财务期")
        valuation = self.context.valuation_data
        if valuation and valuation.dividend_yield_as_of and valuation.dividend_yield_as_of > self.day:
            raise ValueError("月末快照包含未来股息率")
        return self


class MonthlyReplayInput(BaseModel):
    """调用方提供完整交易日及开盘可成交方向，停牌日也保留在日历。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal[1] = 1
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    benchmark: str = Field(min_length=1)
    days: list[MonthlyDay] = Field(min_length=1)
    snapshots: list[ReviewSnapshot] = Field(default_factory=list)
    initial_cash: PositiveFloat = 100000
    entry_weight: float = Field(default=0.7, gt=0, le=1)
    costs: dict[str, float]

    @model_validator(mode="after")
    def validate_reviews(self) -> Self:
        days = [row.day for row in self.days]
        if days != sorted(set(days)):
            raise ValueError("交易日应唯一且按日期升序排列")
        last_by_month = {(day.year, day.month): day for day in days}
        reviews = {row.day for row in self.days if row.review}
        if reviews - set(last_by_month.values()):
            raise ValueError("复核日应为该交易月的最后一个交易日")
        completed_months = set(last_by_month.values()) - {days[-1]}
        if completed_months - reviews:
            raise ValueError("缺少已结束月份的月末复核标记")
        snapshot_days = [snapshot.day for snapshot in self.snapshots]
        if len(set(snapshot_days)) != len(snapshot_days) or set(snapshot_days) - reviews:
            raise ValueError("快照日期须唯一且对应月末复核日期")
        if any(s.context.symbol != self.symbol or s.context.market != "a-shares" for s in self.snapshots):
            raise ValueError("快照必须与回放的 A 股标的一致")
        return self


def replay_monthly(data: MonthlyReplayInput, signal_cfg: SignalConfig) -> dict:
    """用报告的分析模块重算三维分数，导出月度评估与订单流水。"""
    loader = ConfigLoader()
    modules = (FinancialAnalyzer(), TechnicalAnalyzer(), ValuationAnalyzer())
    snapshots = {snapshot.day: snapshot for snapshot in data.snapshots}
    signals: dict[date, Signal | None] = {}
    reviews = []
    models = {}
    for row in data.days:
        if not row.review:
            continue
        snapshot = snapshots.get(row.day)
        if snapshot is None:
            reviews.append({"day": row.day.isoformat(), "signal": None, "reason": "缺少时点快照"})
            continue
        ctx = snapshot.context.model_copy()
        config = load_stock_scoring_config(ctx, loader)
        results = [module.analyze(ctx, config) for module in modules]
        summary, quality, signal = assess_report_signal(ctx, results, signal_cfg)
        model = quality.pop("quant_model", None)
        fingerprint = model["fingerprint"] if model else None
        if fingerprint is not None:
            models[fingerprint] = model
        level = cast(Signal, signal["level"]) if signal else None
        signals[row.day] = level
        reviews.append({
            "day": row.day.isoformat(), "signal": level, "model_fingerprint": fingerprint,
            "reason": quality["signal_unavailable_reason"],
            "available_at": snapshot.available_at.isoformat(), "source": snapshot.source,
            "final_score": summary.final_score, "score_rows": summary.score_rows,
            "data_quality": quality,
            "dimensions": [result.model_dump(mode="json") for result in results],
        })
    equity, trades, events = simulate_monthly(data.days, signals, data.initial_cash, data.entry_weight, data.costs)
    request = BacktestRequest(symbol=data.symbol, start_date=data.days[0].day, end_date=data.days[-1].day,
                              strategy_id=RULE_VERSION, benchmark_id=data.benchmark, initial_cash=data.initial_cash)
    metrics, warnings = BacktestRunner._compute_metrics(equity, trades, request)
    if not any(signals.values()):
        warnings.append("没有有效的月末报告信号")
    if len(snapshots) < len(reviews):
        warnings.append(f"缺少 {len(reviews) - len(snapshots)} 个时点快照")
    equity_json = equity.reset_index().to_json(orient="records", date_format="iso")
    trades_json = trades.to_json(orient="records", date_format="iso")
    assert equity_json is not None and trades_json is not None
    return {
        "rules": RULE_VERSION, "request": request.model_dump(mode="json"),
        "thresholds": signal_cfg.thresholds, "weights": A_SHARE_WEIGHTS,
        "entry_weight": data.entry_weight, "costs": data.costs, "metrics": metrics, "warnings": warnings,
        "models": models, "reviews": reviews, "events": events,
        "equity": json.loads(equity_json),
        "trades": json.loads(trades_json),
    }
