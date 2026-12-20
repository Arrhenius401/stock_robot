"""只使用观察日之前公告的期间。来源为现值快照，不能复原历史修订前的值。"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from stock_robot.data.storage.financial_history import (
    QUARTERS,
    FinancialHistory,
    Report,
)

FLOWS = ("revenue", "total_revenue", "profit", "adjusted", "cashflow")
LIMITATION = "按公告日筛选当前结构化值，可能含事后修订，不能还原首次披露。"


def offset(period: date, n: int) -> date:
    year, q = divmod(period.year * 4 + period.month // 3 - 1 + n, 4)
    return date.fromisoformat(f"{year:04d}-{QUARTERS[q]}")


@dataclass(frozen=True)
class Change:
    base: Decimal | None
    ratio: Decimal | None
    state: str


def compare(now: Decimal | None, base: Decimal | None) -> Change:
    # 根据比较基数区分常规同比、零基数和负基数，避免把不可比变化展示成普通增长率。
    if now is None or base is None:
        return Change(base, None, "缺少可比值")
    if base == 0:
        return Change(base, None, "零基数")
    if base < 0:
        state = (
            "扭亏"
            if now > 0
            else "持平"
            if now == base
            else "减亏"
            if now > base
            else "亏损扩大"
        )
        return Change(base, None, state)
    state = (
        "转亏"
        if now < 0
        else "下降"
        if now < base
        else "持平"
        if now == base
        else "增长"
    )
    return Change(base, (now - base) / base, state)


@dataclass(frozen=True)
class Metric:
    quarter: Decimal | None
    yoy: Change
    qoq: Change
    ttm: Decimal | None
    missing: tuple[date, ...]


@dataclass(frozen=True)
class Quarter:
    period: date
    report: Report | None
    metrics: dict[str, Metric]


@dataclass(frozen=True)
class Snapshot:
    market: str
    symbol: str
    as_of: date
    dataset_id: str
    quarters: tuple[Quarter, ...]
    inputs: tuple[Report, ...]
    warnings: tuple[str, ...]
    age_days: int | None
    limitation: str = LIMITATION


def get_financials(
    history: FinancialHistory,
    symbol: str,
    as_of: date,
    *,
    periods: int = 4,
    market: str = "CN",
) -> Snapshot:
    """按交易日查询，最新一期排首位。差分和比较所需原始累计数可在 inputs 中追溯。"""
    if not 1 <= periods <= 400:
        raise ValueError("期数应在 1 到 400 之间")
    return snapshot_from_reports(
        history.reports(symbol, market=market),
        symbol,
        as_of,
        dataset=history.batch["dataset_id"],
        periods=periods,
        market=market,
    )


def snapshot_from_reports(
    reports: tuple[Report, ...],
    symbol: str,
    as_of: date,
    *,
    dataset: str,
    periods: int,
    market: str = "CN",
) -> Snapshot:
    """季度库和发布批次内单股读取共用公告日、口径与差分规则。"""
    if not 1 <= periods <= 400 or any(
        r.symbol != symbol or r.market != market for r in reports
    ):
        raise ValueError("财报期数或证券身份不符")
    visible = {r.period: r for r in reports if r.notice < as_of}
    if not visible:
        return Snapshot(market, symbol, as_of, dataset, (), (), ("无已公告财报",), None)
    latest = visible[max(visible)]
    dates = [offset(latest.period, -i) for i in range(periods + 5)]
    rows = {
        d: r
        for d in dates
        if (r := visible.get(d))
        and r.issuer == latest.issuer
        and r.industry_type == latest.industry_type
        and r.scope == latest.scope
    }
    warnings = []
    if latest.scope == "来源未标明":
        warnings.append("来源未标明合并范围，按同一发行人和报表类型比较")
    if any(r.updated is None for r in rows.values()):
        warnings.append("部分来源更新时间未知")
    if any(r.updated and r.updated >= as_of for r in rows.values()):
        warnings.append("部分来源在观察日当日或之后更新")
    if len(rows) < len(dates):
        warnings.append("部分期间缺失、未披露或发行人、报表口径不一致")
    if any(v is None for v in latest.values.values()):
        warnings.append("最新报告有字段缺失")
    result = [Quarter(d, rows.get(d), {}) for d in dates[:periods]]
    for field in FLOWS:
        values = []
        missing = []
        for j, d in enumerate(dates[:-1]):
            required = dates[j : j + (1 if d.month == 3 else 2)]
            unavailable = [
                t for t in required if t not in rows or rows[t].values[field] is None
            ]
            missing.append(unavailable)
            if unavailable:
                values.append(None)
                continue
            a = rows[d].values[field]
            b = Decimal(0) if d.month == 3 else rows[dates[j + 1]].values[field]
            assert a is not None and b is not None
            values.append(a - b)
        for j, q in enumerate(result):
            recent = values[j : j + 4]
            total = (
                sum((x for x in recent if x is not None), Decimal(0))
                if None not in recent
                else None
            )
            gaps = tuple(sorted({d for part in missing[j : j + 5] for d in part}))
            q.metrics[field] = Metric(
                values[j],
                compare(values[j], values[j + 4]),
                compare(values[j], values[j + 1]),
                total,
                gaps,
            )
    return Snapshot(
        market,
        symbol,
        as_of,
        dataset,
        tuple(result),
        tuple(rows.values()),
        tuple(warnings),
        (as_of - latest.period).days,
    )
