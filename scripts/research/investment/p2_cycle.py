"""研究 P2-D 周期修复。冻结同行和估值假设，分开检验经营恢复、价格条件与持股回报。"""

from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from audit import ROOT, FinancialHistory
from effects import CELL, KEY, OUT, median_other
from p2 import attach, inputs, spaced
from p2_bridge import TARGET, holdings
from p2_safety import rolling

DEST = OUT / "p2_cycle"
MODELS = ("current", "mid3", "mid5", "low", "high")


def histories(x: Any) -> Any:
    """同季滚动利润。adj4、parent4 是起点前四年，fp4 才是四年后。"""
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    rows = []
    for code, z in x.groupby("code"):
        reports = {r.period: r for r in hist.reports(code)}
        for r in z.itertuples():
            day = date.fromisoformat(r.day)
            anchor = reports[date.fromisoformat(r.period)]
            a = {"row": r.Index}
            for field, stem in [("adjusted", "adj"), ("profit", "parent")]:
                for i in range(5):
                    a[stem + str(i)] = rolling(reports, anchor, -i, field, day)
            rows.append(a)
    t = x.join(pd.DataFrame(rows).set_index("row"))
    for i in range(3):
        np.testing.assert_allclose(t[f"adj{i}"], t[f"p{i}"], rtol=1e-10, atol=0.01)
    for stem in ("adj", "parent"):
        p = t[[stem + str(i) for i in range(5)]]
        t[stem + "_current"] = p.iloc[:, 0]
        t[stem + "_mid3"] = p.iloc[:, :3].median(axis=1, skipna=False)
        t[stem + "_mid5"] = p.median(axis=1, skipna=False)
        t[stem + "_low"] = p.min(axis=1, skipna=False)
        t[stem + "_high"] = p.max(axis=1, skipna=False)
    return t


def others(x: Any, flag: Any) -> Any:
    """保留起点同行全体，目标公司从计数中扣掉。"""
    return flag.groupby([x.day, x.industry]).transform("sum") - flag.astype(int)


def freeze(x: Any) -> Any:
    """独立重建起点同业集合和价格情景，之后才加入实际收益和经营结果。"""
    comparable = (
        x.p0.gt(0)
        & x.alert.eq(0)
        & x.p0.gt(x.p1)
        & x.s0.gt(x.s1)
        & x.c0.gt(0)
        & x.decline.gt(0.5)
    )
    assert x.cycle.equals(comparable & x.rise.gt(0.5))
    cols = [
        *KEY,
        "period",
        "industry",
        "year",
        "era",
        "cycle",
        "hits",
        "value",
        "growth",
        "turn",
        "income",
        "slump",
        "s0",
        "p0",
        "p1",
        "p2",
        "decline",
        "rise",
        "close",
        "pe0",
        "ref_pe0",
        "annual",
        "regular",
    ]
    t = histories(
        x.loc[comparable.groupby([x.day, x.industry]).transform("any"), cols].copy()
    )
    t["pool"] = comparable.loc[t.index]
    t["peers"] = t.groupby(CELL).code.transform("size") - 1
    t["own"] = t.p1.lt(t.p2) & t.p0.gt(t.p1)
    t["shared"] = others(t, t.own)
    t["same"] = t.shared * 2 > t.peers
    t["own_repaired"] = t.own & t.p0.ge(t.p2) & t.p0.gt(0)
    t["prior_low"] = t.p1.le(t.adj_low).where(t.own & t.adj_low.notna())
    t["restored0"] = others(t, t.own_repaired)
    t["majority0"] = t.restored0 * 2 > t.peers
    # 不用股本列，不用普通 PE 反推股数。仅作股数和盈利口径不变的情景估计。
    # 退出倍数固定为观察日其他同行普通 PE 中位数，保留同一组对照以隔离盈利假设。
    peer = t.groupby(CELL).pe0.transform(median_other)
    np.testing.assert_allclose(peer, t.ref_pe0, equal_nan=True)
    t["bad_group"] = (
        (t.pe0.gt(0) & ~t.parent0.gt(0)).groupby([t.day, t.industry]).transform("any")
    )
    t["need"] = TARGET * t.pe0 / t.ref_pe0
    t["need_cash"] = (
        (TARGET - 4 * t.annual.where(t.regular, 0.0) / t.close) * t.pe0 / t.ref_pe0
    )
    for name in MODELS:
        value = t["parent_" + name]
        t["factor_" + name] = value.where(value.gt(0)) / t.parent0.where(
            t.parent0.gt(0)
        )
        rate = t["factor_" + name] / t.need
        t["price_" + name] = t.close * rate
        t["pass_" + name] = rate.ge(1).where(rate.notna())
    # 另看给全组都按五年中位归母利润计价后，同行中位数是否改变相对结论。
    t["scaled"] = t.pe0 / t.factor_mid5
    t["pe_match"] = t.pe0.where(t.scaled.notna())
    t["ref_match"] = t.groupby(CELL).pe_match.transform(median_other)
    t["ref_scaled"] = t.groupby(CELL).scaled.transform(median_other)
    t["both_mid5"] = t.ref_scaled / t.scaled / TARGET
    t["own_mid5"] = t.ref_match / t.scaled / TARGET
    t["price_both"] = t.close * t.both_mid5
    t["price_matched"] = t.close * t.own_mid5
    assert t.both_mid5.notna().equals(t.own_mid5.notna())
    t["spaced"] = t.index.isin(spaced(t[t.cycle], 4).index)
    assert t.pool.sum() == 318 and t.cycle.sum() == 192
    assert t.loc[t.cycle, ["own", "slump", "same"]].sum().tolist() == [80, 43, 109]
    return t


def outcomes(t: Any, y: Any) -> tuple[Any, Any]:
    """同期原同行回到下跌前水平且盈利才记恢复。缺结果同时给出最宽和最窄计数。"""
    t = t.join(
        y[
            [
                "fp1",
                "fp2",
                "fp4",
                "trade4",
                "mult4",
                "cagr4",
                "win4",
                "loss4",
                "filled",
                "held",
                "end4",
                "cost",
            ]
        ]
    )
    for h in (2, 4):
        future = t[f"fp{h}"]
        back = t.own & future.ge(t.p2) & future.gt(0)
        lower = others(t, back)
        upper = lower + others(t, t.own & future.isna())
        t[f"restored{h}"] = lower
        t[f"possible{h}"] = upper
        yes = 2 * lower > t.peers
        known = (yes | (2 * upper <= t.peers)) & t.year.le(2025 - h)
        t[f"majority{h}"] = yes.where(known)
        t[f"self{h}"] = back.where(t.own & future.notna())
    z = t[t.pool].copy()
    ok = z.trade4.eq("ok")
    assert z.trade4.isna().equals(z.year.gt(2021))
    z = z.join(holdings(z[ok]))
    z["cost_unit"] = z.cost / z.held
    np.testing.assert_allclose(
        z.loc[ok, "mult4"], ((z.terminal + z.paid) / z.cost_unit)[ok]
    )
    z["up"] = z.fp4.gt(z.p0).where(z.fp4.notna())
    z["red"] = z.fp4.le(0).where(z.fp4.notna())
    z["win"] = z.win4.eq(100).where(ok)
    z["loss"] = z.loss4.eq(100).where(ok)
    z["above_peak"] = z.fp4.ge(z.adj_high).where(z.fp4.notna() & z.adj_high.notna())
    z["below_low"] = z.fp4.lt(z.adj_low).where(z.fp4.notna() & z.adj_low.notna())
    return z, t


def scopes(z: Any) -> list:
    return [
        ("all", z),
        ("spaced", z[z.spaced]),
        ("early", z[z.year <= 2018]),
        ("late", z[z.year > 2018]),
    ]


def by_group(z: Any) -> Any:
    """保留原 P1 的完整周期组和行业回升不过半的比较组，分母随资料覆盖分别报告。"""
    rows = []
    cycle = z[z.cycle]
    for scope, s in [
        *scopes(cycle),
        ("other", z[~z.cycle]),
        ("same", cycle[cycle.same]),
        ("different", cycle[~cycle.same]),
        ("no_self", cycle[~cycle.own]),
        ("self", cycle[cycle.own]),
        ("slump", cycle[cycle.slump]),
        ("not_back", cycle[cycle.own & ~cycle.own_repaired]),
        ("already", cycle[cycle.own_repaired]),
        ("joint_back", cycle[cycle.self4.eq(True) & cycle.majority4.eq(True)]),
        ("only", cycle[cycle.hits.eq(1)]),
    ]:
        row = {
            "scope": scope,
            "n": len(s),
            "firms": s.code.nunique(),
            "cells": s.groupby(CELL).ngroups,
            "mature": s.year.le(2021).sum(),
            "pending": s.trade4.isna().sum(),
            "unfilled": s.trade4.eq("首笔未成").sum(),
            "missing": s.trade4.eq("缺行情").sum(),
            "up_loss": (s.up.eq(True) & s.loss.eq(True)).sum(),
        }
        for metric in (
            "prior_low",
            "majority0",
            "majority2",
            "majority4",
            "self2",
            "self4",
            "up",
            "red",
            "above_peak",
            "below_low",
            "win",
            "loss",
        ):
            row[metric + "_n"] = s[metric].count()
            row[metric] = int(s[metric].sum())
        rows.append(row)
    return pd.DataFrame(rows)


def operating(cycle: Any) -> Any:
    """在同一批起点比较扣非总利润误差，以起点同期收入作分母，负利润也保留。"""
    rows = []
    for h in (1, 2, 4):
        for scope, g in scopes(cycle):
            a = g.dropna(subset=["adj_mid5", f"fp{h}"])
            assert a.s0.gt(0).all()
            base = (a.adj_current - a[f"fp{h}"]).abs()
            for model in MODELS:
                diff = a["adj_" + model] - a[f"fp{h}"]
                err = 100 * diff.abs() / a.s0
                rows.append(
                    {
                        "h": h,
                        "scope": scope,
                        "model": model,
                        "n": len(a),
                        "firms": a.code.nunique(),
                        "median": err.median(),
                        "mean": err.mean(),
                        "better": (diff.abs() < base).sum(),
                        "worse": (diff.abs() > base).sum(),
                        "bias": (100 * diff / a.s0).median(),
                    }
                )
    return pd.DataFrame(rows)


def pricing(cycle: Any) -> Any:
    """低谷为负时不估价。主表限定当前、三年、五年均可比较，低谷另列覆盖。"""
    common = cycle.dropna(subset=["pass_current", "pass_mid3", "pass_mid5"])
    rows = []
    for scope, g in [
        *scopes(common),
        ("clean_sign", common[~common.bad_group]),
        ("same", common[common.same]),
        ("own", common[common.own]),
        ("only", common[common.hits.eq(1)]),
        *(
            (f"omit_{s}", common[common.industry != s])
            for s in sorted(common.industry.unique())
        ),
    ]:
        for model in (*MODELS, "dividend", "both", "matched"):
            if model == "dividend":
                flag = g.factor_mid5.ge(g.need_cash)
            elif model in ("both", "matched"):
                ratio = g.both_mid5 if model == "both" else g.own_mid5
                flag = ratio.ge(1).where(ratio.notna())
            else:
                flag = g["pass_" + model]
            for passed in (True, False):
                a = g[flag.eq(passed)]
                ok = a[a.trade4.eq("ok")]
                rows.append(
                    {
                        "scope": scope,
                        "model": model,
                        "pass": passed,
                        "n": len(a),
                        "traded": len(ok),
                        "firms": ok.code.nunique(),
                        "wins": int(ok.win.sum()),
                        "losses": int(ok.loss.sum()),
                        "median_cagr": ok.cagr4.median() if len(ok) else np.nan,
                        "profit": a.up.count(),
                        "up": int(a.up.sum()),
                    }
                )
    return pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    group = freeze(x)
    z, peers = outcomes(group, attach(x))
    cycle = z[z.cycle]
    results = by_group(z)
    assert results.loc[0, ["win_n", "win", "loss"]].tolist() == [164, 47, 66]
    errors = operating(cycle)
    prices = pricing(cycle)
    DEST.mkdir(parents=True, exist_ok=True)
    for name, table in [
        ("cases", z),
        ("peers", peers),
        ("groups", results),
        ("errors", errors),
        ("prices", prices),
    ]:
        table.to_csv(DEST / f"{name}.csv", index=False)
    print(results.iloc[:2].to_string(index=False))
    print(errors[(errors.scope == "all") & (errors.h == 4)].to_string(index=False))
    print(prices[prices.scope == "all"].to_string(index=False))


if __name__ == "__main__":
    main()
