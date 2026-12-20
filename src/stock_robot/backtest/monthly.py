"""按月度信号回放单股成交。"""
from dataclasses import dataclass
from datetime import date
from math import isfinite
from typing import Literal, Self

import pandas as pd
from pydantic import BaseModel, ConfigDict, PositiveFloat, model_validator

from stock_robot.backtest.data import BacktestDataError
from stock_robot.backtest.runner import COST_KEYS, BacktestRunner
from stock_robot.report.signal import Signal

Side = Literal["buy", "sell"]
TRADE_COLUMNS = ("signal_date", "trade_date", "reason", "direction", "price", "quantity", "fees", "notional")


class MonthlyDay(BaseModel):
    """一条交易所交易日记录，收盘价可由来源明确标记为停牌沿用值。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    day: date
    open: PositiveFloat | None = None
    close: PositiveFloat
    benchmark_close: PositiveFloat
    review: bool = False
    can_buy: bool = False
    can_sell: bool = False

    @model_validator(mode="after")
    def validate_open(self) -> Self:
        if self.open is None and (self.can_buy or self.can_sell):
            raise ValueError("允许成交的交易日必须提供开盘价")
        return self


@dataclass(frozen=True, slots=True)
class PendingOrder:
    side: Side
    signal_date: date


def _review_order(
    pending: PendingOrder | None, shares: int, signal: Signal | None, day: date,
) -> tuple[PendingOrder | None, str | None]:
    side: Side | None = None
    if shares == 0 and signal == "attack":
        side = "buy"
    elif shares > 0 and signal == "defend":
        side = "sell"
    if pending is not None:
        return (pending, "renewed") if pending.side == side else (None, "cancelled")
    if side is not None:
        return PendingOrder(side, day), "submitted"
    return None, None


def _fill_order(
    order: PendingOrder, day: MonthlyDay, cash: float, shares: int, entry_weight: float, costs: dict[str, float],
) -> dict | None:
    if day.open is None or not (day.can_buy if order.side == "buy" else day.can_sell):
        return None
    buy = order.side == "buy"
    price = day.open * (1 + costs["slippage_rate"] * (1 if buy else -1))
    quantity = shares
    if buy:
        # 买入目标同时受含费用的可用现金限制，按 A 股买入整手计。
        rate = costs["transfer_fee_rate"]
        capacity = min(cash / (1 + rate + costs["commission_rate"]),
                       max(0.0, cash - costs["minimum_commission"]) / (1 + rate))
        quantity = int(min(cash * entry_weight, capacity) / price / 100) * 100
    if quantity == 0:
        return None
    notional = quantity * price
    return {"signal_date": order.signal_date, "trade_date": day.day, "reason": "attack" if buy else "defend",
            "direction": order.side, "price": price, "quantity": quantity,
            "fees": BacktestRunner._calc_fees(notional, order.side, costs), "notional": notional}


def simulate_monthly(
    days: list[MonthlyDay], signals: dict[date, Signal | None], cash: float,
    entry_weight: float, costs: dict[str, float],
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict]]:
    """在开盘撮合已有订单，在收盘复核，输出实际持仓和订单流水。"""
    dates = [day.day for day in days]
    if not dates or dates != sorted(set(dates)):
        raise BacktestDataError("交易日为空、重复或未按升序排列")
    if not isfinite(cash) or cash <= 0 or not 0 < entry_weight <= 1:
        raise BacktestDataError("初始现金须为正，入场仓位须在 (0, 1] 内")
    if (any(key not in costs or not isfinite(costs[key]) or costs[key] < 0 for key in COST_KEYS)
            or costs["slippage_rate"] >= 1):
        raise BacktestDataError("成本参数无效")
    if signals.keys() - {day.day for day in days if day.review}:
        raise BacktestDataError("月度信号日期必须对应复核交易日")

    initial_cash = cash
    shares = 0
    pending = None
    events = []
    trades = []
    curve = []
    benchmark_start = days[0].benchmark_close
    for day in days:
        trade = _fill_order(pending, day, cash, shares, entry_weight, costs) if pending else None
        if trade is not None:
            direction = 1 if trade["direction"] == "buy" else -1
            shares += direction * trade["quantity"]
            cash -= direction * trade["notional"] + trade["fees"]
            trades.append(trade)
            events.append({"day": day.day, "event": "filled", "side": trade["direction"],
                           "signal_date": trade["signal_date"]})
            pending = None
        signal = signals.get(day.day)
        if day.review:
            previous = pending
            pending, event = _review_order(pending, shares, signal, day.day)
            order = pending or previous
            if event and order is not None:
                events.append({"day": day.day, "event": event, "side": order.side,
                               "signal_date": order.signal_date, "review_signal": signal})
        equity = cash + shares * day.close
        curve.append({"策略净值": equity / initial_cash, "基准净值": day.benchmark_close / benchmark_start,
                      "实际仓位": shares * day.close / equity, "持股数量": shares,
                      "月末复核": day.review, "当日信号": signal, "待成交方向": pending.side if pending else None})
    return (pd.DataFrame(curve, index=pd.DatetimeIndex(dates, name="trade_date")),
            pd.DataFrame(trades, columns=TRADE_COLUMNS), events)
