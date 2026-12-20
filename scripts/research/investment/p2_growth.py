"""研究 P2-D 优质成长。逐年追踪经营，另按普通 PE 反推价格要求，保留全部起点。"""

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import ROOT, FinancialHistory, Release
from effects import BASE, CELL, KEY, OUT, read
from intrinsic import TERMINAL_GROWTH
from p2 import attach, inputs, spaced
from p2_bridge import TARGET, holdings
from p2_capital import load_events, select
from p2_reinvestment import EXIT, PINS, ending
from p2_safety import rolling

DEST = OUT / "p2_growth"
FAST = 0.20


def required_years(need: Any) -> Any:
    """假设先快后慢。5 表示四年全部按高增仍不足，不能读成需要五年。"""
    n = pd.Series(5.0, index=need.index)
    for i in range(4, -1, -1):
        limit = (1 + FAST) ** i * (1 + TERMINAL_GROWTH) ** (4 - i)
        n.loc[need.le(limit)] = i
    return n.where(need.notna())


def freeze(x: Any) -> Any:
    """按起点普通 PE 与剔除自身后的同行中位数估算，不用归母总利润反推股数。"""
    cols = [
        *KEY,
        "period",
        "industry",
        "year",
        "era",
        "close",
        "pe0",
        "ref_pe0",
        "regular",
        "annual",
        "s0",
        "s1",
        "p0",
        "p1",
        "r0",
        "quality",
        "hits",
    ]
    g = x.loc[x.growth, cols].copy()
    assert len(g) == 989 and g.code.nunique() == 233
    assert g.p0.ge(1.2 * g.p1).all() and g.s0.ge(1.1 * g.s1).all()
    g["spaced"] = g.index.isin(spaced(g, 4).index)
    g["sales_growth"] = g.s0 / g.s1 - 1
    g["profit_growth"] = g.p0 / g.p1 - 1
    g["band"] = pd.cut(g.pe0, [0, 15, 25, 40, np.inf], right=False)
    g["premium"] = g.pe0.gt(g.ref_pe0).where(g.pe0.gt(0) & g.ref_pe0.gt(0))
    # 主情景不计分红。另用起点历史现金敏感性检验，既不套用旧股本上限也不预知未来现金。
    g["historical_cash"] = g.annual.where(g.regular, 0.0)
    for name, multiple in [("peer", g.ref_pe0), ("stable", EXIT)]:
        g["need_" + name] = TARGET * g.pe0 / multiple
        g["years_" + name] = required_years(g["need_" + name])
        g["cash_years_" + name] = required_years(
            (TARGET - 4 * g.historical_cash / g.close) * g.pe0 / multiple
        )
        for i in (0, 1, 2, 3, 4):
            # 以同一计价单位给出允许的起点 PE。它不是对这个企业应付多少倍的判断。
            g[f"max_{name}_{i}"] = (
                multiple * (1 + FAST) ** i * (1 + TERMINAL_GROWTH) ** (4 - i) / TARGET
            )
    return g


def match(g: Any) -> Any:
    """在同日同行的成长股里比较有无溢价。四种经营指标均用当组分位。"""
    cols = ["r0", "quality", "sales_growth", "profit_growth"]
    ranks = g.groupby(CELL)[cols].rank(pct=True)
    rows = []
    for _, z in g[g.premium.notna()].groupby(CELL):
        a = z.index[z.premium.eq(True)]
        b = z.index[z.premium.eq(False)]
        dist = np.abs(ranks.loc[a].to_numpy()[:, None] - ranks.loc[b].to_numpy())
        edge = np.where(dist.max(axis=2) <= 0.25)
        taken = set()
        for diff, i, j in sorted(
            zip(dist.sum(axis=2)[edge], a[edge[0]], b[edge[1]], strict=True)
        ):
            if i in taken or j in taken:
                continue
            taken.update([i, j])
            rows.append((i, j, diff))
    p = pd.DataFrame(rows, columns=["high", "low", "distance"])
    p = p.join(g.loc[p.high, [*KEY, "industry", "year", "era"]].reset_index(drop=True))
    p["other"] = g.loc[p.low, "code"].to_numpy()
    assert (
        g.loc[p.high, CELL]
        .reset_index(drop=True)
        .equals(g.loc[p.low, CELL].reset_index(drop=True))
    )
    assert len(set(p.high) | set(p.low)) == len(p) * 2
    busy = {}
    p["spaced"] = False
    ordered = p.sort_values(["day", "distance", "code"])
    for i, day, code, other, year in ordered[
        ["day", "code", "other", "year"]
    ].itertuples(name=None):
        if all(busy.get(c, "") < day[:7] for c in [code, other]):
            p.at[i, "spaced"] = True
            busy[code] = busy[other] = str(year + 4) + day[4:7]
    return p


def paths(g: Any, y: Any, hist: Any) -> Any:
    """重建四个观测年度的同季滚动收入与扣非利润。缺失、未到期、未连续分开。"""
    rows = []
    for code, part in g.groupby("code"):
        reports = {r.period: r for r in hist.reports(code)}
        for r in part.itertuples():
            day = date.fromisoformat(r.day)
            anchor = reports[date.fromisoformat(r.period)]
            row = {"row": r.Index}
            for i in range(5):
                for name, key in [
                    ("sales", "revenue"),
                    ("adj", "adjusted"),
                    ("parent", "profit"),
                ]:
                    row[f"{name}{i}"] = rolling(reports, anchor, i, key, day)
            rows.append(row)
    t = g.join(pd.DataFrame(rows).set_index("row"))
    source = read(BASE.parent / "industry/source.csv")
    ref = y[KEY].merge(
        source[[*KEY, "fs1", "fs2", "fs4"]], on=KEY, how="left", validate="1:1"
    )
    assert y[KEY].equals(ref[KEY])
    np.testing.assert_allclose(t.adj0, t.p0)
    np.testing.assert_allclose(t.sales0, t.s0)
    for i in (1, 2, 4):
        np.testing.assert_allclose(
            t[f"adj{i}"], y.loc[g.index, f"fp{i}"], equal_nan=True
        )
        np.testing.assert_allclose(
            t[f"sales{i}"], ref.loc[g.index, f"fs{i}"], equal_nan=True
        )
    valid = pd.Series(True, index=t.index)
    length = pd.Series(0, index=t.index)
    for i in range(1, 5):
        sales, prev = t[f"sales{i}"], t[f"sales{i - 1}"]
        adj, base = t[f"adj{i}"], t[f"adj{i - 1}"]
        known = sales.notna() & prev.notna() & adj.notna() & base.notna()
        fast_s = prev.gt(0) & sales.ge(prev * 1.1)
        fast_p = base.gt(0) & adj.ge(base * 1.2)
        t[f"sales_fast{i}"] = fast_s.where(known)
        t[f"profit_fast{i}"] = fast_p.where(known)
        t[f"fast{i}"] = (fast_s & fast_p).where(known)
        valid &= known
        length += (valid & length.eq(i - 1) & fast_s & fast_p).astype(int)
        t[f"streak{i}"] = length.eq(i).where(valid)
    t["duration"] = length.where(valid)
    t["gain_total"] = t.adj4 / t.p0
    t["up"] = t.adj4.gt(t.p0).where(t.adj4.notna())
    t["loss_profit"] = t.adj4.le(0).where(t.adj4.notna())
    t["compound20"] = t.gain_total.ge(1.2**4).where(t.adj4.notna())
    t["parent_factor"] = t.parent4 / t.parent0.where(t.parent0.gt(0))
    return t


def trades(t: Any, y: Any) -> Any:
    t = t.join(
        y[
            [
                "trade4",
                "end4",
                "filled",
                "held",
                "cost",
                "mult4",
                "cagr4",
                "fp4",
                "win4",
                "loss4",
            ]
        ]
    )
    assert t.trade4.isna().equals(t.year.gt(2021))
    good = t.trade4.eq("ok")
    t = t.join(holdings(t[good]))
    t["cost_unit"] = t.cost / t.held
    np.testing.assert_allclose(
        ((t.terminal + t.paid) / t.cost_unit)[good], t.mult4[good], rtol=1e-9
    )
    t["win"] = t.win4.eq(100).where(good)
    t["loss"] = t.loss4.eq(100).where(good)
    t["no_price_gain"] = t.terminal.le(t.cost_unit).where(good)
    t["income_share"] = t.paid / t.cost_unit
    return t


def owners(t: Any, hist: Any) -> Any:
    """按已锁定股本的证券名单检验每股归母盈利，保留观察日行业，行情 PE 不吻合单列。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert rel.digest == hist.batch["source_sha256"]
    ev = pd.concat(
        [load_events(False), load_events(False, pins_file=PINS, expected=(119, 2))]
    )
    rows = []
    for code, g in t[t.code.isin(ev.code) & t.trade4.eq("ok")].groupby("code"):
        reports = {r.period: r for r in hist.reports(code)}
        venue = "sh" if code.startswith("6") else "sz"
        bars = {
            b[0]: b for b in json.loads(rel.read(f"daily/{venue}.{code}.json"))["rows"]
        }
        stock = ev[ev.code.eq(code)]
        for r in g.itertuples():
            item, late = select(stock, r.day)
            row = ending(r, stock, reports, bars)
            row.update(
                known=item["count"],
                late=late,
                mixed=item.listed != item.float_a,
                notice=item.notice,
                effective=item.effective,
            )
            assert item["count"] == item.listed + item.locked > 0
            rows.append(row)
    a = t.join(pd.DataFrame(rows).set_index("row"))
    a = a[a.known.notna()].copy()
    good = (
        a.actual_eps.notna()
        & ~a.late.astype(bool)
        & ~a.mixed.astype(bool)
        & a.parent0.gt(0)
    )
    a["calc_pe"] = a.close * a.known / a.parent0.where(good)
    a["aligned"] = (a.calc_pe - a.pe0).abs().le(1e-6)
    a["owner_factor"] = (a.parent_factor * a.units * a.known / a.end_shares).where(good)
    a["end_eps"] = (a.parent4 * a.units / a.end_shares).where(good)
    a["actual_exit"] = a.terminal / a.end_eps.where(a.end_eps.gt(0))
    a["min_exit"] = (TARGET * a.cost_unit - a.paid) / (
        a.parent4 * a.units / a.end_shares
    ).where(a.owner_factor.gt(0))
    for name in ("peer", "stable"):
        need = a["need_" + name]
        a["met_" + name] = a.owner_factor.ge(need).where(
            a.owner_factor.notna() & need.notna()
        )
    positive = a.actual_exit.notna()
    assert (
        a.loc[positive, "actual_exit"]
        .ge(a.loc[positive, "min_exit"])
        .eq(a.loc[positive, "win"])
        .all()
    )
    # 泸州老窖年报摘要 1223330076 和一季报 1223330096，事后核对，不进入价格情景。
    example = a[a.code.eq("000568") & a.day.eq("2021-05-31")].iloc[0]
    assert example.aligned and example.duration == 3
    assert (
        abs(example.parent4 - (13472986476.01 + 4592780509.90 - 4573950129.90)) < 0.005
    )
    assert abs(example.adj4 - (13399514669.49 + 4595090018.42 - 4552423532.38)) < 0.005
    return a


def peer_checks(x: Any, g: Any, hist: Any) -> tuple[Any, Any]:
    """审查行情 PE 与冻结归母利润符号，逐一移除同行。事后核验不重新筛选起点。"""
    cells = set(zip(g.day, g.industry, strict=True))
    peers = x[x.pe0.gt(0) & x.set_index(CELL).index.isin(cells)].copy()
    checks = []
    for code, z in peers.groupby("code"):
        reports = {r.period: r for r in hist.reports(code)}
        for r in z.itertuples():
            profit = rolling(
                reports,
                reports[date.fromisoformat(r.period)],
                0,
                "profit",
                date.fromisoformat(r.day),
            )
            checks.append((r.Index, profit))
    peers["parent"] = pd.Series(dict(checks))
    peers["conflict"] = ~peers.parent.gt(0)
    flags = []
    for _, z in peers.groupby(CELL):
        for i in z.index.intersection(g.index):
            m = z.loc[z.index != i, "pe0"].to_numpy()
            if len(m) < 5:
                continue
            assert np.isclose(np.median(m), g.at[i, "ref_pe0"])
            # 删除一名同行后仍要求至少五家。中位数的两端由移除最大值和最小值得到。
            stable = False
            if len(m) > 5:
                order = np.sort(m)
                threshold = g.at[i, "pe0"] * TARGET / (1 + FAST) ** 4
                stable = (np.median(order[:-1]) < threshold) == (
                    np.median(order[1:]) < threshold
                )
            flags.append((i, len(m), z.conflict.any(), stable))
    f = pd.DataFrame(
        flags, columns=["row", "peer_count", "conflict_group", "stable_side"]
    ).set_index("row")
    assert set(f.index) == set(g[g.years_peer.notna()].index)
    return g.join(f), peers.loc[peers.conflict, [*KEY, "industry", "pe0", "parent"]]


def stress(t: Any) -> Any:
    """分别检查已定窗口、同行、分红、分段和行业构成对四年价格要求的影响。"""
    rows = []
    z = t[t.years_peer.notna()]
    for label, g in [
        ("all", z),
        ("spaced", z[z.spaced]),
        ("cash", z),
        ("clean", z[z.conflict_group.eq(False)]),
        ("robust", z[z.stable_side.eq(True) & z.conflict_group.eq(False)]),
        ("single", z[z.hits.eq(1)]),
        *z.groupby("era"),
        *((f"omit_{k}", z[z.industry.ne(k)]) for k in z.industry.unique()),
    ]:
        flag = "cash_years_peer" if label == "cash" else "years_peer"
        for heavy, part in g.groupby(g[flag].eq(5)):
            w = part[part.trade4.eq("ok")]
            rows.append(
                {
                    "scope": label,
                    "above": heavy,
                    "starts": len(part),
                    "mature": part.year.le(2021).sum(),
                    "complete": part.duration.count(),
                    "unfilled": part.trade4.eq("首笔未成").sum(),
                    "missing": part.trade4.eq("缺行情").sum(),
                    "n": len(w),
                    "firms": w.code.nunique(),
                    "days": w.day.nunique(),
                    "next": int(w.streak1.sum()),
                    "compound": int(w.compound20.sum()),
                    "wins": int(w.win.sum()),
                    "losses": int(w.loss.sum()),
                    "median": w.cagr4.median(),
                    "mean": w.cagr4.mean(),
                    "equal_day": w.groupby("day").cagr4.mean().mean(),
                    "equal_firm": w.groupby("code").cagr4.mean().mean(),
                }
            )
    return pd.DataFrame(rows)


def summarize(t: Any) -> Any:
    rows = []
    for label, z in [
        ("all", t),
        ("spaced", t[t.spaced]),
        ("single", t[t.hits.eq(1)]),
        ("early", t[t.year <= 2018]),
        ("late", t[t.year > 2018]),
    ]:
        for feature in [
            "all",
            "band",
            "duration",
            "years_peer",
            "premium",
            "years_stable",
        ]:
            groups = (
                [("all", z)] if feature == "all" else z.groupby(feature, observed=True)
            )
            for key, g in groups:
                traded = g[g.trade4.eq("ok")]
                both = traded[traded.up.notna()]
                row = {
                    "scope": label,
                    "feature": feature,
                    "group": str(key),
                    "starts": len(g),
                    "firms": g.code.nunique(),
                    "mature": g.year.le(2021).sum(),
                    "complete": g.duration.count(),
                    "traded": len(traded),
                    "trade_firms": traded.code.nunique(),
                    "joint": len(both),
                    "up": int(g.up.sum()),
                    "compound20": int(g.compound20.sum()),
                    "loss_profit": int(g.loss_profit.sum()),
                    "wins": int(traded.win.sum()),
                    "losses": int(traded.loss.sum()),
                    "up_win": int((both.up.eq(True) & both.win.eq(True)).sum()),
                    "up_loss": int((both.up.eq(True) & both.loss.eq(True)).sum()),
                    "cagr": traded.cagr4.median() if len(traded) else np.nan,
                }
                for i in range(1, 5):
                    v = g[f"streak{i}"]
                    row[f"n{i}"] = v.count()
                    row[f"continued{i}"] = int(v.sum())
                    row[f"common{i}"] = int(v[g.duration.notna()].sum())
                rows.append(row)
    return pd.DataFrame(rows)


def pair_results(p: Any, t: Any) -> tuple[Any, Any]:
    cols = [
        "pe0",
        "streak1",
        "streak2",
        "up",
        "compound20",
        "cagr4",
        "win",
        "loss",
        "trade4",
    ]
    for side in ("high", "low"):
        p = p.join(t.loc[p[side], cols].reset_index(drop=True).add_prefix(side + "_"))
    assert p.high_pe0.gt(p.low_pe0).all()
    rows = []
    for scope, g in [("all", p), ("spaced", p[p.spaced]), *p.groupby("era")]:
        for metric in cols[:-1]:
            a, b = "high_" + metric, "low_" + metric
            w = g.dropna(subset=[a, b])
            diff = w[a].astype(float) - w[b].astype(float)
            rows.append(
                {
                    "scope": scope,
                    "metric": metric,
                    "pairs": len(g),
                    "n": len(w),
                    "high": w[a].mean(),
                    "low": w[b].mean(),
                    "gap": diff.mean(),
                    "higher": diff.gt(0).sum(),
                    "lower": diff.lt(0).sum(),
                }
            )
    return p, pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    g = freeze(x)
    p = match(g)
    y = attach(x)
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    g, conflicts = peer_checks(x, g, hist)
    t = trades(paths(g, y, hist), y)
    assert t.streak1.sum() == 339
    assert len(t) == 989 and t.duration.count() == 775
    assert not t.duplicated(KEY).any()
    a = owners(t, hist)
    stats = summarize(t)
    pairs, comp = pair_results(p, t)
    DEST.mkdir(exist_ok=True, parents=True)
    for name, df in [
        ("cases", t),
        ("owners", a),
        ("summary", stats),
        ("pairs", pairs),
        ("comparisons", comp),
        ("conflicts", conflicts),
        ("stress", stress(t)),
    ]:
        df.to_csv(DEST / f"{name}.csv", index=False)
    print(stats[stats.feature.eq("all")].to_string(index=False))
    print("配对", len(pairs), "持股", len(a), "普通 PE 吻合", a.aligned.sum())


if __name__ == "__main__":
    main()
