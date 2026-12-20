"""同一批月末起点的单股含息回放，现金不再投资。"""

from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from math import isfinite, nan

from stock_robot.data.providers.deep_research import ResearchData


@dataclass(frozen=True)
class Window:
    start: str
    end: str
    price: float
    income: float
    drawdown: float
    underwater: bool
    recovered: int | None
    market: str

    @property
    def net(self) -> float:
        return self.price + self.income


def path(data: ResearchData, days: list[str], market: str) -> Window | None:
    # 逐日跟踪持有窗口的价格和分红事件，在同一次遍历中计算收益、回撤与回本时间。
    if (
        data.actions is None
        or not days
        or any(
            d not in data.quotes or not (0 < data.quotes[d][0] < float("inf"))
            for d in days
        )
    ):
        return None
    start = data.quotes[days[0]][0]
    peak = start
    drawdown = cash = 0.0
    units = 1.0
    below = False
    recovered = None
    events = iter(
        sorted((d, v) for d, v in data.actions.items() if days[0] < d <= days[-1])
    )
    event = next(events, None)
    for step, day in enumerate(days[1:], 1):
        while event and event[0] <= day:
            dividend, bonus = event[1]
            cash += units * dividend
            units *= 1 + bonus
            event = next(events, None)
        value = units * data.quotes[day][0] + cash
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value / peak)
        if value < start:
            below = True
        elif below and recovered is None:
            recovered = step
    return Window(
        days[0],
        days[-1],
        100 * (units * data.quotes[days[-1]][0] / start - 1),
        100 * cash / start,
        100 * drawdown,
        below,
        recovered,
        market,
    )


def _month(day: str) -> int:
    return int(day[:4]) * 12 + int(day[5:7])


def month_ends(data: ResearchData) -> dict[int, str]:
    """只接受已越过月份边界的基准序列、自然月末或日历证明。"""
    cutoff = data.stock.snapshot.as_of
    ends = {_month(d): d for d in sorted(data.benchmark) if d <= str(cutoff)}
    if ends:
        key = max(ends)
        last = date.fromisoformat(ends[key])
        _, end = monthrange(last.year, last.month)
        if last.day != end and data.confirmed_end != str(last):
            del ends[key]
    return {k: day for k, day in ends.items() if day[:7] not in data.invalid_months}


def windows(
    data: ResearchData, excluded: Counter[str] | None = None
) -> tuple[dict[int, list[Window]], Window | None]:
    # 用连续月末构造历史持有窗口，停牌或缺失月份影响窗口可用性，另返回最近一段供报告引用。
    ends = month_ends(data)
    series: dict[int, list[Window]] = defaultdict(list)
    if not ends:
        return series, None
    # 最末完整月份若漏报也要保留其日历位置，避免无声换成更早的一年。
    latest = max([*ends, *(_month(m) for m in data.invalid_months)])
    stopped = set(data.suspended)

    def segment(start: int, months: int, market: str) -> Window | None:
        days = [ends.get(m, "") for m in range(start, start + months + 1)]
        if "" in days:
            reason = "缺基准月末"
        elif stopped.intersection(days):
            reason = "停牌或无成交"
        elif data.actions is None:
            reason = "缺分红送转"
        elif win := path(data, days, market):
            return win
        else:
            reason = "缺有效报价"
        if excluded is not None and market:
            excluded[f"{months} 个月{reason}"] += 1
        return None

    # 固定同一批可观察两年的 48 个起点。中间漏月要扣分母，不能向前补起点。
    for i in range(max(min(ends), latest - 71), latest - 23):
        index = data.benchmark.get(ends.get(i, ""), nan)
        prior = data.benchmark.get(ends.get(i - 6, ""), nan)
        change = index / prior - 1 if prior > 0 else nan
        market = (
            "缺指数"
            if not isfinite(change)
            else "上涨"
            if change > 0.05
            else "下跌"
            if change < -0.05
            else "震荡"
        )
        for months in (6, 12, 24):
            if win := segment(i, months, market):
                series[months].append(win)
    return series, segment(latest - 12, 12, "")
