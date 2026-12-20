"""研究 P1。根目录运行，冻结分组后才合并经营与交易标签。"""

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, Release
from effects import BASE, CELL, KEY, NAMES, OUT, classify, read
from run import verify_inputs

DEST = OUT / "p1"
RANK = ["pe0", "pb0", "quality", "r0"]
METRICS = [
    "grow1",
    "grow2",
    "red2",
    "recover",
    "repeat",
    "div_ok",
    "price_gain",
    "gain",
    "cagr",
    "win",
    "loss",
    "depth",
    "half",
    "persistent",
]


def design(x: Any) -> Any:
    """日期、行业、其他四项完全一致。只在共同盈利且无预警的可比池内配对。"""
    ranks = x.groupby(CELL)[RANK].rank(pct=True)
    eligible = x.p0.gt(0) & x.alert.eq(0) & x.value_known & ranks.notna().all(axis=1)
    rows = []
    for name in NAMES:
        others = [k for k in NAMES if k != name]
        for idx in x[eligible].groupby([*CELL, *others]).groups.values():
            a = idx[x.loc[idx, name]]
            b = idx[~x.loc[idx, name]]
            if not len(a) or not len(b):
                continue
            delta = np.abs(ranks.loc[a].to_numpy()[:, None] - ranks.loc[b].to_numpy())
            # 每项分位最多差四分之一。先选总偏差小的，同一逻辑同日不重复使用。
            edges = sorted(
                (delta[i, j].sum(), a[i], b[j], *delta[i, j])
                for i, j in zip(*np.where(delta.max(axis=2) <= 0.25), strict=True)
            )
            used = set()
            for dist, left, right, *gap in edges:
                if left in used or right in used:
                    continue
                used.update([left, right])
                rows.append((name, left, right, dist, *gap))
    return pd.DataFrame(rows, columns=["logic", "a", "b", "distance", *RANK])


def paths(x: Any) -> Any:
    """用实际投入重建日收盘含息净值。无收盘报价时不虚构日内路径。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    index = json.loads(rel.read("daily/sh.000300.json"))["rows"]
    quotes = pd.Series({r[0]: float(r[4]) for r in index})
    trend = quotes.pct_change(120, fill_method=None)
    assert x.day.map(trend).notna().all()
    x["market"] = np.where(x.day.map(trend) >= 0, "up", "down")
    records = []
    for code, g in x.groupby("code"):
        venue = "sh" if code.startswith("6") else "sz"
        raw = json.loads(rel.read(f"daily/{venue}.{code}.json"))["rows"]
        bars = {v[0]: float(v[4]) for v in raw if float(v[4] or 0) > 0}
        events = defaultdict(lambda: [0.0, 0.0])
        for ev in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
            day = (ev["除权除息日"] or "")[:10]
            if day and ev["方案进度"] == "实施分配":
                events[day][0] += (ev["现金分红-现金分红比例"] or 0) / 10
                events[day][1] += (ev["送转股份-送转总比例"] or 0) / 10
        for r in g.itertuples():
            for h in (2, 4):
                if getattr(r, f"trade{h}") != "ok":
                    continue
                end = getattr(r, f"end{h}")
                count, cash, peak, depth = r.held, 0.0, r.cost, 0.0
                calendar = quotes.loc[r.filled : end].index
                days = sorted(
                    set(calendar) | {d for d in events if r.filled < d <= end}
                )
                missing = 0
                for d in days:
                    if d > r.filled and d in events:
                        div, bonus = events[d]
                        cash += count * div
                        count += int(count * bonus + 0.5)
                    if d not in bars:
                        missing += 1
                        continue
                    wealth = count * bars[d] + cash
                    peak = max(peak, wealth)
                    depth = max(depth, 100 * (1 - wealth / peak))
                price = count * bars[end] / r.cost
                total = price + cash / r.cost
                assert abs(total - getattr(r, f"mult{h}")) < 1e-8
                records.append(
                    (
                        r.Index,
                        h,
                        100 * (price - 1),
                        100 * (total - 1),
                        100 * cash / r.cost / h,
                        depth,
                        missing,
                    )
                )
    return pd.DataFrame(
        records,
        columns=["row", "h", "price_gain", "gain", "dividend", "depth", "missing"],
    )


def labels(x: Any, path: Any, h: int) -> Any:
    z = x.join(path[path.h == h].set_index("row")).copy()
    for k in ("cagr", "win", "loss", "trade"):
        z[k] = z[f"{k}{h}"]
    z["trade"] = z.trade.fillna("未到期")
    for i in (1, 2):
        p = z[f"fp{i}"]
        z[f"grow{i}"] = (100 * p.gt(z.p0)).where(p.notna())
    z["red2"] = (100 * z.fp2.lt(0)).where(z.fp2.notna())
    z["recover"] = (100 * z.fp2.ge(z.p2)).where(z.slump & z.fp2.notna())
    z["repeat"] = (100 * (z.fp1.ge(1.2 * z.p0) & z.fs1.ge(1.1 * z.s0))).where(
        z.watch_growth & z.fp1.notna() & z.fs1.notna()
    )
    z["div_ok"] = (100 * z.dividend.ge(3)).where(z.gain.notna())
    z["half"] = (100 * z.gain.le(-50)).where(z.gain.notna())
    z["persistent"] = (100 * (z.mult2.lt(1) & z.mult4.lt(1))).where(
        z.mult2.notna() & z.mult4.notna() & (h == 4)
    )
    assert z.gain.notna().equals(z.trade.eq("ok"))
    return z


def summaries(z: Any, h: int) -> Any:
    """同一观察可进多个专项，只有 exact 内各组互斥。"""
    rows = []

    def add(kind, name, sample):
        row = {
            "h": h,
            "kind": kind,
            "name": name,
            "n": len(sample),
            "firms": sample.code.nunique(),
            "dates": sample.day.nunique(),
            "median": sample.cagr.median(),
            "worst": sample.gain.min(),
        }
        for col in METRICS:
            row[col] = sample[col].mean()
            row[col + "_n"] = sample[col].count()
        rows.append(row)

    for combo, sample in z.groupby("combo"):
        add("exact", combo, sample)
    safe = z.p0.gt(0) & z.alert.eq(0)
    improving = safe & z.p0.gt(z.p1) & z.s0.gt(z.s1) & z.c0.gt(0)
    for name in NAMES:
        sample = z[z[name]]
        add("all", name, sample)
        add("overlap", name, sample[sample.hits > 1])
        for key in ("market", "era", "industry", f"decision{h}"):
            for v, g in sample.groupby(key):
                add(key, f"{name}/{v}", g)
    # 机制对照只使用起点已知的特征，未来表现仅用于评价。
    both = z.p1.lt(z.p2) & z.p0.gt(z.p1)
    # 两次过半未必是同一批同行。逐个剔除目标企业后再取交集。
    shared = both.groupby([z.day, z.industry]).transform("sum") - both.astype(int)
    peers = z.groupby(CELL).code.transform("size") - 1
    normal = z.close * z.shares / z.base
    groups = {
        "cycle_same": (z.cycle, shared * 2 > peers),
        "cycle": (improving & z.decline.gt(0.5), z.rise.gt(0.5)),
        "cycle_self": (z.cycle, z.p1.lt(z.p2)),
        "cycle_normal": (z.cycle, z.p0.gt(z.median_p)),
        "turn": (z.watch_turn & safe, z.turn),
        "turn_base": (z.turn, z.p1.le(0)),
        "turn_loss": (
            z.watch_turn & z.p0.le(0),
            z.s0.gt(z.s1) & z.quarter & z.c0.gt(0),
        ),
        "turn_repaired": (z.turn, z.p0.ge(z.p2)),
        "value": (safe & z.watch_value, z.c0.gt(0)),
        "value_weak": (z.value, z.p0.lt(z.p1)),
        "value_normal": (
            z.value & normal.notna() & z.ref_ape.notna(),
            normal.le(z.ref_ape),
        ),
        "value_peak": (z.value, z.p0.gt(z[["p1", "p2"]].max(axis=1))),
        "growth": (safe & z.watch_growth, z.growth),
        "growth_margin": (z.growth, z.p0 * z.s1 > z.p1 * z.s0),
        "growth_cash": (z.growth, z.c0.ge(z.p0)),
        "income": (safe & z.watch_income, z.income),
        "income_cash": (
            z.income & z[["c1", "c2"]].notna().all(axis=1),
            z.c1.ge(z.p1) & z.c2.ge(z.p2) & z.p1.gt(0) & z.p2.gt(0),
        ),
    }
    for key, (pool, flag) in groups.items():
        for side in (True, False):
            subset = z[pool & flag.eq(side)]
            add("probe", f"{key}/{side}", subset)
            for era, t in subset.groupby("era"):
                add("probe_" + era, f"{key}/{side}", t)
    return pd.DataFrame(rows)


def contrast(z: Any, pairs: Any, h: int) -> tuple[Any, Any]:
    """差值一律为多一项减少一项。先剔除持有期重叠，再读取结果有效性。"""
    a, b = (z.loc[pairs[k]].reset_index(drop=True) for k in ("a", "b"))
    assert a[CELL].equals(b[CELL]) and a.hits.eq(b.hits + 1).all()
    for name in NAMES:
        assert (
            (a[name].astype(int) - b[name].astype(int))
            .eq(pairs.logic.eq(name).astype(int))
            .all()
        )
    diff = pairs.join(a[["code", "day", "industry", "year", "era", "market", "combo"]])
    diff["other"] = b.code
    diff["base"] = b.combo
    diff["h"] = h
    diff["spaced"] = False
    for _, g in diff.sort_values(["day", "distance", "code"]).groupby("logic"):
        until = {}
        for r in g.itertuples():
            if any(until.get(c, "") >= r.day[:7] for c in (r.code, r.other)):
                continue
            diff.loc[r.Index, "spaced"] = True
            for c in (r.code, r.other):
                until[c] = str(r.year + h) + r.day[4:7]
    diff[METRICS] = a[METRICS] - b[METRICS]
    rows = []

    def add(key, label, g):
        # 同年等权，列出逐年剔除的范围。重叠年度仍然相关，范围不作置信区间。
        annual = g.groupby("year")[METRICS].mean()
        v = annual.cagr.dropna()
        loo = (v.sum() - v) / (len(v) - 1) if len(v) > 1 else v * np.nan
        row = {
            "h": h,
            "kind": key,
            "name": label,
            "n": len(g),
            "firms": g.code.nunique(),
            "dates": g.day.nunique(),
            "years": len(v),
            "positive": (v > 0).sum(),
            "low": loo.min(),
            "high": loo.max(),
            "raw": g.cagr.mean(),
        }
        for col in METRICS:
            row[col] = annual[col].mean()
            row[col + "_n"] = g[col].count()
        rows.append(row)

    for name in NAMES:
        g = diff[diff.logic == name]
        add("all", name, g)
        add("spaced", name, g[g.spaced])
        add("single", name, g[g.base == "none"])
        add("added", name, g[g.base != "none"])
        if name == "cycle":
            improving = b.p0.gt(b.p1) & b.s0.gt(b.s1) & b.c0.gt(0)
            add("improving", name, g.loc[improving.loc[g.index]])
        for sector in sorted(g.industry.unique()):
            add("omit", f"{name}/{sector}", g[g.industry != sector])
        for key in ("base", "era", "market", "industry", "year"):
            for v, t in g.groupby(key):
                add(key, f"{name}/{v}", t)
    return diff, pd.DataFrame(rows)


def main() -> None:
    verify_inputs()
    x = read(BASE / "signals.csv")
    original = x.copy()
    assert len(x) == 6070 and not x.duplicated(KEY).any() and x.seen.lt(x.day).all()
    recomputed = classify(x.copy())
    pd.testing.assert_frame_equal(x[NAMES], recomputed[NAMES])
    assert x[NAMES].sum().tolist() == [989, 1391, 240, 264, 192]
    x["combo"] = x[NAMES].apply(lambda r: "+".join(r.index[r]) or "none", axis=1)
    x["era"] = np.where(x.year <= 2018, "early", "late")
    pairs = design(x)
    assert (
        not pairs.duplicated(["logic", "a"]).any()
        and not pairs.duplicated(["logic", "b"]).any()
    )
    outcomes = read(BASE / "outcomes.csv")
    pd.testing.assert_frame_equal(original, outcomes[original.columns])
    x = x.join(outcomes.drop(columns=x.columns.intersection(outcomes.columns)))
    source = read(BASE.parent / "industry/source.csv")
    x = x.merge(
        source[[*KEY, "fs1", "c1", "c2"]],
        on=KEY,
        how="left",
        validate="one_to_one",
        sort=False,
    )
    assert x[KEY].equals(outcomes[KEY])
    path = paths(x)
    assert path.groupby("h").size().to_dict() == {2: 5791, 4: 4541}
    reports = defaultdict(list)
    for h in (2, 4):
        z = labels(x, path, h)
        diff, result = contrast(z, pairs, h)
        panel = summaries(z, h)
        assert panel[panel.kind == "exact"].n.sum() == 6070
        reports["groups"].append(panel)
        reports["pairs"].append(diff)
        reports["effects"].append(result)
        reports["cases"].append(
            z[
                [
                    *KEY,
                    "industry",
                    "combo",
                    "market",
                    "trade",
                    "dividend",
                    "missing",
                    *METRICS,
                ]
            ].assign(h=h)
        )
    DEST.mkdir(parents=True, exist_ok=True)
    for key, parts in reports.items():
        frame = pd.concat(parts, ignore_index=True)
        frame.to_csv(DEST / f"{key}.csv", index=False)
        print(key, len(frame))


if __name__ == "__main__":
    main()
