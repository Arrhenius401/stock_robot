"""为单股研究装配历史交易日和月末观察值。事后收益不进入信号。"""

import json
import sqlite3
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from math import isfinite

from stock_robot.analysis.operating_risk import operating_risk
from stock_robot.backtest.daily import DailyBar
from stock_robot.backtest.holding import Observation
from stock_robot.data.processing.financial_snapshot import get_financials
from stock_robot.data.storage.financial_history import FinancialHistory, Release


@dataclass
class Panel:
    bars: list[DailyBar]
    observations: dict[int, Observation]
    groups: dict[int, dict]
    ends: list[int]


def _value(x) -> float | None:
    if x in ("", None):
        return None
    v = float(x)
    return v if isfinite(v) else None


def _rank(data: list[float | None], t: int) -> float | None:
    current = data[t]
    if current is None or current <= 0:
        return None
    past = [x for x in data[max(0, t - 504) : t] if x is not None and x > 0]
    if len(past) < 378:
        return None
    return (sum(x < current for x in past) + sum(x <= current for x in past)) / (
        2 * len(past)
    )


def calendar(release: Release, end: str) -> list[str]:
    raw = json.loads(release.read("daily/sh.000300.json"))
    days = [r[0] for r in raw["rows"]]
    if not days or days != sorted(set(days)) or days[-1][:7] < end[:7]:
        raise ValueError("基准交易日不完整")
    # 月中截止只取上一个完整月。最后一个月须有跨月交易日或自然月末证据。
    last = date.fromisoformat(days[-1])
    complete = [
        i
        for i, d in enumerate(days)
        if d <= end
        and (
            (i + 1 < len(days) and days[i + 1][:7] != d[:7])
            or (i + 1 == len(days) and last.day == monthrange(last.year, last.month)[1])
        )
    ]
    if not complete:
        raise ValueError("缺少已完成月份")
    return days[: complete[-1] + 1]


def panel(
    release: Release,
    con: sqlite3.Connection,
    history: FinancialHistory,
    symbol: str,
    days: list[str],
    start: str,
) -> Panel:
    # 从同一发布批次拼接每日行情、分红和历史成员信息，再提取持有期观测值。
    if release.digest != history.batch["source_sha256"]:
        raise ValueError("财务库与行情发布批次不同")
    exchange = "sh" if symbol.startswith("6") else "sz"
    raw = json.loads(release.read(f"daily/{exchange}.{symbol}.json"))
    if raw["fields"] != [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "tradestatus",
        "peTTM",
        "pbMRQ",
    ]:
        raise ValueError("行情列定义发生变化")
    quotes = {row[0]: row for row in raw["rows"]}
    if len(quotes) != len(raw["rows"]):
        raise ValueError("同一交易日出现多条报价")
    actions = defaultdict(lambda: [0.0, 0.0])
    for ev in json.loads(release.read(f"dividends-by-issuer/{symbol}.json")):
        day = (ev["除权除息日"] or "")[:10]
        if ev["方案进度"] == "实施分配" and day:
            actions[day][0] += (ev["现金分红-现金分红比例"] or 0) / 10
            actions[day][1] += (ev["送转股份-送转总比例"] or 0) / 10
    members = dict(
        con.execute(
            "SELECT s.day,f.sw_name FROM daily_samples s LEFT JOIN observation_facts f ON s.code=f.code AND s.day=f.day WHERE s.code=? AND s.can_open_position=1",
            (symbol,),
        )
    )
    bars = []
    pe = []
    pb = []
    tr = []
    level = 1.0
    ends = []
    for t, day in enumerate(days):
        r = quotes.get(day)
        op = _value(r[1]) if r else None
        cl = _value(r[4]) if r else None
        trade = bool(
            r
            and r[6] == "1"
            and float(r[5] or 0) > 0
            and op
            and op > 0
            and cl
            and cl > 0
        )
        pe.append(_value(r[7]) if trade and r else None)
        pb.append(_value(r[8]) if trade and r else None)
        cash, bonus = actions.get(day, (0.0, 0.0))
        prev = bars[-1].close if bars else None
        missing = cl is None or cl <= 0
        if prev and cl:
            level *= (cl * (1 + bonus) + cash) / prev
        tr.append(None if missing else level)
        bars.append(
            DailyBar(
                day,
                op,
                cl,
                trade,
                day in members,
                None,
                missing_quote=missing,
                dividend=cash,
                bonus=bonus,
            )
        )
        if day >= start and (t + 1 == len(days) or days[t + 1][:7] != day[:7]):
            ends.append(t)
    observations = {}
    groups = {}
    for i in ends:
        bar = bars[i]
        if not bar.close:
            continue
        trail = tr[max(i - 125, 0) : i + 1]
        dd = (
            None
            if len(trail) < 126 or None in trail
            else 1 - float(trail[-1]) / max(trail)
        )
        snapshot = get_financials(
            history, symbol, date.fromisoformat(bar.day), periods=4
        )
        risk = operating_risk(snapshot)
        current = snapshot.quarters[0] if snapshot.quarters else None
        report = current.report if current else None
        metric = current.metrics["adjusted"] if current else None
        shares = report.values["shares"] if report else None
        profitability = _value(metric.ttm) if metric else None
        groups[i] = {
            "industry": members.get(bar.day) or "未分类",
            "size": float(shares) * bar.close if shares and shares > 0 else None,
            "profit": "未知"
            if profitability is None
            else "盈利"
            if profitability > 0
            else "亏损或持平",
            "notice": str(report.notice) if report else "",
            "quality": "|".join(snapshot.warnings),
        }
        observations[i] = Observation(
            bar.day,
            dd,
            _rank(pe, i),
            _rank(pb, i),
            _value(metric.yoy.ratio) if metric else None,
            profitability,
            next(
                (ev.declining_quarters for ev in risk.events if ev.field == "adjusted"),
                0,
            ),
            str(report.period) if report else "",
            report.digest if report else "",
            metric.yoy.state if metric else "",
        )
    return Panel(bars, observations, groups, ends)
