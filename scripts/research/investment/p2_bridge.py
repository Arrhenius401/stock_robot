"""研究 P2 参考价复盘。旧股本口径只用于诊断，不能用来认定盈利兑现。"""

import itertools
import json
from collections import defaultdict
from datetime import date
from math import prod
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release, offset
from effects import KEY, NAMES, OUT
from p2 import attach, inputs, spaced

DEST = OUT / "p2_bridge"
TARGET = 1.08**4


def holdings(data: Any) -> Any:
    """按实持股数重算末值和现金。记录报告期之间及持有期之间的送转数量差。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, group in data.groupby("code"):
        exchange = "sh" if code.startswith("6") else "sz"
        bars = {
            r[0]: r
            for r in json.loads(rel.read(f"daily/{exchange}.{code}.json"))["rows"]
        }
        actions = defaultdict(lambda: [0.0, 0.0])
        for v in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
            day = (v["除权除息日"] or "")[:10]
            if day and v["方案进度"] == "实施分配":
                actions[day][0] += (v["现金分红-现金分红比例"] or 0) / 10
                actions[day][1] += (v["送转股份-送转总比例"] or 0) / 10
        for r in group.itertuples():
            assert r.day < r.filled < r.end4 and r.held > 0
            qty, cash = r.held, 0.0
            for d, (payment, bonus) in sorted(actions.items()):
                if r.filled < d <= r.end4:
                    cash += qty * payment
                    qty += int(qty * bonus + 0.5)
            terminal = qty * float(bars[r.end4][4]) / r.held
            period = str(offset(date.fromisoformat(r.period), 16))
            splits = prod(
                1 + v for d, (_, v) in actions.items() if r.period < d <= period
            )
            # 只核对送转时点，报告期后的增发、回购及并表差异仍可能存在。
            ratio = qty / r.held / splits
            rows.append((r.Index, terminal, cash / r.held, ratio))
    return pd.DataFrame(
        rows, columns=["row", "terminal", "paid", "share_ratio"]
    ).set_index("row")


def bridge(t: Any) -> Any:
    """在同一单位下逐步换成真实值。最后一项是差额，不能直接视作市场定价错误。"""
    t = t.copy()
    t["cost_unit"] = t.cost / t.held
    t["peer_price"] = t.converted4 * t.ref_ape / t.shares
    t["aligned"] = t.peer_price * t.share_ratio
    t["forecast"] = (t.endpoint + 4 * t.dps) / t.close
    t["income_step"] = (t.peer_price + 4 * t.dps) / t.close
    t["cash_step"] = (t.peer_price + t.paid) / t.close
    t["entry_step"] = (t.peer_price + t.paid) / t.cost_unit
    t["share_step"] = (t.aligned + t.paid) / t.cost_unit
    t["observed"] = (t.terminal + t.paid) / t.cost_unit
    t["unchanged"] = (
        t.converted4 * t.ape / t.shares * t.share_ratio + t.paid
    ) / t.cost_unit
    assert np.allclose(t.observed, t.mult4, rtol=1e-10, atol=1e-10)
    assert t.forecast.ge(TARGET).equals(t.test4)
    assert t.observed.ge(TARGET).equals(t.win4.eq(100))
    steps = [
        "forecast",
        "income_step",
        "cash_step",
        "entry_step",
        "share_step",
        "observed",
    ]
    for first, last in itertools.pairwise(steps):
        t["delta_" + last] = 100 * (t[last] - t[first])
    assert np.allclose(
        t.filter(regex="^delta_").sum(axis=1), 100 * (t.observed - t.forecast)
    )
    t["miss"] = t.test4 & t.income_step.ge(TARGET) & t.observed.lt(TARGET)
    assert t.miss.sum() == 343 and (t.test4 & t.income_step.ge(TARGET)).sum() == 534
    return t


def summarize(t: Any) -> Any:
    rows = []
    for scope, g in [
        ("all", t),
        ("spaced", t[t.spaced]),
        *t.groupby("era"),
        *((name, t[t[name]]) for name in NAMES),
    ]:
        for side, s in g.groupby("test4"):
            m = s[s.miss]
            row = {
                "scope": scope,
                "pass": side,
                "n": len(s),
                "firms": s.code.nunique(),
                "miss": len(m),
                "wins": s.win4.eq(100).sum(),
                "positive": s.converted4.gt(0).sum(),
                "basis_diff": int((s.share_ratio - 1).abs().gt(1e-8).sum()),
            }
            for step in [
                "income_step",
                "cash_step",
                "entry_step",
                "share_step",
                "unchanged",
            ]:
                row["met_" + step] = s[step].ge(TARGET).sum()
                row["miss_met_" + step] = m[step].ge(TARGET).sum()
            rows.append(row)
    return pd.DataFrame(rows)


def share_checks(y: Any) -> Any:
    """起点和未来报告股数核对。恒定仅是筛查标记，实际是否有错须另查原报。"""
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    rows = []
    for code, group in y.groupby("code"):
        reports = {r.period: r for r in hist.reports(code)}
        for r in group.itertuples():
            t = date.fromisoformat(r.period)
            initial = reports[t].values["shares"]
            assert initial is not None and float(initial) == r.shares
            item = {
                "code": code,
                "day": r.day,
                "period": r.period,
                "shares": r.shares,
                "starts": len(group),
                "distinct": group.shares.nunique(),
            }
            for h in (2, 4):
                report = reports.get(offset(t, h * 4))
                if report is None or not np.isfinite(getattr(r, f"converted{h}")):
                    continue
                future = report.values["shares"]
                assert future is not None and future > 0
                item[f"shares{h}"] = float(future)
                item[f"converted{h}"] = getattr(r, f"converted{h}")
                item[f"fp{h}"] = getattr(r, f"fp{h}")
            rows.append(item)
    audit = pd.DataFrame(rows)
    # 东华软件 2021 年半年报 PDF 第 34 页。仅验证反例，不据此改写其他观察。
    case = audit[(audit.code == "002065") & (audit.day == "2017-09-29")]
    assert len(case) == 1 and case.shares4.iloc[0] == 3205482375
    audit.loc[case.index, "reported_shares4"] = 3115482375
    return audit


def main() -> None:
    x = inputs()
    start = x[x.any_core & x.endpoint.notna() & x.normal_end.notna()]
    keep = spaced(start, 4).index
    y = attach(x)
    shares = share_checks(y)
    z = y.loc[start.index].copy()
    z["spaced"] = z.index.isin(keep)
    assert len(z) == 2403
    complete = z[z.trade4.eq("ok")]
    assert len(complete) == 1827 and complete.converted4.notna().all()
    t = bridge(complete.join(holdings(complete)))
    stats = summarize(t)
    keys = [
        *KEY,
        "industry",
        "era",
        "spaced",
        *NAMES,
        "period",
        "end4",
        "filled",
        "test4",
        "miss",
        "base",
        "converted4",
        "ref_ape",
        "ape",
        "shares",
        "close",
        "cost_unit",
        "dps",
        "paid",
        "endpoint",
        "peer_price",
        "terminal",
        "share_ratio",
        "aligned",
        "forecast",
        "income_step",
        "cash_step",
        "entry_step",
        "share_step",
        "observed",
        "unchanged",
        *t.filter(regex="^delta_").columns,
    ]
    DEST.mkdir(exist_ok=True, parents=True)
    shares.to_csv(DEST / "shares.csv", index=False)
    z[[*KEY, "test4", "trade4", "spaced"]].to_csv(DEST / "starts.csv", index=False)
    t[keys].to_csv(DEST / "cases.csv", index=False)
    stats.to_csv(DEST / "results.csv", index=False)
    print(stats[stats["pass"]].to_string(index=False))


if __name__ == "__main__":
    main()
