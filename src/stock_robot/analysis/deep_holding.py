"""深度事实报告的滚动持有期。每个起点的三个期限共用同一条月末路径。"""

from decimal import Decimal

from stock_robot.analysis.deep_returns import Window
from stock_robot.data.providers.deep_holding import Holding, month


def cash_sum(h: Holding, end: int, months: int = 12) -> Decimal | None:
    """按除息月收集现金，未知月份不能补零。"""
    total = Decimal(0)
    for key in range(end - months + 1, end + 1):
        row = h.months.get(key)
        if row is None or row.cash is None:
            return None
        total += Decimal(str(row.cash))
    return total


def segment(h: Holding, start: int, months: int) -> Window | None:
    # 按月推进持有过程，把价格和派息分开累计，并记录回撤与回到成本线所需的时间。
    first = h.months.get(start)
    if not first or not first.close:
        return None
    prior = h.months.get(start - 6)
    market = "缺指数"
    if prior:
        ratio = first.index / prior.index
        market = "上涨" if ratio > 1.05 else "下跌" if ratio < 0.95 else "震荡"
    price = peak = Decimal(str(first.close))
    cash = drawdown = Decimal(0)
    below = False
    recovered = None
    end = first
    final = price
    for step in range(1, months + 1):
        row = h.months.get(start + step)
        if not row or not row.close or row.cash is None:
            return None
        end = row
        # 买入当月除息不计。股价和每股现金已在同一股本口径，不再乘拆股比例。
        cash += Decimal(str(row.cash))
        final = Decimal(str(row.close))
        total = final + cash
        peak = max(peak, total)
        drawdown = max(drawdown, 1 - total / peak)
        if total < price:
            below = True
        elif below and recovered is None:
            recovered = step
    return Window(
        str(first.day),
        str(end.day),
        float(100 * (final / price - 1)),
        float(100 * cash / price),
        float(100 * drawdown),
        below,
        recovered,
        market,
    )


def windows(h: Holding) -> dict[int, list[Window]]:
    """距最后完整月份 24 至 71 个月，缺口直接排除，不用更早的起点顶替。"""
    last = month(h.day) - 1
    result: dict[int, list[Window]] = {6: [], 12: [], 24: []}
    for start in range(last - 71, last - 23):
        two = segment(h, start, 24)
        if two:
            result[24].append(two)
            for term in (6, 12):
                shorter = segment(h, start, term)
                if shorter:
                    result[term].append(shorter)
    return result
