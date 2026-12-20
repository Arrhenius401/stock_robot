"""研究 P2-E。把价格筛选和实际目标分开，固定同一笔交易比较两年和四年。"""

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, Release
from effects import CELL, KEY, NAMES, OUT, RATES, median_other
from p2 import attach, inputs, spaced
from p2_income import events, held_path

from stock_robot.backtest.holding_inputs import calendar

DEST = OUT / "p2_targets"
HORIZONS = (2, 4)


def hurdle(h: int, rate: int) -> float:
    return (1 + rate / 100) ** h


def freeze(x: Any) -> Any:
    """同一估值前提，仅改变年限和目标。未成交起点同样占用四年去重窗口。"""
    assert RATES == [5, 8, 10, 15]
    np.testing.assert_allclose(
        x.groupby(CELL).pe0.transform(median_other), x.ref_pe0, equal_nan=True
    )
    cols = [*KEY, "year", "era", "industry", *NAMES, "hits", "pe0", "ref_pe0", "close"]
    z = x.loc[x.any_core & x.pe0.gt(0) & x.ref_pe0.gt(0), cols].copy()
    assert len(z) == 2432 and z.code.nunique() == 383 and not z.duplicated(KEY).any()
    z["spaced"] = z.index.isin(spaced(z, 4).index)
    # 归母每股盈利不变，普通 PE 回到其他同行中位数，不计未来派息。
    z["endpoint"] = z.close * z.ref_pe0 / z.pe0
    for h in HORIZONS:
        for rate in RATES:
            name = f"{h}_{rate}"
            z["price" + name] = z.endpoint / hurdle(h, rate)
            z["pass" + name] = z.close.le(z["price" + name])
    return z


def replay(g: Any, y: Any) -> Any:
    """逐笔重建两年和四年期末市值与累计税前现金，分母为同一笔含费买入成本。"""
    cols = [
        "filled",
        "cost",
        "held",
        *[f"{k}{h}" for k in ("trade", "end", "mult", "cagr") for h in HORIZONS],
    ]
    t = g.join(y[cols])
    assert t.trade4.isna().equals(t.year.gt(2021)) and t.trade2.notna().all()
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    ends = {d[:7]: d for d in calendar(rel, "2025-12-31")}
    rows = []
    for code, group in t.groupby("code"):
        venue = "sh" if code.startswith("6") else "sz"
        quotes = {
            b[0]: float(b[4])
            for b in json.loads(rel.read(f"daily/{venue}.{code}.json"))["rows"]
            if b[4]
        }
        actions = events(rel, code, False)
        for r in group.itertuples():
            row = {"row": r.Index}
            for h in HORIZONS:
                if getattr(r, f"trade{h}") != "ok":
                    continue
                result = held_path(r, actions, ends, quotes, h)
                for k in ("units", "paid", "terminal"):
                    row[f"{k}{h}"] = result[k]
            rows.append(row)
    t = t.join(pd.DataFrame(rows).set_index("row"))
    t["cost_unit"] = t.cost / t.held
    for h in HORIZONS:
        ok = t[f"trade{h}"].eq("ok")
        wealth = (t[f"terminal{h}"] + t[f"paid{h}"]) / t.cost_unit
        assert wealth.notna().equals(ok)
        np.testing.assert_allclose(wealth[ok], t.loc[ok, f"mult{h}"], rtol=1e-9)
        np.testing.assert_allclose(
            (wealth[ok] ** (1 / h) - 1) * 100, t.loc[ok, f"cagr{h}"], atol=1e-8
        )
    t["paired"] = t.trade2.eq("ok") & t.trade4.eq("ok")
    assert t.paired.sum() == 1878 and t.paired.equals(t.trade4.eq("ok"))
    # 原现金不复投。站在两年末，剩余股票和新增派息需弥补多少，按当时持股价值计算。
    t["second_multiple"] = (t.terminal4 + t.paid4 - t.paid2) / t.terminal2
    for rate in RATES:
        t[f"required_second_{rate}"] = (
            t.cost_unit * hurdle(4, rate) - t.paid2
        ) / t.terminal2
        ok = t.paired
        assert (
            t.loc[ok, "second_multiple"]
            .ge(t.loc[ok, f"required_second_{rate}"])
            .equals(t.loc[ok, "mult4"].ge(hurdle(4, rate)))
        )
    return t


def groups(t: Any) -> list:
    return [
        ("all", t),
        ("spaced", t[t.spaced]),
        ("early", t[t.year <= 2018]),
        ("late", t[t.year > 2018]),
        ("single", t[t.hits.eq(1)]),
        *((name, t[t[name]]) for name in NAMES),
    ]


def cross(t: Any) -> Any:
    """在相同的双期限交易上，交叉变动起点筛选和期末考核目标。"""
    rows = []
    for scope, z in groups(t):
        for ph in HORIZONS:
            for pr in RATES:
                starts = z[z[f"pass{ph}_{pr}"]]
                a = starts[starts.paired]
                for h in HORIZONS:
                    m = a[f"mult{h}"]
                    for rate in RATES:
                        rows.append(
                            {
                                "scope": scope,
                                "price_h": ph,
                                "price_rate": pr,
                                "actual_h": h,
                                "actual_rate": rate,
                                "starts": len(starts),
                                "pending": starts.trade4.isna().sum(),
                                "unfilled": starts.trade4.eq("首笔未成").sum(),
                                "missing": starts.trade4.eq("缺行情").sum(),
                                "paired": len(a),
                                "firms": a.code.nunique(),
                                "wins": m.ge(hurdle(h, rate)).sum(),
                                "losses": m.lt(1).sum(),
                                "median_cagr": a[f"cagr{h}"].median()
                                if len(a)
                                else np.nan,
                            }
                        )
    return pd.DataFrame(rows)


def transitions(t: Any) -> Any:
    """保留两年有结果但四年缺行情的样本，回本上下界只针对这些已知两年亏损。"""
    rows = []
    for scope, z in groups(t):
        for rate in RATES:
            for condition, start in [
                ("any", z),
                ("two", z[z[f"pass2_{rate}"]]),
                ("four", z[z[f"pass4_{rate}"]]),
                ("only2", z[z[f"pass2_{rate}"] & ~z[f"pass4_{rate}"]]),
            ]:
                due = start[start.year.le(2021)]
                a = due[due.paired]
                unknown = due[due.trade2.eq("ok") & due.trade4.eq("缺行情")]
                miss_loss = unknown.mult2.lt(1).sum()
                two = a.mult2.ge(hurdle(2, rate))
                four = a.mult4.ge(hurdle(4, rate))
                loss2 = a.mult2.lt(1)
                loss4 = a.mult4.lt(1)
                back = (loss2 & ~loss4).sum()
                denominator = loss2.sum() + miss_loss
                recovered = a.loc[loss2, f"required_second_{rate}"]
                # 若存量现金已超过目标，则无需再增长，不对负数开方。
                requirement = (recovered.clip(lower=0) ** 0.5 - 1) * 100
                rows.append(
                    {
                        "scope": scope,
                        "rate": rate,
                        "filter": condition,
                        "due": len(due),
                        "paired": len(a),
                        "both": (two & four).sum(),
                        "only2": (two & ~four).sum(),
                        "only4": (~two & four).sum(),
                        "neither": (~two & ~four).sum(),
                        "loss_both": (loss2 & loss4).sum(),
                        "back": back,
                        "new_loss": (~loss2 & loss4).sum(),
                        "back_to_target": (loss2 & four).sum(),
                        "win_to_loss": (two & loss4).sum(),
                        "more_wealth": a.mult4.gt(a.mult2).sum(),
                        "missing_with_loss": miss_loss,
                        "missing_with_win": unknown.mult2.ge(hurdle(2, rate)).sum(),
                        "back_low": back / denominator if denominator else np.nan,
                        "back_high": (back + miss_loss) / denominator
                        if denominator
                        else np.nan,
                        "median_required_cagr": requirement.median()
                        if len(requirement)
                        else np.nan,
                    }
                )
    return pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    g = freeze(x)
    t = replay(g, attach(x))
    matrix = cross(t)
    changes = transitions(t)
    assert (
        changes[["both", "only2", "only4", "neither"]].sum(axis=1) == changes.paired
    ).all()
    assert (
        matrix[["paired", "pending", "unfilled", "missing"]].sum(axis=1)
        == matrix.starts
    ).all()
    DEST.mkdir(parents=True, exist_ok=True)
    for name, frame in [("cases", t), ("matrix", matrix), ("transitions", changes)]:
        frame.to_csv(DEST / f"{name}.csv", index=False)
    print(
        matrix[
            (matrix.scope == "all")
            & (matrix.price_h == matrix.actual_h)
            & (matrix.price_rate == matrix.actual_rate)
        ].to_string(index=False)
    )
    print(
        changes[(changes.scope == "all") & (changes.rate == 8)].to_string(index=False)
    )


if __name__ == "__main__":
    main()
