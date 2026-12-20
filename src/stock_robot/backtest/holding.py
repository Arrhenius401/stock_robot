"""单股持有账户。按观察日给策略只读信号，订单于随后交易日开盘执行。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from math import isfinite

from stock_robot.backtest.daily import DailyBar, TradingCosts


@dataclass(frozen=True)
class Observation:
    day: str
    drawdown: float | None
    pe: float | None = None
    pb: float | None = None
    adjusted_growth: float | None = None
    adjusted_ttm: float | None = None
    declines: int = 0
    period: str = ""
    evidence: str = ""
    adjusted_state: str = ""

    @property
    def dip(self) -> bool:
        return self.drawdown is not None and self.drawdown >= 0.15


class Intent(Enum):
    WAIT = "等待"
    ADD = "追加"
    HALF = "减半"
    RESTORE = "恢复"
    EXIT = "清仓"


@dataclass(frozen=True)
class Policy:
    name: str
    initial: float
    decide: Callable[[Observation], Intent]


def _defend(x: Observation) -> Intent:
    if x.adjusted_ttm is not None and x.adjusted_ttm < 0:
        return Intent.EXIT
    if x.pe is None or (
        x.adjusted_growth is None
        and not x.declines
        and x.adjusted_state not in ("扭亏", "减亏", "持平")
    ):
        return Intent.WAIT
    return Intent.HALF if x.declines and x.pe > 0.5 else Intent.RESTORE


def _fixed(_: Observation) -> Intent:
    return Intent.WAIT


RULES = (
    Policy("hold30", 0.30, _fixed),
    Policy("hold40", 0.40, _fixed),
    Policy("hold50", 0.50, _fixed),
    Policy("dip", 0.30, lambda x: Intent.ADD if x.dip else Intent.WAIT),
    Policy(
        "pb",
        0.30,
        lambda x: (
            Intent.ADD if x.dip and x.pb is not None and x.pb <= 0.5 else Intent.WAIT
        ),
    ),
    Policy(
        "pe",
        0.30,
        lambda x: (
            Intent.ADD if x.dip and x.pe is not None and x.pe <= 0.5 else Intent.WAIT
        ),
    ),
    Policy(
        "up",
        0.30,
        lambda x: Intent.ADD if x.dip and (x.adjusted_growth or 0) > 0 else Intent.WAIT,
    ),
    Policy("defend", 0.30, _defend),
)


@dataclass(frozen=True)
class Order:
    signal: str
    day: str
    action: str
    shares: int
    price: float
    fees: float
    cash: float
    held: int
    reason: str


@dataclass(frozen=True)
class Balance:
    day: str
    shares: int
    cash: float
    value: float
    drawdown: float


@dataclass(frozen=True)
class Outcome:
    net: float
    drawdown: float
    weight: float
    orders: tuple[Order, ...]
    balances: tuple[Balance, ...]


class IncompleteHolding(ValueError):
    """无法纳入收益统计时保留已经发生的交易。"""

    def __init__(self, reason: str, orders: list[Order], balances: list[Balance]):
        super().__init__(reason)
        self.orders = tuple(orders)
        self.balances = tuple(balances)


def _quantity(symbol: str, budget: float, price: float, cost: TradingCosts) -> int:
    star = symbol.startswith("688")
    step = 1 if star else 100
    count = int(budget / (price * step)) * step
    while count >= (200 if star else 100):
        gross = count * price
        if gross + cost.fees(gross, True) <= budget:
            return count
        count -= step
    return 0


def replay_holding(
    symbol: str,
    bars: Sequence[DailyBar],
    observations: dict[int, Observation],
    start: int,
    end: int,
    policy: Policy,
    *,
    capital: float = 100000,
    lag: int = 1,
    costs: TradingCosts | None = None,
    trace: bool = True,
) -> Outcome:
    """期初信号与建仓合并下单。追加仅尝试一次。卖出后可按卖出净额恢复。"""
    if (
        not 0 <= start < end < len(bars)
        or lag < 1
        or start + lag > end
        or start not in observations
        or not bars[start].member
    ):
        raise ValueError("起点不在池内或交易窗口无效")
    if not 0 < policy.initial <= 1 or not isfinite(capital) or capital <= 0:
        raise ValueError("资金或初始仓位不合法")
    cost = costs or TradingCosts()
    if any(not isfinite(x) or x < 0 for x in vars(cost).values()) or cost.slippage >= 1:
        raise ValueError("交易成本无效")
    shares = 0
    cash = peak = nav = capital
    reserve = worst = weight = 0.0
    added = exited = False
    orders = []
    balances = []
    for t in range(start + 1, end + 1):
        bar = bars[t]
        if (
            bar.missing_quote
            or bar.close is None
            or not isfinite(bar.close)
            or bar.close <= 0
        ):
            raise IncompleteHolding("缺行情", orders, balances)
        if bar.day <= bars[t - 1].day or any(
            not isfinite(v) or v < 0 for v in (bar.dividend, bar.bonus)
        ):
            raise ValueError("交易日期或分配金额无效")
        cash += shares * bar.dividend
        shares += int(shares * bar.bonus + 0.5)
        idx = t - lag
        if idx >= start and idx in observations and not exited:
            signal = observations[idx]
            if signal.day != bars[idx].day or signal.day >= bar.day:
                raise ValueError("信号日期与成交日期错位")
            intent = policy.decide(signal)
            opening = idx == start
            action = ""
            budget = 0.0
            sale = 0
            if opening:
                if intent in (Intent.EXIT, Intent.HALF):
                    raise ValueError("初始风险条件不允许开仓")
                added = intent == Intent.ADD
                action = "建仓并追加" if added else "建仓"
                budget = capital * (policy.initial + (0.2 if added else 0))
            elif intent == Intent.ADD and not added and not reserve:
                added = True
                action = intent.value
                budget = capital * 0.2
            elif intent == Intent.HALF and not reserve and shares:
                action = intent.value
                sale = shares // 2 if symbol.startswith("688") else shares // 200 * 100
            elif intent == Intent.RESTORE and reserve:
                action = intent.value
                budget = reserve
            elif intent == Intent.EXIT and shares:
                action = intent.value
                sale = shares
            if action:
                buying = budget > 0
                prev = bars[t - 1].close
                if not prev or prev <= bar.dividend:
                    raise ValueError("缺少有效除权基价")
                reason = ""
                price = fee = 0.0
                change = 0
                if (
                    not bar.tradable
                    or not bar.open
                    or not isfinite(bar.open)
                    or bar.open <= 0
                ):
                    reason = "无法交易"
                else:
                    ratio = bar.open * (1 + bar.bonus) / (prev - bar.dividend)
                    price = bar.open * (
                        1 + cost.slippage if buying else 1 - cost.slippage
                    )
                    if buying and ratio >= 1.099 or not buying and ratio <= 0.901:
                        reason = "触及模拟成交限制"
                    elif buying:
                        change = _quantity(symbol, min(cash, budget), price, cost)
                    elif intent == Intent.EXIT or sale >= (
                        200 if symbol.startswith("688") else 100
                    ):
                        change = -sale
                    if not reason and not change:
                        reason = "不足最小交易单位"
                    if change:
                        fee = cost.fees(abs(change) * price, buying)
                        delta = -change * price - fee
                        shares += change
                        cash += delta
                        if intent == Intent.HALF:
                            reserve = delta
                        elif intent == Intent.EXIT:
                            exited = True
                        elif intent == Intent.RESTORE:
                            reserve = 0.0
                orders.append(
                    Order(
                        signal.day,
                        bar.day,
                        action,
                        change,
                        price,
                        fee,
                        cash,
                        shares,
                        reason,
                    )
                )
                if opening and reason:
                    raise IncompleteHolding("首笔未成", orders, balances)
        nav = cash + shares * bar.close
        peak = max(peak, nav)
        dd = 1 - nav / peak
        worst = max(worst, dd)
        weight += shares * bar.close / nav
        if trace:
            balances.append(Balance(bar.day, shares, cash, nav, dd))
    return Outcome(
        nav / capital - 1, worst, weight / (end - start), tuple(orders), tuple(balances)
    )
