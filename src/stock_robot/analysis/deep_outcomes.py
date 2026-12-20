"""阶段 10 的单次观察核对。只读冻结输入，后续资料不足时不补收益。"""

import sqlite3
from calendar import monthrange
from datetime import date
from math import isclose

from stock_robot.backtest.holding import (
    RULES,
    IncompleteHolding,
    Observation,
    replay_holding,
)
from stock_robot.backtest.holding_inputs import calendar, panel
from stock_robot.data.processing.financial_snapshot import (
    Quarter,
    compare,
    offset,
    snapshot_from_reports,
)
from stock_robot.data.providers.deep_research import ResearchData
from stock_robot.data.storage.financial_history import FinancialHistory, Release

_HOLD = next(policy for policy in RULES if policy.name == "hold30")
_FIELDS = ("adjusted", "revenue", "cashflow")


def scheduled(data: ResearchData, as_of: date) -> dict[str, dict]:
    """未指定后续批次时也能列出预计日期。报告期结束不意味着已经公告。"""
    data.check_basis()
    snap = data.stock.snapshot
    day = snap.as_of
    if not snap.quarters or not snap.quarters[0].report or not data.member:
        raise ValueError("起点无有效财报或成分身份")
    scope = data.scope
    if (
        not scope
        or scope.security != data.stock.identity
        or scope.day != day
        or scope.universe != "hs300"
        or scope.accounting != "CN-季度扣非-CNY"
    ):
        raise ValueError("起点证券、观察日或财务口径不符")
    if as_of < day:
        raise ValueError("核对日早于观察日")
    period = snap.quarters[0].period
    result = {}
    for years in (1, 2):
        end = offset(period, 4 * years)
        result[f"op{years}"] = _pending(end, as_of > end)
        if end <= day:
            result[f"op{years}"].update(
                status="缺资料", reason="目标报告期末未晚于观察日"
            )
    for years in (2, 4):
        year = day.year + years
        end = date(year, day.month, monthrange(year, day.month)[1])
        result[f"ret{years}"] = _pending(end, as_of >= end)
    return result


def _pending(end: date, due: bool) -> dict:
    if due:
        return {"status": "缺资料", "end": str(end), "reason": "未提供后续核验批次"}
    return {"status": "未到期", "end": str(end)}


def _operating(
    data: ResearchData, history: FinancialHistory, as_of: date, result: dict
):
    snap = data.stock.snapshot
    first = snap.quarters[0]
    anchor = first.report
    assert anchor
    # 起点累计值也是首个未来单季的差分基数。后续批次对起点的修订不能倒灌。
    rows = [anchor]
    for r in history.reports(snap.symbol):
        if (
            r.period > anchor.period
            and r.period < r.notice < as_of
            and snap.as_of < r.notice
            and r.updated is not None
            and r.notice <= r.updated < as_of
            and r.issuer == anchor.issuer
            and r.scope == anchor.scope
            and r.currency == anchor.currency
            and r.market == snap.market
            and r.symbol == snap.symbol
            and r.industry_type == anchor.industry_type
        ):
            rows.append(r)
    prior: Quarter | None = first
    for years in (1, 2):
        item = result[f"op{years}"]
        if item["status"] == "未到期":
            continue
        target = date.fromisoformat(item["end"])
        if target <= snap.as_of:
            prior = None
            continue
        future = snapshot_from_reports(
            tuple(r for r in rows if r.period <= target),
            snap.symbol,
            as_of,
            dataset=history.batch["dataset_id"],
            periods=1,
        ).quarters[0]
        previous, prior = prior, future if future.period == target else None
        if not prior or not prior.report:
            item["reason"] = "缺少截止日前已公告、身份和报表口径一致的目标财报"
            continue
        base = first.metrics["adjusted"].ttm
        value = prior.metrics["adjusted"].ttm
        if value is None or base is None:
            item["reason"] = "起点或目标滚动四季扣非利润不完整"
            continue
        change = compare(value, base)
        yoy = compare(value, previous.metrics["adjusted"].ttm if previous else None)
        item.clear()
        item.update(
            status="已到期",
            end=str(target),
            period0=str(first.period),
            notice=str(prior.report.notice),
            improved=value > base,
            growth=float(change.ratio * 100) if change.ratio is not None else None,
            state=change.state,
            yoy=float(yoy.ratio * 100) if yoy.ratio is not None else None,
        )
        for field in _FIELDS:
            for suffix, quarter in (("0", first), ("", prior)):
                amount = quarter.metrics[field].ttm
                item[field + suffix] = float(amount) if amount is not None else None


def _holding(
    data: ResearchData,
    release: Release,
    history: FinancialHistory,
    as_of: date,
    years: int,
    item: dict,
):
    snap = data.stock.snapshot
    day = str(snap.as_of)
    days = calendar(release, item["end"])
    if days[-1][:7] != item["end"][:7] or day not in days:
        raise ValueError("缺起点交易日或目标月份尚未完整覆盖")
    days = days[days.index(day) :]
    months = {(d[:4], d[5:7]) for d in days}
    if len(months) != 12 * years + 1:
        raise ValueError("基准交易月份有缺口")
    # 代码可能由其他主体沿用。允许退池后不再披露，但至少应能在后续批次核实原发行人。
    anchor = snap.quarters[0].report
    assert anchor
    reports = [
        r
        for r in history.reports(snap.symbol)
        if anchor.period <= r.period <= date.fromisoformat(days[-1])
        and r.notice < as_of
    ]
    if not reports or any(
        (r.market, r.symbol, r.issuer, r.currency)
        != (anchor.market, anchor.symbol, anchor.issuer, anchor.currency)
        for r in reports
    ):
        raise ValueError("后续批次未核实同一证券和发行人，或期间发生身份变更")
    # 最新观察可在月中。仅拼接每日交易路径，信号固定在原日，不重算未来月末信号。
    with release.verified_connection() as con:
        bars = panel(release, con, history, snap.symbol, days, "9999-12-31").bars
    if (
        not bars[0].member
        or not bars[0].close
        or not isclose(bars[0].close, data.stock.close)
    ):
        raise ValueError("后续批次起点成分或收盘价与冻结记录不符")
    item.update(
        end=days[-1], attempt=days[1], left_pool=any(not b.member for b in bars[1:])
    )
    try:
        path = replay_holding(
            snap.symbol, bars, {0: Observation(day, None)}, 0, len(bars) - 1, _HOLD
        )
    except IncompleteHolding as exc:
        if exc.orders and not exc.orders[0].shares:
            item.update(status="未成交", reason=exc.orders[0].reason)
        else:
            if exc.orders:
                item["entry"] = exc.orders[0].day
            item["reason"] = str(exc)
        return
    order = path.orders[0]
    # 账户包含闲置现金。股票净值只扣除建仓后剩余现金，保留后续股息和送转。
    cost = order.shares * order.price + order.fees
    peak = wealth = cost
    drawdown = 0.0
    for balance in path.balances:
        wealth = balance.value - order.cash
        peak = max(peak, wealth)
        drawdown = max(drawdown, 1 - wealth / peak)
    item.pop("reason")
    # 月中首次观察至周年月末可能多出数周，另报实际持有日数下的年化。
    span = (date.fromisoformat(item["end"]) - date.fromisoformat(order.day)).days
    item.update(
        status="已到期",
        entry=order.day,
        days=span,
        actual_cagr=100 * ((wealth / cost) ** (365 / span) - 1),
        cagr=100 * ((wealth / cost) ** (1 / years) - 1),
        net=100 * path.net,
        drawdown=100 * drawdown,
    )


def outcomes(
    data: ResearchData, release: Release, history: FinancialHistory, as_of: date
) -> dict[str, dict]:
    """经营与回报分别检查到期和可用性。金额为元，增长、年化、净收益和回撤均为百分数。"""
    if release.digest != history.batch["source_sha256"]:
        raise ValueError("财务库与行情发布批次不同")
    result = scheduled(data, as_of)
    if result["op1"]["status"] != "未到期":
        _operating(data, history, as_of, result)
    for years in (2, 4):
        item = result[f"ret{years}"]
        if item["status"] == "未到期":
            continue
        try:
            _holding(data, release, history, as_of, years, item)
        except (
            ValueError,
            OSError,
            sqlite3.Error,
            KeyError,
            IndexError,
            TypeError,
        ) as exc:
            item["reason"] = str(exc)
    return result
