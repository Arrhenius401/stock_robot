"""三市场深度分析的经营对照。只使用已通过可见性、币种与原报检查的期间。"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from stock_robot.data.providers.deep_facts import Period


def comparable(current: Period, older: Period) -> bool:
    """同比须对齐真实起止日和财季。容许 52/53 周财年有一周偏移。"""
    return (
        current.kind == older.kind
        and current.currency == older.currency
        and current.basis == older.basis
        and current.fiscal.split()[1:] == older.fiscal.split()[1:]
        and 357 <= (current.start - older.start).days <= 373
        and 357 <= (current.end - older.end).days <= 373
        and older.end < current.start
    )


@dataclass(frozen=True)
class Flow:
    start: date
    end: date
    revenue: Decimal
    profit: Decimal
    derived: bool = False
    adjusted: Decimal | None = None
    cash: Decimal | None = None

    @property
    def margin(self) -> Decimal | None:
        return 100 * self.profit / self.revenue if self.revenue > 0 else None


@dataclass(frozen=True)
class Change:
    current: Flow
    prior: Flow

    @property
    def both_up(self) -> bool:
        return (
            self.current.revenue > self.prior.revenue
            and self.current.profit > self.prior.profit
        )

    def contributions(self) -> tuple[Decimal, Decimal] | None:
        """固定上期利润率先计算收入影响，剩余差额归于利润率。"""
        if min(self.current.revenue, self.prior.revenue) <= 0:
            return None
        sales = (
            (self.current.revenue - self.prior.revenue)
            * self.prior.profit
            / self.prior.revenue
        )
        return sales, self.current.profit - self.prior.profit - sales


def history(periods: list[Period]) -> list[Flow]:
    """最近五个连续财年同期，遇到缺口或重复期间即停，不拼接跳年样本。"""
    if not periods:
        return []
    out: list[Flow] = []
    p = periods[0]
    while p.revenue is not None and p.profit is not None:
        out.append(Flow(p.start, p.end, p.revenue, p.profit))
        if len(out) == 5:
            break
        if p.filing and p.filing.comparison:
            # 原报比较列可能已重述，只能用于当前报告，不能当作独立历史快照。
            prior = p.filing.comparison
            out.append(
                Flow(
                    p.start.replace(year=p.start.year - 1),
                    p.end.replace(year=p.end.year - 1),
                    prior.revenue,
                    prior.profit,
                )
            )
            break
        matches = [old for old in periods if comparable(p, old)]
        if len(matches) != 1:
            break
        p = matches[0]
    return out


def _quarter(p: Period, periods: list[Period]) -> Flow | None:
    """仅相减同一财年从同一天起算的相邻累计数。不将缺一季度的半年报当作单季。"""
    direct = p.quarter
    reported = None
    if direct is not None:
        if (
            direct.revenue is None
            or direct.profit is None
            or direct.start <= p.start
            or not 80 <= (p.end - direct.start).days + 1 <= 100
        ):
            return None
        reported = Flow(direct.start, p.end, direct.revenue, direct.profit)
    if p.profit is None or p.revenue is None:
        return reported
    days = (p.end - p.start).days + 1
    if 80 <= days <= 100 and p.kind in ("单季", "累计"):
        return reported or Flow(
            p.start, p.end, p.revenue, p.profit, adjusted=p.adjusted, cash=p.cash
        )
    if p.kind == "单季" or (p.kind == "全年" and not 357 <= days <= 373):
        return reported
    candidates = [
        q
        for q in periods
        if q.start == p.start
        and q.currency == p.currency
        and q.basis == p.basis
        and 80 <= (p.end - q.end).days <= 100
        and q.fiscal.split()[:1] == p.fiscal.split()[:1]
    ]
    if len(candidates) != 1:
        return reported
    q = candidates[0]
    if q.kind == "全年":
        return reported
    # 美股单季披露只有首季能作年初至今的减数。其余市场检查累计区间长度。
    prefix = (q.end - q.start).days + 1
    if not (
        80 <= prefix <= 100
        or q.kind == "累计"
        and (170 <= prefix <= 195 or 260 <= prefix <= 285)
    ):
        return reported
    if p.fiscal and (q.fiscal.split()[-1], p.fiscal.split()[-1]) not in {
        ("Q1", "Q2"),
        ("Q2", "Q3"),
        ("Q3", "FY"),
    }:
        return reported
    # 单季收入和利润可直接披露，现金流通常只有累计值。只有起止日完全一致才并列。
    start = q.end + timedelta(days=1)
    if reported and reported.start != start:
        return reported
    cash = p.cash - q.cash if p.cash is not None and q.cash is not None else None
    adjusted = (
        p.adjusted - q.adjusted
        if p.adjusted is not None and q.adjusted is not None
        else None
    )
    if reported:
        return Flow(
            start,
            p.end,
            reported.revenue,
            reported.profit,
            adjusted=adjusted,
            cash=cash,
        )
    if q.revenue is None or q.profit is None:
        return None
    return Flow(
        start,
        p.end,
        p.revenue - q.revenue,
        p.profit - q.profit,
        derived=True,
        adjusted=adjusted,
        cash=cash,
    )


def recent_quarters(periods: list[Period]) -> list[Change]:
    """从最新一季向前对齐至多三季，本年和上年两条序列都必须连续。"""
    if not periods:
        return []
    out: list[Change] = []
    p = periods[0]
    while len(out) < 3:
        prior = [q for q in periods if comparable(p, q)]
        if len(prior) != 1:
            break
        now, old = _quarter(p, periods), _quarter(prior[0], periods)
        if not now or not old or not 357 <= (now.start - old.start).days <= 373:
            break
        if out and (out[-1].prior.start - old.end).days != 1:
            break
        out.append(Change(now, old))
        prev = [
            q
            for q in periods
            if (now.start - q.end).days == 1
            and q.currency == p.currency
            and q.basis == p.basis
        ]
        if len(prev) != 1:
            break
        p = prev[0]
    return out
