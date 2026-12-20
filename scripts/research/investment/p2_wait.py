"""研究 P2-E。在同一四年窗口内，分开衡量复查频率、逻辑重验和重估价格的影响。"""

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release
from effects import KEY, OUT
from p2 import attach, execute, inputs, spaced

from stock_robot.backtest.holding_inputs import calendar, panel

DEST = OUT / "p2_wait"
MODES = ("monthly", "fixed", "core", "updated", "anniversary")


def replay(x: Any) -> Any:
    """同一笔资金等待最多十二个月。首个触发日只尝试一次，期末不顺延。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    history = FinancialHistory(ROOT / "accepted.sqlite")
    assert (
        rel.digest
        == history.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    days = calendar(rel, "2025-12-31")
    ix = {day: i for i, day in enumerate(days)}
    valid = x.any_core & x.pe0.gt(0) & x.ref_pe0.gt(0)
    x["limit"] = (x.close * x.ref_pe0 / x.pe0 / 1.08**4).where(valid)
    starts = x[x.year.le(2021) & x.close.gt(x.limit)]
    assert valid.sum() == 2432 and len(starts) == 1040
    unique = set(spaced(starts, 4).index)
    first = set(spaced(x[valid], 4).index)
    snapshots = {
        key: g.set_index("day").to_dict("index")
        for key, g in x[[*KEY, "any_core", "limit", "close"]].groupby("code")
    }
    rows = []
    with rel.verified_connection() as con:
        for code, g in starts.groupby("code"):
            p = panel(rel, con, history, code, days, "2013-01-01")
            ends = {t: n for n, t in enumerate(p.ends)}
            for r in g.itertuples():
                start = ix[r.day]
                m = ends[start]
                end = p.ends[m + 48]
                now, net, dd = execute(p, code, start, end)
                assert days[end] == r.end4 and now == r.trade4
                if now == "ok":
                    assert abs(net - r.net4) < 1e-7 and abs(dd - r.dd4) < 1e-7
                # 用起点一股计算，除息不能单独制造折价。等待者不领取期间股息。
                shares, cash, prev = 1.0, 0.0, start
                triggers = {}
                eligible = available = core = priced = 0
                for lag, t in enumerate(p.ends[m + 1 : m + 13], 1):
                    for action in p.bars[prev + 1 : t + 1]:
                        cash += shares * action.dividend
                        shares *= 1 + action.bonus
                    prev = t
                    bar = p.bars[t]
                    snap = snapshots[code].get(days[t])
                    if not bar.member:
                        assert snap is None
                        continue
                    eligible += 1
                    if bar.missing_quote or not bar.close:
                        assert snap is None
                        triggers.setdefault("monthly", (t, lag, np.nan))
                        if lag == 12:
                            triggers["anniversary"] = (t, lag, np.nan)
                        continue
                    equivalent = shares * bar.close + cash
                    # 周年对照仅要求在池。用于拆解一年仍未触发者此后继续持币的影响。
                    if lag == 12:
                        triggers["anniversary"] = (t, lag, equivalent)
                    below = equivalent <= r.limit
                    if below:
                        triggers.setdefault("monthly", (t, lag, equivalent))
                    if snap is None:
                        continue
                    assert abs(snap["close"] - bar.close) < 1e-6
                    available += 1
                    if below:
                        triggers.setdefault("fixed", (t, lag, equivalent))
                    if snap["any_core"]:
                        core += 1
                        priced += int(np.isfinite(snap["limit"]))
                        if below:
                            triggers.setdefault("core", (t, lag, equivalent))
                        if bar.close <= snap["limit"]:
                            triggers.setdefault("updated", (t, lag, equivalent))
                for mode in MODES:
                    status, ret, risk = "未触发", 0.0, 0.0
                    when = ""
                    lag, equivalent = 0, np.nan
                    if mode in triggers:
                        t, lag, equivalent = triggers[mode]
                        if np.isfinite(equivalent):
                            when = days[t]
                            status, ret, risk = execute(p, code, t, end)
                        else:
                            status, ret, risk = "缺报价", np.nan, np.nan
                    rows.append(
                        {
                            "code": code,
                            "day": r.day,
                            "industry": r.industry,
                            "era": r.era,
                            "unique": r.Index in unique,
                            "first": r.Index in first,
                            "mode": mode,
                            "close": r.close,
                            "limit": r.limit,
                            "eligible": eligible,
                            "available": available,
                            "core": core,
                            "priced": priced,
                            "now": now,
                            "net": net,
                            "dd": dd,
                            "end": days[end],
                            "when": when,
                            "lag": lag,
                            "equivalent": equivalent,
                            "status": status,
                            "wait": ret,
                            "risk": risk,
                            "diff": ret - net,
                            "dd_diff": risk - dd,
                        }
                    )
    return pd.DataFrame(rows)


def summarize(z: Any) -> tuple[Any, Any]:
    """分母含没有成交的已知路径。对照只用于归因，绝不将后续盈亏传回起点。"""
    assert not z.duplicated([*KEY, "mode"]).any() and len(z) == 1040 * len(MODES)
    a = z[z["mode"].eq("anniversary")][[*KEY, "status", "wait", "when"]]
    a = a.rename(
        columns={"status": "year_status", "wait": "year_net", "when": "year_day"}
    )
    rows = []
    paths = []
    for mode, g in z.groupby("mode"):
        assert len(g) == 1040 and g.now.eq("ok").sum() == 1003
        assert g.loc[g.status.eq("未触发"), "wait"].eq(0).all()
        for scope, s in [
            ("all", g),
            ("spaced", g[g["unique"]]),
            ("first", g[g["first"]]),
            *g.groupby("era"),
            *g.groupby(g.day.str[:4]),
        ]:
            t = s.dropna(subset=["diff"])
            diff = t["diff"]
            no = t[t.status.eq("未触发")]
            ok = t[t.status.eq("ok")]
            failed = t[t.status.eq("首笔未成")]
            assert len(no) + len(ok) + len(failed) == len(t)
            n = len(t)
            rows.append(
                {
                    "mode": mode,
                    "scope": scope,
                    "total": len(s),
                    "known": n,
                    "entered": len(ok),
                    "failed": len(failed),
                    "no": len(no),
                    "net": t.net.mean(),
                    "wait": t.wait.mean(),
                    "difference": diff.mean(),
                    "median": diff.median(),
                    "better": diff.gt(0).sum(),
                    "risk": t.dd_diff.mean(),
                    "entered_diff": ok["diff"].mean(),
                    "no_diff": no["diff"].mean(),
                    "missed": no.net.gt(0).sum(),
                    "avoided": no.net.lt(0).sum(),
                    "miss": -no.net.clip(lower=0).sum() / n,
                    "avoid": -no.net.clip(upper=0).sum() / n,
                    "fills": ok["diff"].sum() / n,
                    "unfilled": failed["diff"].sum() / n,
                    "balanced": t.groupby(["day", "industry"])["diff"]
                    .mean()
                    .groupby(level=0)
                    .mean()
                    .mean(),
                }
            )
        if mode == "anniversary":
            continue
        q = g.merge(a, on=KEY, validate="1:1")
        # 未触发时，等待账户与立即建仓之差 = 等到周年改买之差 + 周年继续持币之差。
        q = q[q.status.eq("未触发")].copy()
        q["delay"] = q.year_net - q.net
        q["cash"] = -q.year_net
        valid = q["delay"].notna()
        np.testing.assert_allclose(
            (q.delay + q.cash)[valid], q["diff"][valid], atol=1e-9
        )
        paths.append(q)
    summary = pd.DataFrame(rows)
    np.testing.assert_allclose(
        summary.difference, summary[["miss", "avoid", "fills", "unfilled"]].sum(axis=1)
    )
    return summary, pd.concat(paths, ignore_index=True)


def entry_prices(z: Any) -> Any:
    """只解释已成交路径。价格按起点一股还原，不能事前据此挑选会成交的样本。"""
    deals = z[z["mode"].eq("updated") & z.status.eq("ok")].copy()
    deals["down"] = deals.equivalent.lt(deals.close)
    deals["old_limit"] = deals.equivalent.le(deals.limit)
    rows = []
    for scope, s in [("all", deals), ("spaced", deals[deals["unique"]])]:
        for metric in ("down", "old_limit"):
            for state, g in s.groupby(metric):
                d = g["diff"].dropna()
                rows.append(
                    {
                        "scope": scope,
                        "metric": metric,
                        "state": state,
                        "deals": len(g),
                        "known": len(d),
                        "difference": d.mean(),
                        "median": d.median(),
                        "better": d.gt(0).sum(),
                    }
                )
    return pd.DataFrame(rows)


def main() -> None:
    z = replay(attach(inputs()))
    summary, decomposition = summarize(z)
    DEST.mkdir(parents=True, exist_ok=True)
    z.to_csv(DEST / "cases.csv", index=False)
    summary.to_csv(DEST / "summary.csv", index=False)
    decomposition.to_csv(DEST / "untriggered.csv", index=False)
    entry_prices(z).to_csv(DEST / "entry_prices.csv", index=False)
    print(z.groupby(["mode", "status"]).size())


if __name__ == "__main__":
    main()
