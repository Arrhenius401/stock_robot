"""沿用原实验纯判定函数，重建同业。先固定分组，再使用收益。"""

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

BASE = Path("tmp/a1/thesis/five")
OUT = Path("tmp/research/investment")
KEY = ["code", "day"]
CELL = ["day", "industry"]
NAMES = ["growth", "value", "income", "turn", "cycle"]


def read(file: Path) -> Any:
    """读取冻结实验的动态列，按字符串保留代码的前导零。"""
    return pd.read_csv(file, dtype={"code": str})


# 原脚本引用旧包路径，只保留冻结版本的判定与同业函数。完整基准输出须逐列复现。
GROUP = CELL
RATES = [5, 8, 10, 15]
PRIORITY = ["cycle", "turn", "income", "growth", "value"]


def median_other(g):
    a = g.to_numpy(float)
    valid = np.isfinite(a)
    ordered = np.sort(a[valid])
    n = len(ordered) - valid.astype(int)
    if len(ordered) < 5:
        return np.full(len(a), np.nan)
    idx = np.searchsorted(ordered, a)

    def pick(j):
        return ordered[np.minimum(j + (idx <= j).astype(int), len(ordered) - 1)]

    return np.where(n >= 5, (pick(n // 2) + pick((n - 1) // 2)) / 2, np.nan)


def classify(x: Any):
    up = x.p0.gt(x.p1)
    down = x.p1.lt(x.p2)
    pos = x.p0.gt(0)
    x["ape"] = (x.close * x.shares / x.p0).where(pos)
    x["quality"] = x[["r0", "r1", "r2"]].mean(axis=1)
    for col in ["pe0", "pb0", "ape", "r0", "quality"]:
        if col in ["pe0", "pb0"]:
            x[col] = x[col].where(x[col].gt(0))
        x["ref_" + col] = x.groupby(GROUP)[col].transform(median_other)
    for col, flag in [("decline", down), ("rise", up)]:
        x[col] = (
            flag.groupby([x.day, x.industry]).transform("sum") - flag.astype(int)
        ) / (x.groupby(GROUP).code.transform("size") - 1)
    x["quarter"] = x.qa.gt(x.ya) & x.qb.gt(x.yb)
    x["regular"] = x[["div1", "div2", "div3"]].min(axis=1).gt(0)
    x["annual"] = x[["div1", "div2", "div3"]].mean(axis=1)
    x["dps"] = np.minimum(
        x.annual * x.p0 / x[["p0", "p1"]].max(axis=1), x.p0 / x.shares
    ).where(pos & x.regular, 0)
    x["yield_est"] = 100 * x.dps / x.close
    safe = pos & x.alert.eq(0)
    cash = x.c0.gt(0)
    sales = x.s0.gt(x.s1)
    x["watch_growth"] = (
        x.s1.gt(0) & x.p1.gt(0) & x.s0.ge(x.s1 * 1.1) & x.p0.ge(x.p1 * 1.2)
    )
    x["growth"] = (
        x.watch_growth & safe & x.r0.ge(x.ref_r0) & x.quality.ge(x.ref_quality)
    )
    x["value_known"] = x[["pe0", "pb0", "ref_pe0", "ref_pb0"]].notna().all(axis=1)
    x["watch_value"] = x.pe0.le(x.ref_pe0) & x.pb0.le(x.ref_pb0)
    x["value"] = x.watch_value & safe & cash
    x["watch_income"] = x.regular & (100 * x.annual >= 3 * x.close)
    x["income"] = x.watch_income & safe & x.c0.ge(x.p0) & x.yield_est.ge(3)
    x["slump"] = x.p2.gt(0) & x.p1.le(0.8 * x.p2)
    x["watch_turn"] = x.slump & up
    x["turn"] = x.watch_turn & safe & sales & x.quarter & cash
    x["weak_base"] = x.decline.gt(0.5) & up
    x["watch_cycle"] = x.weak_base & x.rise.gt(0.5)
    x["cycle"] = x.watch_cycle & safe & sales & cash
    x["hits"] = x[PRIORITY].sum(axis=1)
    x["primary"] = np.select([x[k] for k in PRIORITY], PRIORITY, default="none")
    x["median_p"] = x[["p0", "p1", "p2"]].median(axis=1)
    x["base"] = np.minimum(x.p0, x.median_p).where(pos & x.median_p.gt(0))
    x["endpoint"] = x.base / x.shares * x.ref_ape
    x["any_core"] = x.hits.gt(0)
    for h in (2, 4):
        total = x.endpoint + h * x.dps
        x[f"stress{h}"] = 100 * ((0.49 * x.endpoint + h * x.dps * 0.5) / x.close - 1)
        x[f"optimistic{h}"] = 100 * ((1.44 * x.endpoint + h * x.dps) / x.close - 1)
        x[f"center{h}"] = 100 * (total / x.close - 1)
        for r in RATES:
            x[f"ref{h}_{r}"] = total / (1 + r / 100) ** h
        x[f"margin{h}"] = 100 * (1 - x.close / x[f"ref{h}_8"])
        x[f"test{h}"] = x.any_core & x[f"margin{h}"].ge(0)
        x[f"decision{h}"] = np.select(
            [x.alert.eq(1), ~x.any_core, x.endpoint.isna(), x[f"test{h}"]],
            ["经营预警", "依据不足", "无法估价", "测算达标"],
            default="价格未达标",
        )
    return x


def paired(z, h):
    col = f"net{h}"
    g = z[z.any_core & z.endpoint.notna()]
    cells = g.groupby(["year", *CELL, f"test{h}"])[col].mean().unstack()
    diff = (cells[True] - cells[False]).dropna()
    annual = diff.groupby(level=[0, 1]).mean().groupby(level=0).mean()
    # 与原研究一致，按起始年份做循环区块抽样，短序列只作描述。
    v = annual.to_numpy()
    rng = np.random.default_rng(241217)
    i = rng.integers(0, len(v), (5000, (len(v) + h - 1) // h, 1))
    samples = v[(i + np.arange(h)) % len(v)].reshape(5000, -1)[:, : len(v)].mean(axis=1)
    return {
        "cells": len(diff),
        "years": len(v),
        "mean": v.mean(),
        "low": np.quantile(samples, 0.025),
        "high": np.quantile(samples, 0.975),
    }


def spaced(z, h):
    # 先按时间保留首个有价信号，再跨过整个窗口。两组共用同一去重过程，未成交也占一个窗口。
    keep = []
    for _, g in z.sort_values("day").groupby("code"):
        until = ""
        for r in g.itertuples():
            if r.day > until:
                keep.append(r.Index)
                until = getattr(r, "end" + str(h))
    return z.loc[keep]


def summarize(results, scenario, h, k, g):
    live = g[g[f"end{h}"].notna()]
    perf = live[f"cagr{h}"].dropna()
    results.append(
        {
            "scenario": scenario,
            "h": h,
            "group": k,
            "n": len(g),
            "eligible": len(live),
            "unfilled": live[f"trade{h}"].eq("首笔未成").sum(),
            "missing": live[f"trade{h}"].eq("缺行情").sum(),
            "done": len(perf),
            "firms": live.loc[perf.index, "code"].nunique(),
            "hit": perf.ge(8).sum(),
            "win": 100 * perf.ge(8).mean(),
            "loss": 100 * perf.lt(0).mean(),
            "median": perf.median(),
        }
    )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    signals = read(BASE / "signals.csv")
    original = read(BASE / "outcomes.csv")
    audit = read(OUT / "versions.csv")
    x = signals.merge(audit, on=KEY + ["period"], validate="1:1")
    assert len(x) == 6070
    outcomes = original[KEY + [k for k in original.columns if k not in signals]]
    results = []
    pairs = []
    changes = []
    counts = []
    for name, mask in {
        "base": x.day.notna(),
        "strict": x.strict,
        "reduced": x.reduced_ok,
        "latest": x.latest_ok,
        "older": x.old_ok,
        "trading": x.trading,
        "both": x.old_ok & x.trading,
    }.items():
        # 沿用原来最后一道分组门槛。上游原始行业覆盖率在原 9000 个起点中计算。
        a = x[mask].copy()
        a = a[a.groupby(CELL).code.transform("size") >= 6].copy()
        counts.append(
            {
                "scenario": name,
                "before": mask.sum(),
                "rows": len(a),
                "cells": a.groupby(CELL).ngroups,
            }
        )
        if a.empty:
            continue
        # 截断至原始信号输入，避免保留任何旧同业中位数及旧判定。
        calc = classify(a.loc[:, :"div3"].copy())
        if name == "base":
            pd.testing.assert_frame_equal(
                calc, signals, check_exact=False, atol=1e-8, rtol=1e-10
            )
        else:
            delta = calc[KEY].copy()
            delta["scenario"] = name
            for col in NAMES + ["any_core", "test2", "test4"]:
                delta[col] = calc[col].astype(int) - a[col].astype(int)
            delta["ref_change"] = ~np.isclose(
                calc.ref4_8, a.ref4_8, equal_nan=True, rtol=1e-10
            )
            changes.append(delta)
        y = calc.merge(outcomes, on=KEY, validate="1:1")
        for h in [2, 4]:
            p = paired(y, h)
            if name == "base":
                old = read(BASE / "paired.csv")
                expected = old[
                    (old.group == "any_price")
                    & (old.h == h)
                    & (old.metric == f"net{h}")
                ].iloc[0]
                assert all(np.isclose(v, expected[k]) for k, v in p.items())
            pairs.append(dict(scenario=name, h=h, **p))
            for k in [*NAMES, "any_core"]:
                summarize(results, name, h, k, y[y[k]])
                summarize(results, name, h, k + "_pass", y[y[k] & y[f"test{h}"]])
            priced = y[y.any_core & y.endpoint.notna()]
            sampled = spaced(priced[priced[f"end{h}"].notna()], h)
            for prefix, group in [("", priced), ("spaced_", sampled)]:
                for flag in [True, False]:
                    summarize(
                        results,
                        name,
                        h,
                        prefix + ("pass" if flag else "fail"),
                        group[group[f"test{h}"] == flag],
                    )
    print(pd.DataFrame(counts))
    for fn, t in [
        ("coverage", pd.DataFrame(counts)),
        ("sensitivity", pd.DataFrame(results)),
        ("pairs", pd.DataFrame(pairs)),
        ("changes", pd.concat(changes)),
    ]:
        t.to_csv(OUT / (fn + ".csv"), index=False)
