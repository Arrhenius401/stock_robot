"""研究 P2-D 稳定分红。复算收入、支付时点和期末股价要求，不修改选股或交易规则。"""

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release
from effects import OUT
from p2 import attach, inputs, spaced

from stock_robot.backtest.holding_inputs import calendar

DEST = OUT / "p2_income"
YIELD = 0.03
RATE = 0.08
MODELS = ["annual", "dps", "uncapped", "rolling", "rolling_adjusted"]


def events(rel: Any, code: str, strict: bool) -> list:
    """按除权日归并实施分配。候选公司必须通过日期核对，不推测未披露的派息。"""
    daily = defaultdict(lambda: [0.0, 0.0])
    for v in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
        if v["方案进度"] != "实施分配":
            continue
        day = (v["除权除息日"] or "")[:10]
        if strict and "2010" <= v["报告期"] < "2025":
            assert day, (code, v["报告期"])
        if not "2011" <= day < "2026":
            continue
        payment, bonus = v["现金分红-现金分红比例"], v["送转股份-送转总比例"]
        if strict:
            assert v["报告期"] < day and v["最新公告日期"] and v["最新公告日期"] < day
            assert day not in daily and (payment is not None or bonus is not None)
        daily[day][0] += (payment or 0) / 10
        daily[day][1] += (bonus or 0) / 10
    return [(d, p, b) for d, (p, b) in sorted(daily.items())]


def history(r: Any, actions: list) -> dict:
    """同日先按旧持股收现金，再送转。只折算截至起点的股份变化。"""
    annual = [0.0] * 3
    trailing = [0.0] * 3
    factor = 1.0
    for day, payment, bonus in reversed(actions):
        if day > r.day:
            continue
        i = r.year - int(day[:4])
        if i > 3:
            break
        factor *= 1 + bonus
        if i > 0:
            annual[i - 1] += payment / factor
        # 最近 36 个完整或截至观察日的月份，避免把当年已经除息的现金遗漏在年界。
        months = 12 * i + int(r.day[5:7]) - int(day[5:7])
        if months < 36:
            trailing[months // 12] += payment / factor
    return {
        "row": r.Index,
        **{f"cal{i + 1}": v for i, v in enumerate(annual)},
        **{f"last{i + 1}": v for i, v in enumerate(trailing)},
    }


def freeze(x: Any, rel: Any) -> tuple[Any, dict]:
    """先重建历史信号和三年窗口，再接入结果。保留旧股本影响以供对照。"""
    rows, raw = [], {}
    for code, g in x.groupby("code"):
        actions = events(rel, code, g.watch_income.any())
        raw[code] = actions
        rows.extend(history(r, actions) for r in g.itertuples())
    t = x.join(pd.DataFrame(rows).set_index("row"))
    for i in (1, 2, 3):
        np.testing.assert_allclose(t[f"div{i}"], t[f"cal{i}"], rtol=0, atol=1e-8)
    assert t.watch_income.equals(t.regular & (t.annual * 100 >= 3 * t.close))
    z = t[t.watch_income].copy()
    z["rolling"] = z[["last1", "last2", "last3"]].mean(axis=1)
    adjustment = (z.p0 / z[["p0", "p1"]].max(axis=1)).where(z.p0.gt(0), 0.0)
    z["uncapped"] = z.annual * adjustment
    z["rolling_adjusted"] = z["rolling"] * adjustment
    z["pool"] = z.p0.gt(0) & z.alert.eq(0)
    z["covered"] = z.pool & z.c0.ge(z.p0)
    z["no_cap"] = z.covered & z.uncapped.ge(YIELD * z.close)
    z["model_price"] = z.dps / YIELD
    z["stress_price"] = 0.5 * z.model_price
    z["cut_room"] = 1 - YIELD * z.close / z.dps.where(z.dps.gt(0))
    assert z.income.equals(z.covered & z.yield_est.ge(3))
    assert len(z) == 567 and z.income.sum() == 240 and z.pool.sum() == 416
    assert (z.no_cap != z.income).sum() == 5 and not (z.income & ~z.no_cap).any()
    for h in (2, 4):
        for name in ("pool", "income", "no_cap"):
            z[f"{name}_spaced{h}"] = z.index.isin(spaced(z[z[name]], h).index)
    return z, raw


def held_path(r: Any, actions: list, ends: dict, quotes: dict, h: int) -> dict:
    """每十二个月按起点同月最后交易日切分。未成交、行情缺失和未到期没有现金路径。"""
    end = getattr(r, f"end{h}")
    assert r.day < r.filled < end and r.held > 0
    qty = r.held
    prev = r.filled
    paid = []
    row = {}
    for i in range(1, h + 1):
        boundary = ends[str(r.year + i) + r.day[4:7]]
        amount = 0.0
        dates = []
        for d, cash, bonus in actions:
            # 买入日除息的股息不属于买方。跨年度保留送转股数，现金不再投入。
            if prev < d <= boundary:
                amount += qty * cash
                qty += int(qty * bonus + 0.5)
                if cash > 0:
                    dates.append(d)
        paid.append(amount / r.held)
        row[f"year_cash{i}"] = paid[-1]
        row[f"ex{i}"] = ",".join(dates)
        row[f"until{i}"] = boundary
        prev = boundary
    assert prev == end
    cost = r.cost / r.held
    terminal = quotes[end] * qty / r.held
    total = sum(paid)
    mult = (terminal + total) / cost
    assert np.isclose(mult, getattr(r, f"mult{h}"), rtol=1e-9, atol=1e-10)
    row.update(
        cost_unit=cost,
        units=qty / r.held,
        terminal=terminal,
        paid=total,
        realized=total / h,
        annual_yield=100 * total / h / cost,
        weakest=100 * min(paid) / cost,
        first_half=100 * sum(paid[: h // 2]) / (h // 2) / cost,
        second_half=100 * sum(paid[h // 2 :]) / (h // 2) / cost,
        zero_year=min(paid) == 0,
        price_loss=terminal < cost,
        cash_price=total / h / YIELD,
        each_price=min(paid) / YIELD,
        required_actual=cost * (1 + RATE) ** h - total,
        return_price=(terminal + total) / (1 + RATE) ** h,
    )
    return row


def replay(z: Any, y: Any, rel: Any, raw: dict, h: int) -> Any:
    month_ends = {d[:7]: d for d in calendar(rel, "2025-12-31")}
    starts = z.join(
        y[
            [
                "filled",
                "held",
                "cost",
                *[f"{k}{h}" for k in ("trade", "end", "mult", "win", "loss", "cagr")],
            ]
        ]
    )
    rows = []
    for code, g in starts.groupby("code"):
        venue = "sh" if code.startswith("6") else "sz"
        quotes = {
            b[0]: float(b[4])
            for b in json.loads(rel.read(f"daily/{venue}.{code}.json"))["rows"]
            if b[4]
        }
        for r in g.itertuples():
            trade = getattr(r, f"trade{h}")
            row = {
                "row": r.Index,
                "h": h,
                "trade": trade if pd.notna(trade) else "未到期",
                "end": getattr(r, f"end{h}"),
                "required": r.close * (1 + RATE) ** h - h * r.dps,
                "required_stress": r.close * (1 + RATE) ** h - h * 0.5 * r.dps,
            }
            assert pd.isna(trade) == (r.year + h > 2025)
            if trade == "ok":
                row.update(held_path(r, raw[code], month_ends, quotes, h))
                row.update(
                    win=getattr(r, f"win{h}") == 100,
                    loss=getattr(r, f"loss{h}") == 100,
                    cagr=getattr(r, f"cagr{h}"),
                )
            rows.append(row)
    cols = [
        "code",
        "day",
        "filled",
        "held",
        "cost",
        "year",
        "industry",
        "income",
        "pool",
        "covered",
        "no_cap",
        "close",
        "cut_room",
        "model_price",
        "stress_price",
        "div1",
        "div2",
        "div3",
        "last1",
        "last2",
        "last3",
        "cash3",
        *MODELS,
    ]
    t = starts[cols].join(pd.DataFrame(rows).set_index("row"))
    for k in ("income", "no_cap", "pool"):
        t[k + "_spaced"] = z[k + f"_spaced{h}"]
    ok = t.trade.eq("ok")
    for name, col in [
        ("average", "annual_yield"),
        ("each", "weakest"),
        ("first", "first_half"),
        ("second", "second_half"),
    ]:
        t[name] = t[col].ge(YIELD * 100).where(ok)
    t["both"] = (t.average.eq(True) & t.win.eq(True)).where(ok)
    t["shortfall"] = (t.terminal < t.required_actual).where(ok)
    # 只替换税前现金一项，保留实际成本与期末股价，检查少派息能解释多少未达标交易。
    assumed = t.terminal + h * t.dps
    t["forecast_win"] = assumed.ge(t.cost_unit * (1 + RATE) ** h).where(ok)
    t["forecast_loss"] = assumed.lt(t.cost_unit).where(ok)
    t["stress_pass"] = t.stress_price.ge(t.close)
    assert (
        t.loc[ok, "win"].eq(t.loc[ok, "cost_unit"].le(t.loc[ok, "return_price"])).all()
    )
    assert (
        t.loc[ok, "average"]
        .eq(t.loc[ok, "cost_unit"].le(t.loc[ok, "cash_price"]))
        .all()
    )
    # 分别核对收入误差、期末市值和买入成本，禁止把损失都归因于少派息。
    t["cash_surprise"] = t.paid - h * t.dps
    t["entry_surprise"] = (t.cost_unit - t.close) * (1 + RATE) ** h
    t["exit_surprise"] = t.terminal - t.required
    assert np.allclose(
        (t.cash_surprise - t.entry_surprise + t.exit_surprise)[ok],
        (t.terminal - t.required_actual)[ok],
    )
    return t


def inspect_gaps(t: Any, rel: Any, raw: dict) -> Any:
    """用相邻两份年报的实际分配查跨界。持有期外的事件只解释时点，不补发现金。"""
    rows = []
    for code, g in t[t.income & t.zero_year.eq(True)].groupby("code"):
        annual = {}
        for v in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
            day = (v["除权除息日"] or "")[:10]
            p = v["报告期"]
            if (
                v["方案进度"] == "实施分配"
                and "2011" <= day < "2026"
                and p.endswith("12-31")
                and (v["现金分红-现金分红比例"] or 0) > 0
            ):
                year = int(p[:4])
                assert year not in annual
                annual[year] = (day, v["现金分红-现金分红比例"] / 10)
        for r in g.itertuples():
            for i in range(1, r.h + 1):
                if getattr(r, f"year_cash{i}") > 0:
                    continue
                start = r.filled if i == 1 else getattr(r, f"until{i - 1}")
                end = getattr(r, f"until{i}")
                y = r.year + i - 1
                before, cash0 = annual.get(y - 1, ("", np.nan))
                after, cash1 = annual.get(y, ("", np.nan))
                # 仅限连续两份年报在各自次年除息且分别落在窗口两边的情形。
                shifted = (
                    before.startswith(str(y))
                    and after.startswith(str(y + 1))
                    and before <= start
                    and after > end
                )
                ratio = np.nan
                if shifted:
                    factor = 1.0
                    for d, _, bonus in raw[code]:
                        if before <= d < after:
                            factor *= 1 + bonus
                    ratio = cash1 * factor / cash0
                rows.append(
                    {
                        "code": code,
                        "day": r.day,
                        "h": r.h,
                        "index": i,
                        "start": start,
                        "end": end,
                        "before": before,
                        "after": after,
                        "shifted": shifted,
                        "after_holding": shifted and after > r.end,
                        "ratio": ratio,
                        "average": r.average,
                    }
                )
    return pd.DataFrame(rows)


def summarize(t: Any) -> tuple[Any, Any]:
    rows, errors = [], []
    for h, s in t.groupby("h"):
        income = s[s.income]
        groups = [
            (k, s[s[k]])
            for k in (
                "pool",
                "pool_spaced",
                "income",
                "income_spaced",
                "no_cap",
                "no_cap_spaced",
            )
        ]
        groups.extend(
            [
                ("other", s[s.pool & ~s.income]),
                ("early", income[income.year <= 2018]),
                ("late", income[income.year > 2018]),
                ("cash3", income[income.cash3]),
                ("other_cash", income[~income.cash3]),
                ("stress_pass", income[income.stress_pass]),
                ("stress_spaced", income[income.stress_pass & income.income_spaced]),
            ]
        )
        groups.extend((f"month_{m}", g) for m, g in income.groupby(income.day.str[5:7]))
        groups.extend(
            (f"omit_{sector}", income[income.industry != sector])
            for sector in income.industry.unique()
        )
        for label, g in groups:
            a = g[g.trade.eq("ok")]
            avg = a[a.average.eq(True)]
            rows.append(
                {
                    "h": h,
                    "scope": label,
                    "starts": len(g),
                    "ok": len(a),
                    "firms": a.code.nunique(),
                    "unfilled": g.trade.eq("首笔未成").sum(),
                    "missing": g.trade.eq("缺行情").sum(),
                    "pending": g.trade.eq("未到期").sum(),
                    **{
                        k: int(a[k].sum())
                        for k in (
                            "average",
                            "each",
                            "first",
                            "second",
                            "zero_year",
                            "win",
                            "loss",
                            "both",
                            "price_loss",
                        )
                    },
                    "avg_loss": int(avg.loss.sum()),
                    "avg_zero": int(avg.zero_year.sum()),
                    "avg_weak_finish": avg.second.eq(False).sum(),
                    "halves": (a["first"].eq(True) & a.second.eq(True)).sum(),
                    "each_win": (a.each.eq(True) & a.win.eq(True)).sum(),
                    "each_loss": (a.each.eq(True) & a.loss.eq(True)).sum(),
                    "only_actual": (a.win.eq(True) & a.forecast_win.eq(False)).sum(),
                    "only_forecast": (a.win.eq(False) & a.forecast_win.eq(True)).sum(),
                    "loss_either_way": (
                        a.loss.eq(True) & a.forecast_loss.eq(True)
                    ).sum(),
                    "met_forecast": a.realized.ge(a.dps).sum(),
                    "stress": a.realized.lt(a.dps * 0.5).sum(),
                    "room": a.cut_room.median() if len(a) else np.nan,
                    "yield": a.annual_yield.median() if len(a) else np.nan,
                }
            )
            if len(a) == 0:
                continue
            for model in MODELS:
                diff = 100 * (a[model] - a.realized) / a.close
                passed = a[model].ge(YIELD * a.close)
                errors.append(
                    {
                        "h": h,
                        "scope": label,
                        "model": model,
                        "n": len(a),
                        "bias": diff.mean(),
                        "mae": diff.abs().mean(),
                        "median": diff.abs().median(),
                        "approved": passed.sum(),
                        "avg_ok": (passed & a.average.eq(True)).sum(),
                        "each_ok": (passed & a.each.eq(True)).sum(),
                        "missed": (~passed & a.average.eq(True)).sum(),
                    }
                )
    return pd.DataFrame(rows), pd.DataFrame(errors)


def cash_statements(t: Any) -> Any:
    """两例原报穿透核对。合并现金流量表的分配付息是合计数，不能当作普通股股利。"""
    # 公告编号、年、经营净流入、购建长期资产、分配付息、借款、单列债券或短融、偿还债务。
    # 只按列明项目算差额，不把所有其他筹资流入或股权融资当成借债。
    data = {
        "600023": [
            (
                "6133611",
                2018,
                "6774212687.19",
                "2091207205.08",
                "4189101211.33",
                "7141000000",
                "0",
                "8412790000",
            ),
            (
                "6133611",
                2019,
                "9027910953.58",
                "1752576338.88",
                "4232027679.44",
                "9499000000",
                "0",
                "10341756667",
            ),
            (
                "1213204417",
                2020,
                "10128263993.26",
                "3202337901.65",
                "4476191087.53",
                "5939000000",
                "0",
                "8166259687.23",
            ),
            (
                "1216648718",
                2021,
                "845659226.63",
                "4711582057.52",
                "4657227032.34",
                "16666000000",
                "0",
                "13651480708.07",
            ),
            (
                "1216648718",
                2022,
                "224071023.66",
                "5636604447.68",
                "1544501798.65",
                "43736533393.84",
                "0",
                "34114869847.45",
            ),
        ],
        "600660": [
            (
                "6157122",
                2018,
                "5807861303",
                "3591741242",
                "3303070399",
                "13264898468",
                "300000000",
                "13341532550",
            ),
            (
                "6157122",
                2019,
                "5126914831",
                "2779502262",
                "2310071663",
                "15219223239",
                "1700000000",
                "14637412694",
            ),
            (
                "1209474532",
                2020,
                "5277762139",
                "1772542963",
                "2219213537",
                "13669218052",
                "3000000000",
                "17571509456",
            ),
            (
                "1216137247",
                2021,
                "5677009641",
                "2328511864",
                "2277802231",
                "8944555505",
                "1800000000",
                "9976147237",
            ),
            (
                "1216137247",
                2022,
                "5893041655",
                "3130253387",
                "2907622437",
                "11576879866",
                "3293000000",
                "13043226475",
            ),
        ],
    }
    rows = []
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    for code, values in data.items():
        reports = {r.period.year: r for r in hist.reports(code) if r.period.month == 12}
        for doc, year, *tokens in values:
            op, buy, paid, borrow, bond, repay = map(Decimal, tokens)
            assert op == reports[year].values["cashflow"]
            # 后续披露及比较列仅作回顾。起点核对只用 2019 年报及其上年对照。
            if year <= 2019:
                assert str(reports[2019].notice) == "2020-04-28"
            rows.append(
                {
                    "code": code,
                    "document": doc,
                    "year": year,
                    "at_start": year <= 2019,
                    "operating": op,
                    "purchases": buy,
                    "distribution_interest": paid,
                    "borrow": borrow,
                    "bonds": bond,
                    "repay": repay,
                    "after_purchases": op - buy,
                    "balance": op - buy - paid,
                    "borrow_less_repay": borrow + bond - repay,
                }
            )
    pair = t[t.code.isin(data) & t.day.eq("2020-05-29") & t.h.eq(4)]
    assert len(pair) == 2 and pair.income.all() and pair.cash3.all()
    assert pair.trade.eq("ok").all()
    return pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    z, raw = freeze(x, rel)
    y = attach(x)
    t = pd.concat([replay(z, y, rel, raw, h) for h in (2, 4)], ignore_index=True)
    assert len(t) == 1134 and not t.duplicated(["day", "code", "h"]).any()
    summary, errors = summarize(t)
    gaps = inspect_gaps(t, rel, raw)
    assert (
        len(gaps.drop_duplicates(["code", "day", "h"])) == t[t.income].zero_year.sum()
    )
    core = summary[summary.scope == "income"]
    assert core[["ok", "average", "avg_loss"]].values.tolist() == [
        [239, 193, 58],
        [169, 125, 28],
    ]
    DEST.mkdir(parents=True, exist_ok=True)
    for name, table in [
        ("cases", t),
        ("summary", summary),
        ("errors", errors),
        ("gaps", gaps),
        ("statements", cash_statements(t)),
    ]:
        table.to_csv(DEST / f"{name}.csv", index=False)
    print(
        summary[summary.scope.isin(["income", "income_spaced", "no_cap"])].to_string(
            index=False
        )
    )


if __name__ == "__main__":
    main()
