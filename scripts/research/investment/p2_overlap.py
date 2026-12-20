"""P2-E 诊断。旧四年参考价与普通 PE 情景共用公司日、交易和考核目标。"""

from typing import Any

import numpy as np
import pandas as pd
from effects import KEY, NAMES, OUT
from p2 import attach, inputs, spaced
from p2_bridge import TARGET
from p2_targets import freeze, replay

DEST = OUT / "p2_overlap"
ORDER = ("both", "old_only", "pe_only", "neither")


def compare(x: Any, g: Any) -> Any:
    """先看能否估价，再比较是否通过。原规则把无法估价记作未通过，这里分开。"""
    z = x.loc[
        x.any_core,
        [
            *KEY,
            "year",
            "era",
            "industry",
            *NAMES,
            "hits",
            "close",
            "pe0",
            "ref_pe0",
            "ape",
            "ref_ape",
            "base",
            "p0",
            "shares",
            "dps",
            "ref4_8",
            "test4",
            "decision4",
        ],
    ].join(g[["price4_8", "pass4_8", "spaced"]])
    assert len(z) == 2510 and not z.duplicated(KEY).any()
    old = z.ref4_8.notna()
    pe = z.price4_8.notna()
    assert (~old).equals(z.decision4.eq("无法估价"))
    assert old.equals(z.base.gt(0) & z.ref_ape.gt(0))
    assert pe.equals(z.pe0.gt(0) & z.ref_pe0.gt(0))
    assert z.test4.equals(z.close.le(z.ref4_8))
    assert z.loc[pe, "pass4_8"].eq(z.loc[pe, "price4_8"].ge(z.loc[pe, "close"])).all()
    assert z.test4.sum() == 910 and z.pass4_8.eq(True).sum() == 1131
    z["coverage"] = np.select([old & pe, old, pe], ORDER[:3], default=ORDER[3])
    comparable = old & pe
    z["old_pass"] = z.test4.where(old)
    z["decision"] = pd.Series(
        np.select(
            [z.test4 & z.pass4_8.eq(True), z.test4, z.pass4_8.eq(True)],
            ORDER[:3],
            default=ORDER[3],
        ),
        index=z.index,
    ).where(comparable)
    z["flip"] = z.test4.ne(z.pass4_8).where(comparable)
    # 固定替换顺序，仅用于定位公式差异。旧股数可能后填，最后一步同时变化了盈利口径和同业倍数。
    z["without_cash"] = (z.base / z.shares * z.ref_ape / TARGET).where(comparable)
    z["current_adj"] = (z.p0 / z.shares * z.ref_ape / TARGET).where(comparable)
    np.testing.assert_allclose(
        (z.without_cash + 4 * z.dps / TARGET)[comparable], z.ref4_8[comparable]
    )
    for label, col in [("cash", "without_cash"), ("adjusted", "current_adj")]:
        z[label + "_pass"] = z[col].ge(z.close).where(comparable)
    z["spaced_joint"] = z.index.isin(spaced(z[comparable], 4).index)
    z["spaced_pool"] = z.index.isin(spaced(z, 4).index)
    return z


def outcomes(z: Any, g: Any, y: Any) -> Any:
    """普通 PE 专项完整重放 2,432 个起点。旧价专属及双方不可估的起点也保留原收益。"""
    t = z.join(
        y[
            [
                "trade4",
                "mult4",
                "win4",
                "loss4",
                "cagr4",
                "end4",
                "filled",
                "held",
                "cost",
            ]
        ]
    )
    g4 = g.join(y[["trade4"]])
    assert t.loc[g4.index, "trade4"].fillna("未到期").equals(g4.trade4.fillna("未到期"))
    # 复用 P2-E 期限脚本，含两年与四年送转、税前派息以及价格验证。
    paid = replay(g, y)
    t = t.join(paid[["paid4", "terminal4"]])
    ok = t.trade4.eq("ok")
    assert t.trade4.isna().equals(t.year.gt(2021))
    assert t.loc[ok, "mult4"].ge(TARGET).equals(t.loc[ok, "win4"].eq(100))
    assert t.loc[ok, "mult4"].lt(1).equals(t.loc[ok, "loss4"].eq(100))
    np.testing.assert_allclose(
        t.loc[ok, "cagr4"], (t.loc[ok, "mult4"] ** 0.25 - 1) * 100, atol=1e-8
    )
    t["half"] = t.mult4.le(0.5).where(ok)
    return t


def row(scope: str, key: str, s: Any) -> dict:
    ok = s[s.trade4.eq("ok")]
    return {
        "scope": scope,
        "group": key,
        "n": len(s),
        "firms": s.code.nunique(),
        "pending": s.trade4.isna().sum(),
        "missing": s.trade4.eq("缺行情").sum(),
        "unfilled": s.trade4.eq("首笔未成").sum(),
        "complete": len(ok),
        "traded_firms": ok.code.nunique(),
        "wins": ok.win4.eq(100).sum(),
        "losses": ok.loss4.eq(100).sum(),
        "halved": int(ok.half.sum()),
        "median_cagr": ok.cagr4.median() if len(ok) else np.nan,
        "mean_cagr": ok.cagr4.mean(),
    }


def tables(t: Any) -> tuple[Any, Any]:
    g = t[t.coverage.eq("both")]
    rows, steps = [], []
    for scope, z in [("coverage", t), ("pool_coverage", t[t.spaced_pool])]:
        rows.extend(row(scope, key, z[z.coverage.eq(key)]) for key in ORDER)
    for scope, z in [
        ("all", g),
        ("joint_spaced", g[g.spaced_joint]),
        ("pool_spaced", g[g.spaced_pool]),
        ("pe_spaced", g[g.spaced.eq(True)]),
        ("early", g[g.year <= 2018]),
        ("late", g[g.year > 2018]),
        ("single", g[g.hits.eq(1)]),
        *((k, g[g[k]]) for k in NAMES),
    ]:
        rows.extend(row(scope, key, z[z.decision.eq(key)]) for key in ORDER)
        rows.extend(
            row(scope, key, z[z.flip.eq(value)])
            for key, value in [("changed", True), ("same", False)]
        )
        rows.extend(row(scope, k, z[z[k].eq(True)]) for k in ("old_pass", "pass4_8"))
        # 分步翻转会互相抵消，不能相加当成最终差异。
        for a, b in [
            ("old_pass", "cash_pass"),
            ("cash_pass", "adjusted_pass"),
            ("adjusted_pass", "pass4_8"),
            ("old_pass", "pass4_8"),
        ]:
            steps.append(
                {
                    "scope": scope,
                    "from": a,
                    "to": b,
                    "n": len(z),
                    "before": int(z[a].sum()),
                    "after": int(z[b].sum()),
                    "lost": int((z[a].eq(True) & z[b].eq(False)).sum()),
                    "added": int((z[a].eq(False) & z[b].eq(True)).sum()),
                }
            )
    return pd.DataFrame(rows), pd.DataFrame(steps)


def main() -> None:
    x = inputs()
    g = freeze(x)
    z = compare(x, g)
    t = outcomes(z, g, attach(x))
    stats, steps = tables(t)
    assert (
        stats[["pending", "missing", "unfilled", "complete"]]
        .sum(axis=1)
        .equals(stats.n)
    )
    assert (
        stats[stats.scope.eq("all") & stats.group.isin(ORDER)].n.sum() == t.flip.count()
    )
    DEST.mkdir(exist_ok=True, parents=True)
    for name, table in [("cases", t), ("summary", stats), ("steps", steps)]:
        table.to_csv(DEST / f"{name}.csv", index=False)
    print(
        stats[stats.scope.isin(["all", "joint_spaced", "coverage"])]
        .round(3)
        .to_string(index=False)
    )
    print(steps[steps.scope.eq("all")].to_string(index=False))


if __name__ == "__main__":
    main()
