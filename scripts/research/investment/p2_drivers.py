"""研究 P2-B。固定收入与盈利率假设，核对扣非利润误差。原每股算法仅供追溯。"""

from typing import Any

import numpy as np
import pandas as pd
from effects import BASE, KEY, NAMES, OUT, read
from p2 import attach, inputs, spaced
from p2_safety import matches

DEST = OUT / "p2_drivers"
MODELS = ("flat", "sales", "margin", "both")


def start() -> Any:
    """沿用 P2-A 连续盈利且无联合预警的范围，按起点信息确定可预测样本。"""
    x = inputs()
    source = read(BASE.parent / "industry/source.csv")
    g = x.merge(source[[*KEY, "s2"]], on=KEY, how="left", validate="1:1")
    assert g[KEY].equals(x[KEY])
    pool = g.stable & g.alert.eq(0)
    g["eligible"] = pool & g[["s0", "s1", "s2"]].gt(0).all(axis=1)
    g["gap"] = (g.c0 + g.c1 + g.c2).lt(g.p0 + g.p1 + g.p2)
    assert pool.sum() == 4618 and (pool & g.gap).sum() == 1763
    # 601298 在 2020 年 9 月缺少两年前同期收入，无法计算收入复合增速。
    missing = g[pool & ~g.eligible]
    assert (
        missing[KEY].values.tolist() == [["601298", "2020-09-30"]]
        and missing.s2.isna().all()
    )
    return g


def predict(x: Any, h: int) -> Any:
    """收入取过去两个年度间隔的复合增速，利润率用三期中位数。均假设股本不变。"""
    g = x[x.eligible].copy()
    g["spaced"] = g.index.isin(spaced(g, h).index)
    margin = pd.concat([g[f"p{i}"] / g[f"s{i}"] for i in range(3)], axis=1)
    g["m0"] = g.p0 / g.s0
    g["typical"] = margin.median(axis=1, skipna=False)
    g["projected"] = g.s0 * (g.s0 / g.s2) ** (h / 2)
    g["flat"] = g.p0
    g["sales"] = g.projected * g.m0
    g["margin"] = g.s0 * g.typical
    g["both"] = g.projected * g.typical
    assert np.isfinite(g[list(MODELS)]).all().all()
    return g


def evaluate(g: Any, y: Any, h: int, basis: str) -> Any:
    """主检验以起点收入归一化。旧股本有跨期重复问题，单独保留旧口径诊断。"""
    g = g.copy()
    g["h"] = h
    g["basis"] = basis
    g["actual"] = y[f"converted{h}" if basis == "legacy" else f"fp{h}"]
    g["total"] = y[f"fp{h}"]
    g["revenue"] = y[f"fs{h}"]
    g["mature"] = g.year.le(2025 - h)
    assert g.loc[~g.mature, "actual"].isna().all()
    g["unit"] = 100 / (g.cap if basis == "legacy" else g.s0)
    for k in MODELS:
        g["err_" + k] = (g[k] - g.actual) * g.unit
    # 按收入、利润率、旧股本折算的顺序替换。总利润口径第三项恒为零。
    valid = g.revenue.gt(0) & g.total.notna() & g.actual.notna()
    g["sales_error"] = ((g.projected - g.revenue) * g.typical * g.unit).where(valid)
    g["margin_error"] = ((g.revenue * g.typical - g.total) * g.unit).where(valid)
    g["capital_error"] = ((g.total - g.actual) * g.unit).where(valid)
    components = g[["sales_error", "margin_error", "capital_error"]]
    assert np.allclose(components.sum(axis=1, min_count=3)[valid], g.err_both[valid])
    return g


def summarize(g: Any) -> Any:
    """完整样本、时间分段、企业去重、现金缺口和原五类，保留每项的有效分母。"""
    stats = []
    for scope, part in [
        ("all", g),
        ("spaced", g[g.spaced]),
        *g.groupby("era"),
        ("gap", g[g.gap]),
        ("covered", g[~g.gap]),
        # 诊断反向购买极值的影响，保留主表的全部起点。
        ("without_002352", g[g.code.ne("002352")]),
        *((k, g[g[k]]) for k in NAMES),
    ]:
        ok = part[part.actual.notna()]
        for k in MODELS:
            error = ok["err_" + k]
            delta = error.abs() - ok.err_flat.abs()
            row = {
                "basis": g.basis.iloc[0],
                "h": int(g.h.iloc[0]),
                "scope": scope,
                "model": k,
                "starts": len(part),
                "mature": part.mature.sum(),
                "n": len(ok),
                "firms": ok.code.nunique(),
                "bias": error.median(),
                "med_abs": error.abs().median(),
                "p90": error.abs().quantile(0.9),
                "better": 100 * delta.lt(-1e-10).mean(),
                "tie": 100 * delta.abs().le(1e-10).mean(),
                "firm_diff": delta.groupby(ok.code).mean().mean(),
                "day_diff": delta.groupby(ok.day).mean().mean(),
                "down": 100 * ok.actual.lt(ok.p0).mean(),
                "loss": 100 * ok.actual.lt(0).mean(),
            }
            if k == "both" and len(ok):
                row["decomposed"] = ok.sales_error.count()
                for component in ("sales_error", "margin_error", "capital_error"):
                    row[component] = ok[component].abs().median()
            stats.append(row)
    return pd.DataFrame(stats)


def paired_errors(g: Any, pairs: Any) -> Any:
    """沿用 P2-A 的含估值配对。缺收入的观察连同对侧一起排除，不重新配对。"""
    left, right = (
        g.reindex(pairs[k]).reset_index(drop=True) for k in ("left", "right")
    )
    valid = left.actual.notna() & right.actual.notna()
    t = pairs[valid].copy()
    assert left.loc[valid, "gap"].all() and not right.loc[valid, "gap"].any()
    t["h"] = int(g.h.iloc[0])
    for side, part in [("gap", left), ("covered", right)]:
        t[side + "_down"] = part.actual.lt(part.p0)
        for k in MODELS:
            t[f"{side}_{k}"] = part["err_" + k]
    return t


def main() -> None:
    x = start()
    forecasts = [predict(x, h) for h in [2, 4]]
    pairs = matches(x, x.loc[x.stable & x.alert.eq(0), "gap"], "cash_gap", price=True)
    y = attach(x)
    source = read(BASE.parent / "industry/source.csv")
    y = y.merge(source[[*KEY, "fs2", "fs4"]], on=KEY, how="left", validate="1:1")
    assert x[KEY].equals(y[KEY])
    studies = [
        evaluate(g, y, h, basis)
        for basis in ("total", "legacy")
        for g, h in zip(forecasts, [2, 4], strict=True)
    ]
    stats = pd.concat([summarize(g) for g in studies], ignore_index=True)
    keys = [
        *KEY,
        "industry",
        "year",
        "era",
        *NAMES,
        "gap",
        "spaced",
        "basis",
        "h",
        "mature",
        "p0",
        "s0",
        "s1",
        "s2",
        "cap",
        "m0",
        "typical",
        "projected",
        *MODELS,
        "revenue",
        "total",
        "actual",
        *("err_" + k for k in MODELS),
        "sales_error",
        "margin_error",
        "capital_error",
    ]
    DEST.mkdir(exist_ok=True, parents=True)
    pd.concat(studies)[keys].to_csv(DEST / "cases.csv", index=False)
    stats.to_csv(DEST / "results.csv", index=False)
    pd.concat(
        [paired_errors(g, pairs) for g in studies if g.basis.iloc[0] == "total"]
    ).to_csv(DEST / "pairs.csv", index=False)
    print(stats[stats.scope.eq("all")].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
