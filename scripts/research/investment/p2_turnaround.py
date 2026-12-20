"""研究 P2-D 困境反转。分开下滑前利润、恢复路径、普通 PE 情景和真实股票回报。"""

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release, offset
from effects import KEY, OUT
from intrinsic import DISCOUNT, TERMINAL_GROWTH, TERMINAL_ROE, stable_multiple
from p1 import paths
from p2 import attach, inputs, spaced
from p2_bridge import TARGET
from p2_safety import rolling

DEST = OUT / "p2_turnaround"
STABLE = stable_multiple(DISCOUNT, TERMINAL_GROWTH, TERMINAL_ROE)


def baseline(x: Any, hist: Any) -> Any:
    """只按起点资料重建三期归母利润及流动比率。保留已恢复和仍待恢复的企业。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest
        == hist.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    cols = [
        *KEY,
        "period",
        "year",
        "era",
        "industry",
        "close",
        "pe0",
        "ref_pe0",
        "annual",
        "regular",
        "p0",
        "p1",
        "p2",
        "c0",
        "hits",
        "value",
        "cycle",
        "growth",
        "income",
    ]
    g = x.loc[x.turn, cols].copy()
    assert len(g) == 264 and g.p2.gt(0).all() and g.p1.le(0.8 * g.p2).all()
    assert g.p0.gt(g.p1).all() and g.p0.gt(0).all() and g.c0.gt(0).all()
    g["spaced"] = g.index.isin(spaced(g, 4).index)
    g["restored"] = g.p0.ge(g.p2)
    assert g.restored.sum() == 145
    rows = []
    for code, group in g.groupby("code"):
        reports = {a.period: a for a in hist.reports(code)}
        raw = json.loads(rel.read(f"eastmoney-financial-snapshots/{code}.json"))
        items = {v["REPORT_DATE"][:10]: v for v in raw}
        assert len(items) == len(raw)
        for r in group.itertuples():
            start = date.fromisoformat(r.day)
            a = reports[date.fromisoformat(r.period)]
            item = items[r.period]
            assert item["SECURITY_CODE"] == code and item["ORG_CODE"] == a.issuer
            assert item["NOTICE_DATE"][:10] == str(a.notice) < r.day
            current = item["LIABILITY"] * item["CL_TL"] / 100
            # 沿用 P2-A 的可比范围，异常负债占比只影响流动性分组。
            valid = (
                current > 0
                and 0 < item["CL_TL"] <= 100
                and 0 <= item["SD"] <= item["LD"]
            )
            assert np.isclose(
                item["TOTAL_ASSETS_PK"] * item["CA_TA"] / 100 / current,
                item["LD"],
                rtol=1e-8,
            )
            row = {
                "row": r.Index,
                "current_share": item["CL_TL"],
                "current_ratio": item["LD"] if valid else np.nan,
                "cash_to_current": r.c0 / current if valid else np.nan,
            }
            for j in range(3):
                row[f"net{j}"] = rolling(reports, a, -j, "profit", start)
                assert np.isclose(
                    rolling(reports, a, -j, "adjusted", start),
                    getattr(r, f"p{j}"),
                    rtol=1e-9,
                )
            rows.append(row)
    g = g.join(pd.DataFrame(rows).set_index("row"))
    g["tight"] = g.current_ratio.lt(1).where(g.current_ratio.notna())
    # 普通 PE 对应归母口径。另做同样出现下滑和恢复的子样本，防止混同扣非口径。
    g["consistent"] = (
        g.net2.gt(0) & g.net1.le(0.8 * g.net2) & g.net0.gt(g.net1) & g.net0.gt(0)
    )
    ok = g.net2.gt(0) & g.net0.gt(0) & g.pe0.gt(0)
    g["eligible"] = ok & g.ref_pe0.gt(0)
    # 假设股数不变，前两年的归母总利润相对当前之比只用作每股盈利倍数情景。
    # 绝不把倒推的股数或情景增长记成实际每股盈利。
    g["prior_factor"] = (g.net2 / g.net0).where(ok)
    g["need_factor"] = (TARGET * g.pe0 / g.ref_pe0).where(g.eligible)
    g["need_vs_prior"] = g.need_factor / g.prior_factor
    g["prior_price"] = g.close / g.need_vs_prior
    g["flat_price"] = g.close / g.need_factor
    g["dip_price"] = g.flat_price * g.net1.where(g.net1.gt(0)) / g.net0
    g["prior_cash_price"] = g.prior_price + 4 * g.annual.where(g.regular, 0.0) / TARGET
    g["prior_fixed_price"] = g.close * g.prior_factor * STABLE / g.pe0 / TARGET
    g["prior_own_price"] = g.close * g.prior_factor / TARGET
    assert g.prior_price.notna().equals(g.eligible)
    assert g.need_vs_prior.le(1).equals(g.prior_price.ge(g.close))
    return g


def realized(g: Any, y: Any, hist: Any) -> Any:
    """先冻结价格情景，再用未来四个同季滚动年度验证，缺结果不作修复失败。"""
    t = g.join(
        y[
            [
                "fp1",
                "fp2",
                "fp4",
                "trade2",
                "trade4",
                "filled",
                "held",
                "cost",
                "end2",
                "end4",
                "mult2",
                "mult4",
                "win4",
                "loss4",
                "cagr4",
            ]
        ]
    )
    rows = []
    for code, group in t.groupby("code"):
        reports = {a.period: a for a in hist.reports(code)}
        for r in group.itertuples():
            start = date.fromisoformat(r.day)
            a = reports[date.fromisoformat(r.period)]
            # 两年时点只查当时能看到的同期财报。未来是否再度下滑不能用于当时的复查。
            period = offset(a.period, 8)
            visible = all(
                q in reports
                and reports[q].notice is not None
                and str(reports[q].notice) < r.end2
                for q in (
                    period,
                    offset(period, -(period.month // 3)),
                    offset(period, -4),
                )
            )
            row = {
                "row": r.Index,
                "net_end": rolling(reports, a, 4, "profit", start),
                "visible2": visible,
                "cash_at2": rolling(reports, a, 2, "cashflow", start)
                if visible
                else np.nan,
            }
            for j in range(1, 5):
                value = rolling(reports, a, j, "adjusted", start)
                if j != 3:
                    assert np.isclose(value, getattr(r, f"fp{j}"), equal_nan=True)
                else:
                    row["fp3"] = value
            rows.append(row)
    t = t.join(pd.DataFrame(rows).set_index("row"))
    assert t.trade4.isna().equals(t.year.gt(2021))
    assert t.fp2.count() == 263 and t.fp2.ge(t.p2).sum() == 174
    # 预先保留首笔未成，成交后按当时实持股数计入现金与送转。
    series = paths(t)
    t = t.join(
        series[series.h.eq(4)].set_index("row")[
            ["price_gain", "gain", "dividend", "depth", "missing"]
        ]
    )
    good = t.trade4.eq("ok")
    assert t.gain.notna().equals(good)
    assert np.allclose((t.price_gain + 4 * t.dividend)[good], (t.mult4[good] - 1) * 100)
    assert t.loc[good, "win4"].eq(100).equals(t.loc[good, "mult4"].ge(TARGET))
    t["half"] = t.mult4.le(0.5).where(good)
    t["price_up"] = t.price_gain.gt(0).where(good)
    t["persistent"] = (t.mult2.lt(1) & t.mult4.lt(1)).where(t.mult2.notna() & good)
    t["met2"] = t.fp2.ge(t.p2).where(t.fp2.notna())
    t["met4"] = t.fp4.ge(t.p2).where(t.fp4.notna())
    t["red4"] = t.fp4.le(0).where(t.fp4.notna())
    t["up4"] = t.fp4.gt(t.p0).where(t.fp4.notna())
    # 两年后在相同恢复基准上比较后续结果。原持有人分红留作现金，未模拟卖出再买。
    t["review"] = t.met2.eq(True) & t.visible2
    t["covered2"] = t.cash_at2.ge(t.fp2).where(t.review & t.cash_at2.notna())
    t["after2"] = (100 * (t.mult4 / t.mult2 - 1)).where(
        good & t.trade2.eq("ok") & t.mult2.gt(0)
    )
    t["retained"] = t.met4.where(t.review)
    f = t[["p0", "fp1", "fp2", "fp3", "fp4"]]
    complete = f.notna().all(axis=1)
    over = f.ge(t.p2, axis=0)
    t["first"] = np.where(over.any(axis=1), over.to_numpy().argmax(axis=1), -1)
    t["first"] = t["first"].where(complete)
    # 只观察年度快照，记录首次达到旧水平后是否又跌回旧水平以下。
    t["slipped"] = (
        (over.cummax(axis=1) & ~over).any(axis=1).where(complete & over.any(axis=1))
    )
    t["path"] = np.select(
        [~complete, t["first"].eq(-1), t.met4.eq(False), t.slipped.eq(True)],
        ["不完整", "始终未达", "曾达后跌回", "跌回后再达"],
        default="首次达到后未跌回",
    )
    t["state4"] = np.select(
        [~t.fp4.notna(), t.met4.eq(True), t.fp4.gt(t.p1)],
        ["未知", "达到下滑前", "高于低点但未恢复"],
        default="不及或等于低点",
    )
    # 总利润与隐含门槛比较仅测算无稀释情景，和真实投资结果分别记录。
    t["actual_vs_prior"] = (t.net_end / t.net2).where(t.eligible)
    t["met_need"] = t.actual_vs_prior.ge(t.need_vs_prior).where(
        t.actual_vs_prior.notna()
    )
    return t


def summarize(t: Any) -> tuple[Any, Any]:
    rows = []
    checks = []
    for label, z in [
        ("all", t),
        ("spaced", t[t.spaced]),
        ("single", t[t.hits.eq(1)]),
        ("consistent", t[t.consistent]),
        ("consistent_spaced", t[t.consistent & t.spaced]),
        ("early", t[t.era.eq("early")]),
        ("late", t[t.era.eq("late")]),
    ]:
        for name in (
            "all",
            "restored",
            "path",
            "state4",
            "met2",
            "met4",
            "tight",
            "retained",
            "covered2",
            "met_need",
        ):
            groups = [("all", z)] if name == "all" else z.groupby(name, observed=True)
            for side, s in groups:
                rows.append(
                    {"scope": label, "feature": name, "group": side, **stats(s)}
                )
        for col in (
            "flat_price",
            "prior_price",
            "dip_price",
            "prior_cash_price",
            "prior_fixed_price",
            "prior_own_price",
        ):
            g = z[z.eligible & z[col].notna()]
            for side, s in g.groupby(g[col].ge(g.close)):
                checks.append(
                    {"scope": label, "scenario": col, "pass": side, **stats(s)}
                )
    return pd.DataFrame(rows), pd.DataFrame(checks)


def stats(s: Any) -> dict:
    traded = s[s.trade4.eq("ok")]
    later = traded.after2.dropna()
    return {
        "n": len(s),
        "firms": s.code.nunique(),
        "fp2": s.met2.count(),
        "met2": int(s.met2.sum()),
        "fp4": s.met4.count(),
        "met4": int(s.met4.sum()),
        "red4": int(s.red4.sum()),
        "up4": int(s.up4.sum()),
        "pending": s.trade4.isna().sum(),
        "unfilled": s.trade4.eq("首笔未成").sum(),
        "missing": s.trade4.eq("缺行情").sum(),
        "trades": len(traded),
        "traded_firms": traded.code.nunique(),
        "price_up": int(traded.price_up.sum()),
        "loss": int(traded.loss4.eq(100).sum()),
        "wins": int(traded.win4.eq(100).sum()),
        "half": int(traded.half.sum()),
        "persistent": int(traded.persistent.sum()),
        "after2_n": len(later),
        "after2_loss": later.lt(0).sum(),
        "after2_median": later.median() if len(later) else np.nan,
        "cagr": traded.cagr4.median() if len(traded) else np.nan,
        "drawdown": traded.depth.median() if len(traded) else np.nan,
    }


def main() -> None:
    x = inputs()
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    g = baseline(x, hist)
    t = realized(g, attach(x), hist)
    assert (
        len(t) == 264 and not t.duplicated(KEY).any() and t.trade4.eq("ok").sum() == 216
    )
    summary, scenarios = summarize(t)
    DEST.mkdir(exist_ok=True, parents=True)
    for name, table in [("cases", t), ("summary", summary), ("scenarios", scenarios)]:
        table.to_csv(DEST / f"{name}.csv", index=False)
    print(
        summary[
            (summary.scope == "all") & summary.feature.isin(["all", "path"])
        ].to_string(index=False)
    )
    print(
        scenarios[
            scenarios.scope.eq("all") & scenarios.scenario.eq("prior_price")
        ].to_string(index=False)
    )


if __name__ == "__main__":
    main()
