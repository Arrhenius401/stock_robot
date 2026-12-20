"""研究 P2-C。分开检验公司扣非利润、每股盈利、固定倍数情景和实际投资回报。"""

import json
from datetime import date
from decimal import Decimal
from math import prod
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import ROOT, FinancialHistory, Release, offset
from effects import OUT
from intrinsic import (
    DISCOUNT,
    TERMINAL_GROWTH,
    TERMINAL_ROE,
    annual_data,
    stable_multiple,
)
from p2 import attach, inputs, spaced
from p2_bridge import TARGET, holdings
from p2_capital import load_events, select
from p2_safety import matches, rolling

DEST = OUT / "p2_reinvestment"
PINS = Path(__file__).with_name("p2_reinvestment_inputs.json")
FOOD = "食品饮料"
TECH = "计算机"
EXIT = stable_multiple(DISCOUNT, TERMINAL_GROWTH, TERMINAL_ROE)


def distributions(rel: Any, code: str, ev: Any, audit: list) -> list:
    """股息按除权日计。另查分红表股本能否直接匹配报告期末，不能据此补股数。"""
    rows = []
    for v in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
        if v["方案进度"] != "实施分配":
            continue
        period = v["报告期"][:10]
        if "2010-12-31" <= period <= "2025-12-31" and period.endswith("12-31"):
            old = ev[ev.effective <= period]
            if len(old):
                last = old.iloc[-1]
                audit.append(
                    (
                        code,
                        period,
                        last.effective,
                        last["count"],
                        v["总股本"],
                        v["除权除息日"],
                    )
                )
        d = v["除权除息日"]
        if d and "2010" <= d < "2026":
            amount, bonus = v["现金分红-现金分红比例"], v["送转股份-送转总比例"]
            assert amount is not None or bonus is not None
            rows.append(
                (d[:10], (amount or 0) / 10, (bonus or 0) / 10, v["最新公告日期"] or "")
            )
    assert len(rows) == len({r[0] for r in rows})
    return sorted(rows)


def starting(r: Any, ev: Any, reports: dict, actions: list, annual: bool) -> dict:
    """三段连续滚动归母利润按各期末股本折算，送转统一到观察日每股。"""
    day, period = date.fromisoformat(r.day), date.fromisoformat(r.period)
    item, late = select(ev, r.day)
    assert item["count"] == item.listed + item.locked > 0
    a = reports[period]
    result = {
        "row": r.Index,
        "known": item["count"],
        "effective": item.effective,
        "notice": item.notice,
        "late": late,
        "mixed": item.listed != item.float_a,
        "parent": rolling(reports, a, 0, "profit", day),
    }
    if result["mixed"] or late or r.p0 <= 0:
        return result
    result["eps"] = r.p0 / item["count"]
    if annual:
        period = date(r.year - 1, 12, 31)
        if period not in reports or r.annual_year != r.year - 1:
            return result
        a = reports[period]
    result["window_end"] = str(period)
    begin = str(offset(period, -12))
    if ev[ev.effective.between(begin, r.day)].reason.str.contains("配股").any():
        result["window_gap"] = "历史配股"
        return result
    visible = [
        (d, p, b) for d, p, b, n in actions if begin < d <= r.day and n and n < r.day
    ]
    if len(visible) != sum(begin < d <= r.day for d, *_ in actions):
        result["window_gap"] = "实施公告不可见"
        return result

    def factor(since: str, inclusive: bool = False) -> float:
        return prod(
            1 + b for d, _, b in visible if d > since or (inclusive and d == since)
        )

    profits = []
    for i in range(3):
        q = str(offset(period, -4 * i))
        # 必须有对应报告期的股数，且起点之前已公告，不能用最近一期代替。
        old = ev[(ev.effective == q) & (ev.notice < r.day)]
        if old.empty or old.iloc[0].listed != old.iloc[0].float_a:
            result["window_gap"] = f"{q} 单一股类股数不可核对"
            return result
        assert old.iloc[0]["count"] == old.iloc[0].listed + old.iloc[0].locked > 0
        amount = rolling(reports, a, -i, "profit", day)
        unit = amount / old.iloc[0]["count"] / factor(q)
        result[f"parent_eps{i}"] = unit
        profits.append(unit)
    # 当日除息按除权前一股发放，折到当前每股时应计入当天的送转。
    paid = sum(p / factor(d, True) for d, p, _ in visible if d <= str(period))
    total = sum(profits)
    result.update(
        profits=total,
        distributed=paid,
        retained=total - paid,
        retention=1 - paid / total if total > 0 else np.nan,
    )
    return result


def predict(t: Any) -> None:
    """预测只使用起点可见资料。固定倍数与固定终值假设分别反推所需盈利。"""
    t["pe_check"] = t.close * t.known / t.parent.where(t.parent.gt(0))
    t["aligned"] = (t.pe_check - t.pe0).abs().le(1e-6)
    t["multiple"] = t.close / t.eps
    t["yield3"] = t.distributed / 3 / t.close
    valid = t.retention.between(0, 1) & t.roe3.ge(0)
    t["projected_g"] = (t.roe3 * t.retention).where(valid)
    t["forecast"] = t.eps * (1 + t.projected_g) ** 4
    t["forecast_exit"] = (t.close * TARGET - 4 * t.distributed / 3) / t.forecast
    for name, m in [("fixed", t.multiple), ("stable", EXIT)]:
        required = (t.close * TARGET - 4 * t.distributed / 3) / m
        t[f"need_{name}"] = required.where(t.eps.notna())
        t[f"growth_{name}"] = (required.where(required.gt(0)) / t.eps) ** 0.25 - 1


def ending(r: Any, ev: Any, reports: dict, bars: dict) -> dict:
    """按实际购得股数追踪每股权益。终点损失盈利能力时没有可比的正倍数估价。"""
    end, late = select(ev, r.end4)
    assert end["count"] == end.listed + end.locked > 0
    rights = (
        ev[ev.effective.between(r.filled, r.end4)].reason.str.contains("配股").any()
    )
    units = r.terminal / float(bars[r.end4][4])
    assert np.isclose(units * r.held, round(units * r.held), rtol=0, atol=1e-6)
    assert np.isclose((r.terminal + r.paid) * r.held / r.cost, r.mult4, rtol=1e-9)
    target = offset(date.fromisoformat(r.period), 16)
    visible = all(
        q in reports
        and reports[q].notice is not None
        and str(reports[q].notice) < r.end4
        for q in (target, offset(target, -target.month // 3), offset(target, -4))
    )
    valid = visible and not late and not rights and end.listed == end.float_a
    return {
        "row": r.Index,
        "units": units,
        "end_shares": end["count"],
        "end_notice": end.notice,
        "end_effective": end.effective,
        "end_late": late,
        "rights": rights,
        "visible": visible,
        "end_mixed": end.listed != end.float_a,
        "actual_eps": r.fp4 * units / end["count"] if valid else np.nan,
    }


def evaluate(t: Any) -> None:
    t["profit_up"] = t.fp4.gt(t.p0).where(t.fp4.notna())
    t["eps_up"] = t.actual_eps.gt(t.eps).where(t.actual_eps.notna())
    t["reversal"] = (t.profit_up != t.eps_up).where(t.actual_eps.notna())
    t["negative"] = t.actual_eps.le(0).where(t.actual_eps.notna())
    # 分母采用当时股价，避免将极低或负的期末利润放进误差分母。
    t["model_error"] = 100 * (t.forecast - t.actual_eps).abs() / t.close
    t["flat_error"] = (100 * (t.eps - t.actual_eps).abs() / t.close).where(
        t.forecast.notna()
    )
    t["better"] = t.model_error.lt(t.flat_error).where(t.model_error.notna())
    t["growth_delta"] = (t.actual_eps - t.eps) / t.retained.where(t.retained.gt(0))
    for name in ("fixed", "stable"):
        need = t[f"need_{name}"]
        t[f"enough_{name}"] = t.actual_eps.ge(need).where(
            need.notna() & t.actual_eps.notna()
        )
    t["cost_unit"] = t.cost / t.held
    t["same"] = (
        t.multiple * t.actual_eps.where(t.actual_eps.gt(0)) + t.paid
    ) / t.cost_unit
    t["same_win"] = t.same.ge(TARGET).where(t.same.notna())
    t["real_win"] = t.mult4.ge(TARGET).where(t.same.notna())
    t["required_exit"] = (t.cost_unit * TARGET - t.paid) / t.actual_eps.where(
        t.actual_eps.gt(0)
    )
    t["actual_exit"] = t.terminal / t.actual_eps.where(t.actual_eps.gt(0))
    good = t.same.notna()
    assert (
        t.loc[good, "required_exit"]
        .le(t.loc[good, "multiple"])
        .equals(t.loc[good, "same"].ge(TARGET))
    )
    assert (
        t.loc[good, "required_exit"]
        .le(t.loc[good, "actual_exit"])
        .equals(t.loc[good, "win4"].eq(100))
    )


def summarize(t: Any) -> Any:
    rows = []
    for sector, g in t.groupby("industry"):
        for scope, z in [
            ("all", g),
            ("spaced", g[g.spaced]),
            ("aligned", g[g.aligned]),
            ("early", g[g.year <= 2018]),
            ("late", g[g.year > 2018]),
            ("may", g[g.day.str[5:7].eq("05")]),
            ("sep", g[g.day.str[5:7].eq("09")]),
            ("nov", g[g.day.str[5:7].eq("11")]),
        ]:
            for band, s in [("all", z), *z.groupby("band", observed=True)]:
                positive = s[s.p0.gt(0)]
                modeled = s.dropna(subset=["model_error"])
                rows.append(
                    {
                        "industry": sector,
                        "scope": scope,
                        "band": str(band),
                        "n": len(s),
                        "firms": s.code.nunique(),
                        "company": positive.profit_up.count(),
                        "up": positive.profit_up.sum(),
                        "owner": s.actual_eps.count(),
                        "owner_up": s.eps_up.sum(),
                        "changes": s.reversal.sum(),
                        "negative": s.negative.sum(),
                        "model": len(modeled),
                        "companies": modeled.code.nunique(),
                        "model_error": modeled.model_error.median()
                        if len(modeled)
                        else np.nan,
                        "flat_error": modeled.flat_error.median()
                        if len(modeled)
                        else np.nan,
                        "better": modeled.better.sum(),
                        "fixed": s.enough_fixed.sum(),
                        "stable": s.enough_stable.sum(),
                        "required": s.enough_fixed.count(),
                        "priced": s.same.count(),
                        "fixed_win": s.same_win.sum(),
                        "real_win": s.real_win.sum(),
                    }
                )
    table = pd.DataFrame(rows)
    for column in (
        "up",
        "owner_up",
        "changes",
        "negative",
        "better",
        "fixed",
        "stable",
        "fixed_win",
        "real_win",
    ):
        table[column] = table[column].astype(int)
    return table


def paired(z: Any, y: Any) -> tuple[Any, Any]:
    """复用 P2-A 的同日同行对照。先配对和去重，再要求双方相应结果可观察。"""
    mask = z.p0.gt(0) & z.alert.eq(0) & z.roe3.notna()
    pairs = []
    for price in (False, True):
        pool = mask & z.pe0.gt(0) if price else mask
        side = z.loc[pool, "roe3"].ge(0.2)
        p = matches(z, side, "high_roe", price=price)
        print("paired pool / high / pairs", price, len(side), int(side.sum()), len(p))
        pairs.append(p)
    p = pd.concat(pairs, ignore_index=True)
    outcomes = z[["roe3", "r0", "quality", "d0", "pe0", "future_roe4"]].copy()
    outcomes["profit_up"] = 100 * y.fp4.gt(y.p0).astype(float).where(y.fp4.notna())
    outcomes["future_roe4"] *= 100
    assert y.trade4.isna().equals(y.year.gt(2021))
    outcomes["trade"] = y.trade4.fillna("未到期")
    for k in ("win4", "loss4", "cagr4"):
        outcomes[k] = y[k].where(y.trade4.eq("ok"))
        # 只做一次买入尝试的敏感性核对。首笔未成交保留零息现金，行情缺失仍未知。
        outcomes["cash_" + k] = outcomes[k].mask(y.trade4.eq("首笔未成"), 0.0)
    for col in ("left", "right"):
        p = p.join(outcomes.loc[p[col]].reset_index(drop=True).add_prefix(col + "_"))
    assert p.left_roe3.ge(0.2).all() and p.right_roe3.lt(0.2).all()
    rows = []
    for price, group in p.groupby("price"):
        for scope, g in [
            ("all", group),
            ("spaced", group[group.spaced]),
            *group.groupby("era"),
        ]:
            for metric in (
                "profit_up",
                "future_roe4",
                "win4",
                "loss4",
                "cagr4",
                "cash_win4",
                "cash_loss4",
                "cash_cagr4",
            ):
                a, b = "left_" + metric, "right_" + metric
                s = g.dropna(subset=[a, b])
                delta = s[a] - s[b]
                omit = pd.Series(
                    [delta[s.industry.ne(i)].mean() for i in s.industry.unique()]
                )
                rows.append(
                    {
                        "price": price,
                        "scope": scope,
                        "metric": metric,
                        "pairs": len(g),
                        "n": len(s),
                        "industries": s.industry.nunique(),
                        "days": s.day.nunique(),
                        "high": s[a].mean(),
                        "other": s[b].mean(),
                        "gap": delta.mean(),
                        "median_gap": delta.median(),
                        "larger": delta.gt(0).sum(),
                        "smaller": delta.lt(0).sum(),
                        "date_equal": delta.groupby(s.day).mean().mean(),
                        "omit_min": omit.min(),
                        "omit_max": omit.max(),
                    }
                )
    return p, pd.DataFrame(rows)


def issuance(t: Any) -> Any:
    """泸州老窖原报核对。后续公告只用于追溯资金，不能用于起点预测或推定项目利润。"""
    r = t[t.code.eq("000568") & t.day.eq("2014-05-30")].iloc[0]
    assert r.units == 1 and r.end_shares - r.known == 62500000
    # 2018-12-29 公告 1205698255 第 1、2 页，单位元。到账额仍需扣验资费。
    gross = 62500000 * 48
    net = 2953035000 - 300000
    spent = Decimal("930747680.45")
    balance = net - spent - Decimal("2604.37") + Decimal("95464947.42")
    assert (
        gross == 3000000000
        and net == 2952735000
        and balance == Decimal("2117449662.60")
    )
    # 年报 1204601047、1213196184 的一期募集资金使用表以万元列示。
    used_2017 = Decimal("59314.6") * 10000
    used_2021 = Decimal("309458.29") * 10000
    assert round(100 * used_2017 / net, 2) == Decimal("20.09")
    assert round(100 * used_2021 / net, 2) == Decimal("104.80")
    # 新发行股数乘原每股盈利只给出维持原水平的算术门槛，不是项目收益要求。
    hurdle = r.eps * (r.end_shares - r.known)
    change = r.fp4 - r.p0
    assert np.isclose(hurdle - change, (r.eps - r.actual_eps) * r.end_shares)
    return pd.DataFrame(
        [
            {
                "code": r.code,
                "day": r.day,
                "end": r.end4,
                "gross": gross,
                "net": net,
                "used_2017": used_2017,
                "used_201811": spent,
                "balance_201811": balance,
                "used_2021": used_2021,
                "profit_needed": hurdle,
                "profit_change": change,
                "shortfall": hurdle - change,
            }
        ]
    )


def main() -> None:
    x = inputs()
    z = x.join(annual_data(x)[["annual_year", "roe0", "roe1", "roe2", "future_roe4"]])
    z["roe3"] = (
        z[["roe0", "roe1", "roe2"]]
        .median(axis=1, skipna=False)
        .where(z.annual_year.eq(z.year - 1))
    )
    z["band"] = pd.cut(z.roe3, [-np.inf, 0, 0.08, 0.12, 0.2, np.inf], right=False)
    y = attach(x)
    pairs, comparisons = paired(z, y)
    z = z[z.industry.isin([FOOD, TECH])].copy()
    assert z.industry.value_counts().to_dict() == {TECH: 393, FOOD: 335}
    z["spaced"] = z.index.isin(spaced(z, 4).index)
    tech = load_events(False)
    food = load_events(False, pins_file=PINS, expected=(119, 2))
    # 用原公告核对非公开发行和送股。两者对原股东持股数量的影响不同。
    for code, day, before, after in [
        ("000568", "2017-09-14", 1402252476, 1464752476),
        ("600519", "2015-07-17", 1141998000, 1256197800),
    ]:
        ev = food[food.code.eq(code)]
        assert ev.loc[ev.effective.lt(day), "count"].iloc[-1] == before
        assert select(ev, day)[0]["count"] == after
    assert set(tech.code) == set(z[z.industry.eq(TECH)].code)
    assert set(food.code) <= set(z[z.industry.eq(FOOD)].code)
    events = pd.concat([tech, food], ignore_index=True)
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    reports = {
        code: {r.period: r for r in hist.reports(code)} for code in events.code.unique()
    }
    # 两种留存窗口共用起点、交易和后续盈利，只有估计留存时使用的期间不同。
    rows, annual_rows, checks = [], [], []
    for code, g in z[z.code.isin(reports)].groupby("code"):
        ev = events[events.code.eq(code)]
        actions = distributions(rel, code, ev, checks)
        for r in g.itertuples():
            rows.append(starting(r, ev, reports[code], actions, False))
            annual_rows.append(starting(r, ev, reports[code], actions, True))
    audit = pd.DataFrame(
        checks,
        columns=["code", "period", "effective", "period_count", "div_count", "ex_date"],
    )
    audit["match"] = audit.period_count.eq(audit.div_count)
    audit["industry"] = np.where(audit.code.isin(tech.code), TECH, FOOD)
    print(audit.groupby("industry").match.agg(["size", "sum"]))
    keep = [
        "code",
        "day",
        "year",
        "industry",
        "period",
        "close",
        "pe0",
        "p0",
        "annual_year",
        "roe3",
        "band",
        "spaced",
        "future_roe4",
    ]
    t = z[keep].join(pd.DataFrame(rows).set_index("row"))
    annual = z[keep].join(pd.DataFrame(annual_rows).set_index("row"))
    assert t.eps.equals(annual.eps)
    predict(t)
    predict(annual)
    start_columns = list(t.columns)
    t = t.join(
        y[
            [
                "trade4",
                "fp4",
                "end4",
                "held",
                "filled",
                "cost",
                "cagr4",
                "mult4",
                "win4",
                "loss4",
            ]
        ]
    )
    ok = t[t.trade4.eq("ok") & t.eps.notna()]
    t = t.join(holdings(ok))
    ends = []
    for code, g in t.loc[ok.index].groupby("code"):
        exchange = "sh" if code.startswith("6") else "sz"
        bars = {
            v[0]: v
            for v in json.loads(rel.read(f"daily/{exchange}.{code}.json"))["rows"]
        }
        ev = events[events.code.eq(code)]
        for r in g.itertuples():
            ends.append(ending(r, ev, reports[code], bars))
    t = t.join(pd.DataFrame(ends).set_index("row"))
    annual = annual.join(t.drop(columns=start_columns))
    evaluate(annual)
    evaluate(t)
    assert len(t) == 728 and not t.duplicated(["code", "day"]).any()
    stats = summarize(t)
    yearly = summarize(annual)
    DEST.mkdir(parents=True, exist_ok=True)
    for name, df in [
        ("cases", t),
        ("payout_check", audit),
        ("summary", stats),
        ("annual", annual),
        ("annual_summary", yearly),
        ("pairs", pairs),
        ("comparisons", comparisons),
        ("issuance", issuance(annual)),
        ("food_events", food),
    ]:
        df.to_csv(DEST / f"{name}.csv", index=False)
    print(yearly[yearly.band == "all"].to_string(index=False))


if __name__ == "__main__":
    main()
