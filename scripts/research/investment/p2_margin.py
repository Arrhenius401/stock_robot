"""研究 P2-E 安全边际。按行情普通 PE 计算情景折价，检验偏差、严重损失和回撤。"""

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release
from effects import KEY, NAMES, OUT
from p1 import paths
from p2 import attach, inputs, spaced
from p2_bridge import TARGET
from p2_safety import matches, rolling

DEST = OUT / "p2_margin"
BANDS = ["negative", "0_10", "10_20", "20_30", "30_plus"]


def freeze(x: Any) -> Any:
    """不按未来成交、终值倍数或财报完整度选样。去重先锁定整个价格可比池。"""
    pool = x.any_core & x.pe0.gt(0) & x.ref_pe0.gt(0)
    cols = [
        *KEY,
        "year",
        "period",
        "era",
        "industry",
        "close",
        "pe0",
        "ref_pe0",
        "p0",
        "above",
        "cash3",
        "r0",
        "quality",
        *NAMES,
    ]
    g = x.loc[pool, cols].copy()
    g["endpoint"] = g.close * g.ref_pe0 / g.pe0
    g["scenario"] = g.endpoint / TARGET
    g["margin"] = 1 - g.close / g.scenario
    g["passed"] = g.margin.ge(0)
    g["band"] = pd.cut(
        g.margin, [-np.inf, 0, 0.1, 0.2, 0.3, np.inf], labels=BANDS, right=False
    )
    g["spaced"] = g.index.isin(spaced(g, 4).index)
    # 利润和倍数同时变动时相乘。按相同比例回落计算两者各自容许的降幅。
    g["equal_shock"] = 1 - np.sqrt(1 - g.margin)
    assert g.passed.equals(g.close.le(g.scenario))
    assert len(g) == 2432 and g.passed.sum() == 1131
    return g


def observed(g: Any, y: Any) -> Any:
    """按实际初始持股重建含息路径；只有末期正 PE 才能拆分市场隐含的每股盈利项。"""
    t = g.join(
        y[
            [
                "trade2",
                "trade4",
                "end2",
                "end4",
                "mult2",
                "mult4",
                "cost",
                "held",
                "filled",
                "fp4",
                "cagr4",
                "win4",
                "loss4",
            ]
        ]
    )
    t = t.copy()
    route = paths(t)
    t = t.join(route[route.h.eq(4)].set_index("row").drop(columns="h"))
    ok = t.trade4.eq("ok")
    assert t.trade4.isna().equals(t.year.gt(2021))
    assert t.gain.notna().equals(ok)
    t["unit_cost"] = t.cost / t.held
    t["terminal"] = (1 + t.price_gain / 100) * t.unit_cost
    t["paid"] = 4 * t.dividend / 100 * t.unit_cost
    np.testing.assert_allclose(
        t.mult4[ok], ((t.terminal + t.paid) / t.unit_cost)[ok], atol=1e-9
    )
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    assert (
        rel.digest
        == hist.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, part in t.groupby("code"):
        venue = "sh" if code.startswith("6") else "sz"
        raw = json.loads(rel.read(f"daily/{venue}.{code}.json"))
        assert raw["fields"][7] == "peTTM"
        bars = {b[0]: b for b in raw["rows"]}
        reports = {r.period: r for r in hist.reports(code)}
        for r in part.itertuples():
            assert np.isclose(float(bars[r.day][7]), r.pe0)
            day = date.fromisoformat(r.day)
            a = reports[date.fromisoformat(r.period)]
            parent0 = rolling(reports, a, 0, "profit", day)
            parent4 = rolling(reports, a, 4, "profit", day)
            end_pe = np.nan
            if r.trade4 == "ok":
                end_pe = float(bars[r.end4][7] or np.nan)
            rows.append((r.Index, parent0, parent4, end_pe))
    t = t.join(
        pd.DataFrame(rows, columns=["row", "parent0", "parent4", "end_pe"]).set_index(
            "row"
        )
    )
    t["pe_valid"] = ok & t.end_pe.gt(0)
    t["profit_down"] = t.fp4.lt(t.p0).where(t.fp4.notna())
    t["profit_negative"] = t.fp4.lt(0).where(t.fp4.notna())
    t["win"] = t.win4.eq(100).where(ok)
    t["loss"] = t.loss4.eq(100).where(ok)
    t["half"] = t.mult4.le(0.5).where(ok)
    t["deep"] = t.depth.ge(50).where(ok)
    # 下式逐笔恒等。期末价格偏差需要的折价，另加成本差和税前派息的修正。
    t["price_error"] = 1 - t.terminal / t.endpoint
    t["entry_error"] = TARGET * (t.unit_cost - t.close) / t.endpoint
    t["cash_relief"] = t.paid / t.endpoint
    t["required"] = t.price_error + t.entry_error - t.cash_relief
    t["price_ok"] = t.price_error.le(t.margin).where(ok)
    assert t.required[ok].le(t.margin[ok]).eq(t.win[ok]).all()
    # 以行情 PE 解释期末持股市值变化。实际现金和成本保持不变，不能将折算盈利称为报表每股收益。
    t["multiple_factor"] = t.end_pe.where(t.pe_valid) / t.ref_pe0
    t["profit_factor"] = t.terminal / t.endpoint / t.multiple_factor
    t["joint_shortfall"] = 1 - t.multiple_factor * t.profit_factor
    np.testing.assert_allclose(t.joint_shortfall[t.pe_valid], t.price_error[t.pe_valid])
    for name in ("multiple", "profit"):
        error = 1 - t[f"{name}_factor"] + t.entry_error - t.cash_relief
        t[f"{name}_alone"] = error.le(t.margin).where(t.pe_valid)
    t["joint_miss"] = (
        t.profit_alone.eq(True) & t.multiple_alone.eq(True) & t.win.eq(False)
    ).where(t.pe_valid)
    # 表内归母只检查符号冲突，不用总利润倒推股本或每股增长。
    t["sign_ok"] = t.parent0.gt(0) & t.parent4.gt(0) & t.pe_valid
    return t


def summaries(t: Any) -> Any:
    rows = []
    samples = [
        ("all", t),
        ("spaced", t[t.spaced]),
        *t.groupby("era"),
        ("above", t[t.above]),
        ("rest", t[~t.above]),
        ("cash3", t[t.cash3]),
        ("other_cash", t[~t.cash3]),
        ("complete_path", t[t.missing.eq(0)]),
        ("pe_check", t[t.sign_ok]),
    ]
    for scope, s in samples:
        for group, g in [
            ("all", s),
            ("passed", s[s.passed]),
            *s.groupby("band", observed=True),
        ]:
            ok = g[g.trade4.eq("ok")]
            v = g[g.pe_valid]
            rows.append(
                {
                    "scope": scope,
                    "group": str(group),
                    "n": len(g),
                    "firms": g.code.nunique(),
                    "ok": len(ok),
                    "trade_firms": ok.code.nunique(),
                    "unfilled": g.trade4.eq("首笔未成").sum(),
                    "pending": g.trade4.isna().sum(),
                    "missing": g.trade4.eq("缺行情").sum(),
                    "operating": g.profit_down.count(),
                    "down": int(g.profit_down.sum()),
                    "red": int(g.profit_negative.sum()),
                    **{
                        k: int(ok[k].sum())
                        for k in ("win", "loss", "half", "deep", "price_ok")
                    },
                    **{
                        k: ok[k].median() if len(ok) else np.nan
                        for k in ("depth", "cagr4", "margin", "required", "price_error")
                    },
                    "path_gap": ok.missing.gt(0).sum(),
                    "corrected_up": (ok.price_ok.eq(False) & ok.win.eq(True)).sum(),
                    "corrected_down": (ok.price_ok.eq(True) & ok.win.eq(False)).sum(),
                    "pe_valid": len(v),
                    "pe_wins": int(v.win.sum()),
                    "excluded_losses": int(ok.loc[~ok.pe_valid, "loss"].sum()),
                    "miss_profit_only": (
                        v.win.eq(False)
                        & v.profit_alone.eq(False)
                        & v.multiple_alone.eq(True)
                    ).sum(),
                    "miss_multiple_only": (
                        v.win.eq(False)
                        & v.profit_alone.eq(True)
                        & v.multiple_alone.eq(False)
                    ).sum(),
                    "miss_both": (
                        v.win.eq(False)
                        & v.profit_alone.eq(False)
                        & v.multiple_alone.eq(False)
                    ).sum(),
                    "joint_miss": int(v.joint_miss.sum()),
                }
            )
    result = pd.DataFrame(rows)
    assert (
        result[
            [
                "miss_profit_only",
                "miss_multiple_only",
                "miss_both",
                "joint_miss",
                "pe_wins",
            ]
        ]
        .sum(axis=1)
        .eq(result.pe_valid)
        .all()
    )
    return result


def compare(pairs: Any, t: Any) -> tuple[Any, Any]:
    """先按盈利能力和杠杆配对，再逐项比较。未成交另保留一次买入失败后持有现金的结果。"""
    metrics = ["profit_down", "profit_negative", "win", "loss", "half", "deep", "cagr4"]
    data = t[metrics].copy()
    for k in ("win", "loss", "half", "deep", "cagr4"):
        data["cash_" + k] = data[k].astype(float).mask(t.trade4.eq("首笔未成"), 0.0)
    for side in ("left", "right"):
        pairs = pairs.join(
            data.loc[pairs[side]].reset_index(drop=True).add_prefix(side + "_")
        )
    rows = []
    for label, g in [
        ("all", pairs),
        ("spaced", pairs[pairs.spaced]),
        *pairs.groupby("era"),
    ]:
        for k in data:
            left, right = "left_" + k, "right_" + k
            v = g.dropna(subset=[left, right])
            d = v[left].astype(float) - v[right].astype(float)
            omit = pd.Series([d[v.industry.ne(i)].mean() for i in v.industry.unique()])
            rows.append(
                {
                    "scope": label,
                    "metric": k,
                    "pairs": len(g),
                    "n": len(v),
                    "industry_count": v.industry.nunique(),
                    "dates": v.day.nunique(),
                    "pass_mean": v[left].mean(),
                    "fail_mean": v[right].mean(),
                    "difference": d.mean(),
                    "day_mean": d.groupby(v.day).mean().mean(),
                    "omit_min": omit.min(),
                    "omit_max": omit.max(),
                }
            )
    return pairs, pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    g = freeze(x)
    # 检验变量本身依赖 PE，不再以 PE 控制分组。
    pairs = matches(x, g.passed, "margin", price=False)
    t = observed(g, attach(x))
    assert not t.duplicated(KEY).any() and t.trade4.eq("ok").sum() == 1878
    s = summaries(t)
    pairs, comparison = compare(pairs, t)
    DEST.mkdir(exist_ok=True, parents=True)
    t.to_csv(DEST / "cases.csv", index=False)
    s.to_csv(DEST / "summary.csv", index=False)
    pairs.to_csv(DEST / "pairs.csv", index=False)
    comparison.to_csv(DEST / "comparisons.csv", index=False)
    print(s[s.scope.eq("all")].round(3).to_string(index=False))


if __name__ == "__main__":
    main()
