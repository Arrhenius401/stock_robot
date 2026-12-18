"""独立单股的买卖点执行核验；不分配跨股票资金。"""
from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite

from stock_robot.report.signal import Signal


@dataclass(frozen=True)
class TradingCosts:
    commission: float = 0.0003
    minimum: float = 5.0
    transfer: float = 0.00001
    stamp: float = 0.0005
    slippage: float = 0.001

    def fees(self, notional: float, buy: bool) -> float:
        return max(self.minimum, notional * self.commission) + notional * (
            self.transfer + (0 if buy else self.stamp))


@dataclass(frozen=True)
class DailyBar:
    day: str
    open: float | None
    close: float | None
    tradable: bool
    member: bool
    signal: Signal | None
    missing_quote: bool = False
    outside_lifetime: bool = False
    dividend: float = 0.0
    bonus: float = 0.0


@dataclass(frozen=True)
class ShareExchange:
    successor: str
    suspended_from: str
    issued_day: str
    tradable_from: str
    numerator: int
    denominator: int

    def __post_init__(self) -> None:
        if not self.suspended_from < self.issued_day <= self.tradable_from or min(self.numerator, self.denominator) <= 0:
            raise ValueError("换股日期或比例无效")


def simulate_single_stock(
    code: str, bars: list[DailyBar], costs: TradingCosts, *, initial_cash: float = 1000000,
    decision: Callable[[str, bool, bool], str | None] | None = None,
    outside_signal: Callable[[str], Signal | None] | None = None,
    share_exchange: ShareExchange | None = None,
    successor_bar: Callable[[str], DailyBar | None] | None = None,
    successor_signal: Callable[[str], Signal | None] | None = None,
) -> dict:
    """仅用前收信号成交，全买全卖；费用、停牌和调出均进入逐日账本。"""
    dates = [b.day for b in bars]
    if not dates or dates != sorted(set(dates)):
        raise ValueError("交易日须非空、唯一且升序")
    if not isfinite(initial_cash) or initial_cash <= 0:
        raise ValueError("测试资金须为正数")
    if any(not isfinite(v) or v < 0 for v in vars(costs).values()) or costs.slippage >= 1:
        raise ValueError("交易成本无效")
    if any(v is not None and (not isfinite(v) or v <= 0) for b in bars for v in (b.open, b.close)):
        raise ValueError("行情必须为正有限数或明确缺失")
    exchanged = False
    cash, shares, last_close = initial_cash, 0, None
    peak, drawdown, turnover = initial_cash, 0.0, 0.0
    pending: tuple[str, str] | None = None
    trades, curve, events = [], [], []
    missing, suspended, held_missing = 0, 0, 0
    previous_equity = initial_cash
    last_sale = None
    for i, bar in enumerate(bars):
        old_security_closed = share_exchange is not None and bar.day >= share_exchange.suspended_from
        if old_security_closed and not exchanged:
            if pending is not None:
                events.append({"day": bar.day, "event": "cancelled_share_exchange", "signal_day": pending[1]})
                pending = None
            if share_exchange is not None and shares and bar.day >= share_exchange.issued_day:
                old_shares = shares
                shares, remainder = divmod(old_shares * share_exchange.numerator, share_exchange.denominator)
                if shares == 0:
                    raise ValueError("换股不足一股，无法估算证券账户交割结果")
                # 新股尚无可用收盘价时，仅沿用账户估值，不生成成交价。
                if last_close is not None:
                    last_close *= old_shares / shares
                events.append({"day": bar.day, "event": "share_exchange", "old_code": code,
                               "new_code": share_exchange.successor, "old_shares": old_shares,
                               "new_shares": shares, "issued_day": share_exchange.issued_day,
                               "tradable_from": share_exchange.tradable_from,
                               "possible_additional_shares": int(bool(remainder))})
                exchanged = True
        if exchanged and shares and share_exchange is not None and bar.day >= share_exchange.tradable_from:
            quote = successor_bar(bar.day) if successor_bar else None
            if quote and (quote.day != bar.day or any(v is not None and (not isfinite(v) or v <= 0)
                                                       for v in (quote.open, quote.close))):
                raise ValueError("继承证券行情日期或价格无效")
            bar = quote or DailyBar(bar.day, None, None, False, False, None, True)
        elif old_security_closed:
            bar = DailyBar(bar.day, None, None, False, bar.member, None,
                           outside_lifetime=bar.outside_lifetime)
        if bar.dividend or bar.bonus:
            cash += shares * bar.dividend
            shares += int(shares * bar.bonus + 0.5)
            if last_close is not None:
                last_close = (last_close - bar.dividend) / (1 + bar.bonus)
        missing_quote = bar.missing_quote and (not bar.outside_lifetime or shares > 0)
        missing += int(missing_quote)
        held_missing += int(missing_quote and shares > 0)
        suspended += int(not bar.tradable and not bar.missing_quote and not bar.outside_lifetime)
        if pending is not None:
            side, signal_day = pending
            buy = side == "buy"
            if buy and not bar.member:
                events.append({"day": bar.day, "event": "cancelled_outside_pool", "signal_day": signal_day})
                pending = None
            elif bar.tradable and bar.open is not None and last_close is not None:
                change = bar.open / last_close - 1
                allowed = change < 0.08 - 1e-10 if buy else change > -0.08 + 1e-10
                if allowed:
                    price = bar.open * (1 + costs.slippage * (1 if buy else -1))
                    qty = shares
                    if buy:
                        capacity = min(cash / (1 + costs.transfer + costs.commission),
                                       max(0.0, cash - costs.minimum) / (1 + costs.transfer))
                        raw = int(capacity / price)
                        qty = (raw if raw >= 200 else 0) if code.startswith("688") else raw // 100 * 100
                    if qty > 0:
                        notional = qty * price
                        if not buy:
                            last_sale = i
                        fees = costs.fees(notional, buy)
                        cash += (-notional if buy else notional) - fees
                        shares += qty if buy else -qty
                        trades.append({"day": bar.day, "signal_day": signal_day, "side": side,
                                       "price": price, "quantity": qty, "notional": notional, "fees": fees})
                        if exchanged and share_exchange is not None:
                            trades[-1]["security_code"] = share_exchange.successor
                            events.append({"day": bar.day, "event": "successor_trade",
                                           "side": side, "security_code": share_exchange.successor})
                        turnover += notional / previous_equity
                        pending = None
                    else:
                        events.append({"day": bar.day, "event": "insufficient_cash", "signal_day": signal_day})
                else:
                    events.append({"day": bar.day, "event": "gap_blocked", "signal_day": signal_day})
        if exchanged:
            signal = successor_signal(bar.day) if shares and bar.tradable and bar.close is not None and successor_signal else None
        elif old_security_closed:
            signal = None
        else:
            signal = outside_signal(bar.day) if shares and not bar.member and outside_signal else bar.signal
        desired = "buy" if shares == 0 and bar.member and signal == "attack" else (
            "sell" if shares > 0 and signal == "defend" else None)
        if decision is not None and not old_security_closed:
            desired = decision(bar.day, shares > 0, last_sale is not None and i - last_sale < 10)
        if pending is not None and pending[0] != desired:
            events.append({"day": bar.day, "event": "cancelled", "signal_day": pending[1]})
            pending = None
        if desired and (pending is None or decision is not None):
            pending = (desired, bar.day)
        if bar.close is not None:
            last_close = bar.close
        if shares and last_close is None:
            raise ValueError("持股估值缺少有效收盘价")
        equity = cash + shares * (last_close or 0)
        if cash < -1e-6 or equity <= 0:
            raise ValueError("账户现金或净资产越界")
        peak = max(peak, equity)
        drawdown = min(drawdown, equity / peak - 1)
        curve.append({"day": bar.day, "equity": equity / initial_cash, "cash": cash,
                      "shares": shares, "signal": signal, "member": bar.member,
                      "missing_quote": missing_quote, "pending": pending[0] if pending else None})
        previous_equity = equity
    return {"curve": curve, "trades": trades, "events": events, "metrics": {
        "net_return": previous_equity / initial_cash - 1,
        "max_drawdown": drawdown, "turnover": turnover, "annual_turnover": turnover * 252 / len(bars),
        "trade_count": len(trades), "missing_quote_days": missing, "suspended_days": suspended,
        "held_missing_quote_days": held_missing,
        "unresolved_shares": shares, "unresolved_value": shares * (last_close or 0) / initial_cash,
    }}
