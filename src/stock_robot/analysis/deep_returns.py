"""同一批月末起点的单股含息回放，现金不再投资。"""

from collections import defaultdict
from dataclasses import dataclass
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
    if data.actions is None or not days or any(d not in data.quotes for d in days):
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


def windows(data: ResearchData) -> tuple[dict[int, list[Window]], Window | None]:
    month_ends = {}
    for d in sorted(data.benchmark):
        month_ends[d[:7]] = d
    days = list(month_ends.values())
    series: dict[int, list[Window]] = defaultdict(list)
    for i in range(max(0, len(days) - 72), len(days) - 24):
        index = data.benchmark[days[i]]
        prior = data.benchmark[days[i - 6]] if i >= 6 else nan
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
            segment = days[i : i + months + 1]
            if _span(segment) == months and (win := path(data, segment, market)):
                series[months].append(win)
    last = days[-13:]
    return series, path(data, last, "") if last and _span(last) == 12 else None


def _span(days: list[str]) -> int:
    def index(d):
        return int(d[:4]) * 12 + int(d[5:7])

    return index(days[-1]) - index(days[0])
