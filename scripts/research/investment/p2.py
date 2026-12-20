"""研究 P2。在原观察日冻结估值，再比较同一期末的盈利、价格和等待结果。"""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release
from effects import BASE, CELL, KEY, NAMES, OUT, median_other, read
from run import verify_inputs

from stock_robot.backtest.holding import RULES, IncompleteHolding, replay_holding
from stock_robot.backtest.holding_inputs import calendar, panel

DEST = OUT / "p2"
UNIT = "cebc3d5638ea1d8b406044b0a7499e502a8468ae70322abbbba65f267d4258e0"


def inputs() -> Any:
    """先用信号表和同期三年财务字段。只比较本期有效资产负债率。"""
    verify_inputs()
    x = read(BASE / "signals.csv")
    source = read(BASE.parent / "industry/source.csv")
    extra = ["c1", "c2", "d0", "last_notice"]
    x = x.merge(source[[*KEY, *extra]], on=KEY, how="left", validate="1:1")
    assert len(x) == 6070 and x.last_notice.lt(x.day).all() and x.seen.lt(x.day).all()
    assert x[extra].notna().all().all()
    x["cap"] = x.close * x.shares
    x["normal"] = x.cap / x.base
    x["ref_normal"] = x.groupby(CELL).normal.transform(median_other)
    x["era"] = np.where(x.year <= 2018, "early", "late")
    x["relative"] = x.normal.le(x.ref_normal)
    x["old_relative"] = x.normal.le(x.ref_ape)
    x["above"] = x.r0.ge(x.ref_r0) & x.quality.ge(x.ref_quality)
    x["stable"] = x[["r0", "r1", "r2"]].min(axis=1).gt(0)
    x["swing"] = x[["r0", "r1", "r2"]].std(axis=1, ddof=0)
    x["steady"] = x.swing.le(x.groupby(CELL).swing.transform(median_other))
    x["cash3"] = x.stable & x.c0.ge(x.p0) & x.c1.ge(x.p1) & x.c2.ge(x.p2)
    x["leverage"] = x.d0.where(x.d0.ge(0))
    x["lowdebt"] = x.leverage.le(x.groupby(CELL).leverage.transform(median_other))
    x["cashrate"] = x.c0 / x.p0.where(x.p0.gt(0))
    x["cheap"] = x.ape.le(x.ref_ape)
    x["weak"] = x.p0.lt(x.p1)
    assert x.leverage.notna().all()
    x["normal_end"] = x.base * x.ref_normal / x.shares
    x["current_end"] = x.p0 * x.ref_ape / x.shares
    x["median_end"] = x.median_p * x.ref_ape / x.shares
    assert x.any_core.sum() == 2510 and (x.value & x.old_relative).sum() == 1002
    return x


def execute(p: Any, code: str, start: int, end: int) -> tuple[str, float, float]:
    """只试一次。买不到时保留零息现金，缺行情时结果未知。"""
    hold = next(r for r in RULES if r.name == "hold30")
    try:
        result = replay_holding(
            code, p.bars, p.observations, start, end, hold, trace=False
        )
    except IncompleteHolding as err:
        if str(err) == "首笔未成":
            return str(err), 0.0, 0.0
        if str(err) == "缺行情":
            return str(err), np.nan, np.nan
        raise
    return "ok", 100 * result.net, 100 * result.drawdown


def wait_study(x: Any) -> Any:
    """同起点、同终点，固定折现价与更新信号两种等待方式。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    history = FinancialHistory(ROOT / "accepted.sqlite")
    assert (
        rel.digest
        == history.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    days = calendar(rel, "2025-12-31")
    ix = {day: i for i, day in enumerate(days)}
    rows = []
    with rel.verified_connection() as con:
        for code, g in x[x.any_core].groupby("code"):
            starts = g[
                (g.decision2.eq("价格未达标") & g.year.le(2022))
                | (g.decision4.eq("价格未达标") & g.year.le(2021))
            ]
            if starts.empty:
                continue
            p = panel(rel, con, history, code, days, "2013-01-01")
            ends = {t: n for n, t in enumerate(p.ends)}
            for h in (2, 4):
                updated = set(g.loc[g[f"test{h}"], "day"])
                for r in starts[
                    starts[f"decision{h}"].eq("价格未达标")
                    & starts.year.le(min(2022, 2025 - h))
                ].itertuples():
                    start = ix[r.day]
                    m = ends[start]
                    end = p.ends[m + 12 * h]
                    now, net, dd = execute(p, code, start, end)
                    assert days[end] == getattr(r, f"end{h}") and now == getattr(
                        r, f"trade{h}"
                    )
                    if now == "ok":
                        assert abs(net - getattr(r, f"net{h}")) < 1e-7
                    for mode in ("fixed", "updated"):
                        target = getattr(r, f"ref{h}_8")
                        prev = start
                        status, ret, risk = "未触发", 0.0, 0.0
                        when = ""
                        for t in p.ends[m + 1 : m + 13]:
                            bar = p.bars[t]
                            if mode == "fixed":
                                # 已除息的现金不归新买方。每股门槛按送转后股数折算。
                                for action in p.bars[prev + 1 : t + 1]:
                                    target = (target - action.dividend) / (
                                        1 + action.bonus
                                    )
                                prev = t
                                if not bar.member:
                                    continue
                                if bar.missing_quote:
                                    status, ret, risk = "缺报价", np.nan, np.nan
                                    break
                                if bar.close > target:
                                    continue
                            elif days[t] not in updated:
                                continue
                            when = days[t]
                            status, ret, risk = execute(p, code, t, end)
                            break
                        rows.append(
                            (
                                code,
                                r.day,
                                h,
                                mode,
                                days[end],
                                now,
                                net,
                                dd,
                                when,
                                status,
                                ret,
                                risk,
                                ret - net,
                                risk - dd,
                            )
                        )
    return pd.DataFrame(
        rows,
        columns=[
            *KEY,
            "h",
            "mode",
            "end",
            "now",
            "net",
            "dd",
            "when",
            "status",
            "wait",
            "risk",
            "diff",
            "risk_diff",
        ],
    )


def spaced(z: Any, h: int) -> Any:
    """起点按公司合并去重。一次信号占用整个期限，包括未成交。"""
    busy = {}
    keep = []
    for i, r in z.sort_values(["day", "code"]).iterrows():
        if busy.get(r.code, "") < r.day[:7]:
            keep.append(i)
            busy[r.code] = str(r.year + h) + r.day[4:7]
    return z.loc[keep]


def controls(x: Any) -> Any:
    """同日同行内对照。控制当前和三年盈利率，另加现金、负债、利润方向复核。"""
    rank = x.groupby(CELL)[["r0", "quality", "cashrate", "leverage"]].rank(pct=True)
    rows = []
    valid = x.value & x[["normal", "ref_ape", "ref_normal"]].notna().all(axis=1)
    for kind, cols in (("profit", 2), ("extended", 4)):
        for flag in ("old_relative", "relative"):
            for idx in x[valid].groupby(CELL).groups.values():
                edges = []
                for i in idx[x.loc[idx, flag]]:
                    for j in idx[~x.loc[idx, flag]]:
                        if cols == 4 and x.at[i, "weak"] != x.at[j, "weak"]:
                            continue
                        gap = np.abs(
                            rank.loc[i].to_numpy()[:cols]
                            - rank.loc[j].to_numpy()[:cols]
                        )
                        if gap.max() <= 0.25:
                            edges.append((gap.sum(), i, j, gap.max()))
                used = set()
                for dist, i, j, maximum in sorted(edges):
                    if i not in used and j not in used:
                        rows.append((kind, flag, i, j, dist, maximum))
                        used.update([i, j])
    return pd.DataFrame(rows, columns=["kind", "flag", "a", "b", "distance", "maxgap"])


def attach(x: Any) -> Any:
    unit = BASE / "quality_unit.csv"
    assert sha256(unit.read_bytes()).hexdigest() == UNIT
    u = read(unit)
    y = read(BASE / "outcomes.csv")
    s = read(BASE / "signals.csv")
    pd.testing.assert_frame_equal(s, y[s.columns])
    assert (
        x[KEY].equals(u[KEY])
        and x[KEY].equals(y[KEY])
        and np.allclose(x.shares, u.shares0)
    )
    z = pd.concat(
        [x, u[["converted1", "converted2", "converted4"]], y.drop(columns=s.columns)],
        axis=1,
    ).copy()
    z["red"] = 100 * z.fp2.lt(0).where(z.fp2.notna()).astype(float)
    z["sustain"] = (100 * (z.converted1.gt(0) & z.converted2.gt(0))).where(
        z.converted1.notna() & z.converted2.notna()
    )
    z["fall"] = (100 * z.converted2.lt(z.p0)).where(z.converted2.notna())
    z["epsup"] = (100 * z.converted4.gt(z.p0)).where(z.converted4.notna())
    assert z.loc[z.value & z.old_relative, "red"].sum() == 6600
    return z


def quality(z: Any, pairs: Any) -> tuple[Any, Any]:
    metrics = [
        "red",
        "sustain",
        "fall",
        "epsup",
        "cagr2",
        "cagr4",
        "loss4",
        "win4",
        "dd4",
    ]
    rows = []

    def add(label, side, part):
        rec = {
            "label": label,
            "side": side,
            "n": len(part),
            "firms": part.code.nunique(),
            "years": part.year.nunique(),
        }
        for k in metrics:
            rec[k] = part[k].mean()
            rec[k + "_n"] = part[k].count()
        rec["median"] = part.cagr4.median()
        rows.append(rec)

    common = z.value & z[["normal", "ref_ape", "ref_normal"]].notna().all(axis=1)
    pool = z.p0.gt(0) & z.alert.eq(0)
    for key, mask in (
        ("old_relative", common),
        ("relative", common),
        ("above", pool),
        ("stable", pool),
        ("steady", pool & z.stable),
        ("cash3", pool & z.stable),
        ("lowdebt", pool),
        ("weak", common),
        ("cheap", pool & z.above & z.ref_ape.notna()),
    ):
        subset = z[mask]
        for name, t in (
            ("full", subset),
            ("spaced", spaced(subset, 4)),
            *subset.groupby("era"),
        ):
            for side, g in t.groupby(key):
                add(f"{key}/{name}", str(side), g)
    for (old, new), s in z[common].groupby(["old_relative", "relative"]):
        add("switch", f"{old}/{new}", s)
    for (high, cheap), s in z[pool & z.ref_ape.notna()].groupby(["above", "cheap"]):
        add("quality_price", f"{high}/{cheap}", s)
    a, b = (z.loc[pairs[k]].reset_index(drop=True) for k in ["a", "b"])
    assert a[CELL].equals(b[CELL])
    diff = pairs.join(a[[*KEY, "industry", "year", "era"]])
    diff["other"] = b.code
    diff[metrics] = a[metrics] - b[metrics]
    for (kind, flag), g in diff.groupby(["kind", "flag"]):
        # 不让同一企业在两侧重复贡献同一段行情。
        busy = {}
        keep = []
        for r in g.sort_values(["day", "distance", "code"]).itertuples():
            if all(busy.get(c, "") < r.day[:7] for c in [r.code, r.other]):
                keep.append(r.Index)
                for c in (r.code, r.other):
                    busy[c] = str(r.year + 4) + r.day[4:7]
        for name, t in (("full", g), ("spaced", g.loc[keep]), *g.groupby("era")):
            add(f"pair/{kind}/{flag}", name, t)
    return pd.DataFrame(rows), diff


def forecasts(z: Any, h: int) -> tuple[Any, Any]:
    """同一可估值集合比较盈利、期末财富和目标达标，分母按标签单列。"""
    g = z[z.any_core & z.endpoint.notna() & z.normal_end.notna()].copy()
    g["spaced"] = g.index.isin(spaced(g, h).index)
    g["observed"] = g[f"mult{h}"]
    g["actual"] = g[f"cagr{h}"]
    g["lost"] = g[f"loss{h}"]
    g["won"] = g[f"win{h}"]
    g["account_dd"] = g[f"dd{h}"]
    g["status"] = g[f"trade{h}"].fillna("未到期")
    # 总股本变化折算回起点股数。未来数据不参与筛选或参考价计算。
    eps = g[f"converted{h}"]
    for k in ["base", "p0", "median_p"]:
        g[f"err_{k}"] = 100 * (g[k] - eps).abs() / g.cap
    models = {
        "old": g.endpoint,
        "normal": g.normal_end,
        "current": g.current_end,
        "median": g.median_end,
        "flat": g.close,
    }
    details = []
    for name, end in models.items():
        f = g[
            [
                *KEY,
                "year",
                "industry",
                "era",
                "spaced",
                *NAMES,
                "above",
                "close",
                "status",
                "observed",
                "actual",
                "lost",
                "won",
                "account_dd",
                "err_base",
                "err_p0",
                "err_median_p",
            ]
        ].copy()
        f["h"] = h
        f["model"] = name
        f["estimate"] = (end + h * g.dps) / g.close
        f["reference"] = g.close * f.estimate / 1.08**h
        f["pass8"] = f.reference.ge(g.close)
        if name == "old":
            assert f.pass8.equals(g[f"test{h}"]) and np.allclose(
                f.reference, g[f"ref{h}_8"]
            )
        f["error"] = 100 * (f.estimate - f.observed)
        f["margin"] = 100 * (1 - f.close / f.reference)
        details.append(f)
    data = pd.concat(details, ignore_index=True)
    rows = []
    for model, part in data.groupby("model"):
        scopes = {
            "full": part,
            "spaced": part[part.spaced],
            "early": part[part.era == "early"],
            "late": part[part.era == "late"],
            "above": part[part.above],
            "below": part[~part.above],
        }
        scopes.update({k: part[part[k]] for k in NAMES})
        for scope, t in scopes.items():
            for side, s in (("all", t), ("pass", t[t.pass8]), ("fail", t[~t.pass8])):
                ok = s[s.status == "ok"]
                row = {
                    "h": h,
                    "model": model,
                    "scope": scope,
                    "side": side,
                    "n": len(s),
                    "complete": len(ok),
                    "companies": ok.code.nunique(),
                    "win": ok.won.mean(),
                    "loss": ok.lost.mean(),
                    "median": ok.actual.median(),
                    "dd": ok.account_dd.mean(),
                    "bias": ok.error.median(),
                    "mae": ok.error.abs().median(),
                    "eps_n": s.err_base.count(),
                }
                for k in ["base", "p0", "median_p"]:
                    row[k] = s["err_" + k].median()
                rows.append(row)
    return pd.DataFrame(rows), data


def divergence(x: Any) -> tuple[Any, Any]:
    """同一企业上年同月也在样本时，分别按报告期和观察日调整送转。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, g in x.groupby("code"):
        actions = {}
        for ev in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
            d = (ev["除权除息日"] or "")[:10]
            if d and ev["方案进度"] == "实施分配":
                actions[d] = actions.get(d, 0) + (ev["送转股份-送转总比例"] or 0) / 10
        history = {}
        for r in g.sort_values("day").itertuples():
            old = history.get(str(r.year - 1) + r.day[4:7])
            history[r.day[:7]] = r
            if (
                old is None
                or old.period != str(int(r.period[:4]) - 1) + r.period[4:]
                or min(old.p0, r.p0) <= 0
            ):
                continue
            price = r.close / old.close
            eps = r.p0 * old.shares / (old.p0 * r.shares)
            for d, v in actions.items():
                if old.day < d <= r.day:
                    price *= 1 + v
                if old.period < d <= r.period:
                    eps *= 1 + v
            rows.append((r.Index, old.day, price, eps))
    a: Any = pd.DataFrame(
        rows, columns=["row", "prior", "price_multiple", "eps_multiple"]
    ).set_index("row")
    a = a.join(
        x[
            [
                *KEY,
                "industry",
                "year",
                "era",
                "red",
                "fall",
                "cagr4",
                "loss4",
                "any_core",
            ]
        ]
    )
    a["price_up"] = a.price_multiple.gt(1)
    a["eps_up"] = a.eps_multiple.gt(1)
    stats = []
    for scope, s in (("full", a), ("spaced", spaced(a, 4)), *a.groupby("era")):
        for (p, e), t in s.groupby(["price_up", "eps_up"]):
            stats.append(
                {
                    "scope": scope,
                    "price_up": p,
                    "eps_up": e,
                    "n": len(t),
                    "firms": t.code.nunique(),
                    "red_n": t.red.count(),
                    "red": t.red.mean(),
                    "fall": t.fall.mean(),
                    "complete": t.cagr4.count(),
                    "median": t.cagr4.median(),
                    "loss": t.loss4.mean(),
                }
            )
    return a, pd.DataFrame(stats)


def implied(z: Any) -> tuple[Any, Any]:
    """反推目标需要的期末每股扣非。分红已覆盖全部目标时不虚构负盈利增速。"""
    g = z[z.any_core & z.endpoint.notna() & z.normal_end.notna()].copy()
    rows = []
    samples = []
    for h in (2, 4):
        for key, multiple in (("peer", g.ref_ape), ("own", g.ape)):
            t = g[[*KEY, "year", "era", *NAMES]].copy()
            t["h"] = h
            t["multiple"] = key
            t["met"] = g[f"test{h}"]
            need = (g.close * 1.08**h - h * g.dps) * g.shares / multiple
            if key == "peer":
                assert need.le(g.base).equals(t.met)
            t["required"] = 100 * ((need.where(need.gt(0)) / g.p0) ** (1 / h) - 1)
            future = g[f"converted{h}"]
            t["enough"] = (100 * future.ge(need)).where(future.notna() & need.gt(0))
            t["win"] = g[f"win{h}"]
            t["both"] = t.enough.notna() & t.win.notna()
            samples.append(t)
            for k in ["all", *NAMES]:
                s = t if k == "all" else t[t[k]]
                for side, v in s.groupby("met"):
                    b = v[v.both]
                    rows.append(
                        {
                            "h": h,
                            "multiple": key,
                            "logic": k,
                            "met": side,
                            "n": len(v),
                            "required_n": v.required.count(),
                            "required": v.required.median(),
                            "n_both": len(b),
                            "enough": b.enough.mean(),
                            "win": b.win.mean(),
                            "enough_miss": (b.enough.gt(0) & b.win.eq(0)).sum(),
                            "short_win": (b.enough.eq(0) & b.win.gt(0)).sum(),
                        }
                    )
    return pd.concat(samples), pd.DataFrame(rows)


def waiting_summary(w: Any) -> Any:
    rows = []
    w = w.copy()
    w["year"] = w.day.str[:4].astype(int)
    for (h, mode), s in w.groupby(["h", "mode"]):
        for name, t in (
            ("full", s),
            ("spaced", spaced(s, h)),
            ("early", s[s.year <= 2018]),
            ("late", s[s.year > 2018]),
        ):
            valid = t.dropna(subset=["diff"])
            rows.append(
                {
                    "h": h,
                    "mode": mode,
                    "scope": name,
                    "n": len(t),
                    "paired": len(valid),
                    "filled": t.status.eq("ok").sum(),
                    "diff": valid["diff"].mean(),
                    "better": 100 * valid["diff"].gt(0).mean(),
                    "risk": valid.risk_diff.mean(),
                    "now_loss": 100 * valid.net.lt(0).mean(),
                    "wait_loss": 100 * valid.wait.lt(0).mean(),
                }
            )
    return pd.DataFrame(rows)


def main() -> None:
    data = inputs()
    pairs = controls(data)
    z = attach(data)
    quality_rows, diff = quality(z, pairs)
    history, gaps = divergence(z)
    requirements, targets = implied(z)
    stats, details = zip(*(forecasts(z, h) for h in [2, 4]), strict=True)
    wait = wait_study(z)
    tables = {
        "history": history,
        "divergence": gaps,
        "requirements": requirements,
        "implied": targets,
        "quality": quality_rows,
        "pairs": diff,
        "forecast": pd.concat(stats),
        "cases": pd.concat(details),
        "wait": wait,
        "waiting": waiting_summary(wait),
    }
    DEST.mkdir(parents=True, exist_ok=True)
    for key, table in tables.items():
        table.to_csv(DEST / f"{key}.csv", index=False)
        print(key, len(table))


if __name__ == "__main__":
    main()
