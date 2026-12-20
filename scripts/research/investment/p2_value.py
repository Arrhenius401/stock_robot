"""研究 P2-D 低估价值。检验盈利归一、破净与固定倍数，不以现有股本重建历史市值。"""

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release, offset
from effects import CELL, KEY, OUT, median_other
from p2 import attach, inputs, spaced
from p2_bridge import TARGET, holdings
from p2_safety import matches, rolling

DEST = OUT / "p2_value"


def normalize(x: Any, hist: Any) -> Any:
    """同日同行统一处理三期滚动归母利润，仅按当期与常态之比放大行情普通 PE。"""
    rows = []
    for code, g in x.groupby("code"):
        reports = {r.period: r for r in hist.reports(code)}
        for r in g.itertuples():
            a = reports[date.fromisoformat(r.period)]
            day = date.fromisoformat(r.day)
            assert str(a.notice) == r.seen < r.day
            rows.append(
                (r.Index, *[rolling(reports, a, -i, "profit", day) for i in range(3)])
            )
    cols = ["parent0", "parent1", "parent2"]
    z = x.join(pd.DataFrame(rows, columns=["row", *cols]).set_index("row")).copy()
    z["normal_parent"] = z[cols].median(axis=1, skipna=False)
    z["base_parent"] = np.minimum(z.parent0, z.normal_parent)
    z["high"] = z.parent0.gt(z.normal_parent).where(z.normal_parent.notna())
    # 只在正归母且中位数为正时换算，避免给暂时扭亏的企业强行套常态倍数。
    z["norm_pe"] = z.pe0 * z.parent0 / z.base_parent.where(z.base_parent.gt(0))
    z["peer_norm"] = z.groupby(CELL).norm_pe.transform(median_other)
    z["peer_same"] = (
        z.pe0.where(z.norm_pe.notna())
        .groupby([z.day, z.industry])
        .transform(median_other)
    )
    z["peer_changed"] = z.peer_same.notna() & ~np.isclose(z.peer_same, z.ref_pe0)
    z["comparable"] = z.norm_pe.notna() & z.peer_norm.notna()
    z["still_low"] = z.norm_pe.le(z.peer_norm).where(z.comparable)
    # 将同行样本变化和同行分母变化拆开，保留只动本公司时的反事实。
    z["alone"] = z.norm_pe.le(z.ref_pe0).where(z.comparable)
    z["same_pool"] = z.norm_pe.le(z.peer_same).where(z.comparable)
    z["book"] = z.pb0.lt(1)
    z["pe_room"] = 1 - z.pe0 / z.ref_pe0
    z["normal_drop"] = 1 - z.base_parent.where(z.base_parent.gt(0)) / z.parent0.where(
        z.parent0.gt(0)
    )
    z["relative_price"] = z.close * z.peer_norm / z.norm_pe
    z["book_price"] = z.close / z.pb0
    # 全部有正行情 PE 的企业参与冲突核对，事后剔除整组只作敏感性检验。
    z["conflict"] = z.pe0.gt(0) & z.parent0.le(0)
    z["conflict_cell"] = z.groupby(CELL).conflict.transform("any")
    z["spaced"] = z.index.isin(spaced(z[z.value], 4).index)
    return z


def reported_bps(snapshot: dict, report: Any, day: str, code: str) -> float:
    """只接受代码、报告期及公告日一致、交易日前可见的每股净资产。"""
    if not snapshot or report is None or not report.notice or str(report.notice) >= day:
        return np.nan
    if (
        snapshot["SECURITY_CODE"] != code
        or snapshot["ORG_CODE"] != report.issuer
        or snapshot["CURRENCY"] != "CNY"
    ):
        return np.nan
    if snapshot["NOTICE_DATE"][:10] != str(report.notice) or snapshot["REPORT_DATE"][
        :10
    ] != str(report.period):
        return np.nan
    bps = snapshot.get("BPS")
    return float(bps) if bps is not None else np.nan


def reprice(z: Any, y: Any, hist: Any) -> Any:
    """只替换期末市场倍数。保留期末无有效倍数、未成交或无行情的观察。"""
    cols = [
        *KEY,
        "industry",
        "year",
        "era",
        "period",
        "seen",
        "close",
        "p0",
        "c0",
        "d0",
        "parent0",
        "parent1",
        "parent2",
        "base_parent",
        "normal_parent",
        "high",
        "pe0",
        "pb0",
        "ref_pe0",
        "ref_pb0",
        "norm_pe",
        "peer_norm",
        "peer_same",
        "peer_changed",
        "alone",
        "same_pool",
        "still_low",
        "comparable",
        "book",
        "pe_room",
        "normal_drop",
        "relative_price",
        "book_price",
        "conflict",
        "conflict_cell",
        "spaced",
        "hits",
    ]
    t = z.loc[z.value, cols].join(
        y[
            [
                "fp2",
                "fp4",
                "trade2",
                "trade4",
                "end4",
                "filled",
                "held",
                "cost",
                "mult4",
                "win4",
                "loss4",
                "cagr4",
            ]
        ]
    )
    ok = t.trade4.eq("ok")
    t = t.join(holdings(t[ok]))
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest
        == hist.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, g in t.groupby("code"):
        venue = "sh" if code.startswith("6") else "sz"
        raw = json.loads(rel.read(f"daily/{venue}.{code}.json"))
        assert raw["fields"][7:9] == ["peTTM", "pbMRQ"]
        bars = {b[0]: b for b in raw["rows"]}
        reports = {r.period: r for r in hist.reports(code)}
        source = json.loads(rel.read(f"eastmoney-financial-snapshots/{code}.json"))
        snapshots = {v["REPORT_DATE"][:10]: v for v in source}
        assert len(snapshots) == len(source)
        for r in g.itertuples():
            bar = bars[r.day]
            assert np.isclose(float(bar[7]), r.pe0) and np.isclose(float(bar[8]), r.pb0)
            start = date.fromisoformat(r.period)
            bps = reported_bps(snapshots.get(r.period, {}), reports[start], r.day, code)
            row = {"row": r.Index, "bps": bps}
            if r.trade4 == "ok":
                terminal = bars[r.end4]
                future = offset(start, 16)
                units = r.terminal / float(terminal[4])
                assert np.isclose(
                    units * r.held, round(units * r.held), atol=1e-7, rtol=0
                )
                row.update(
                    end_close=float(terminal[4]),
                    end_pe=float(terminal[7] or np.nan),
                    end_pb=float(terminal[8] or np.nan),
                    units=units,
                    bps4=reported_bps(
                        snapshots.get(str(future), {}),
                        reports.get(future),
                        r.end4,
                        code,
                    ),
                )
            rows.append(row)
    t = t.join(pd.DataFrame(rows).set_index("row"))
    t["cost_unit"] = t.cost / t.held
    np.testing.assert_allclose(
        t.mult4[ok], ((t.terminal + t.paid) / t.cost_unit)[ok], rtol=1e-9
    )
    for key in ("pe", "pb"):
        # 期末非正倍数不能外推价格。情景是按行情比例换算的事后解释，不用于起点预测。
        end = t[f"end_{key}"]
        mult = (t.terminal * t[key + "0"] / end.where(end.gt(0)) + t.paid) / t.cost_unit
        t["fixed_" + key] = mult
        t[key + "_win"] = mult.ge(TARGET).where(mult.notna())
    # 每股净资产比较统一到初始持股。分币误差只作来源一致性复查，不把账面价值当清算所得。
    t["bps_match"] = t.bps.sub(t.book_price).abs().le(0.01) & t.bps4.sub(
        t.end_close / t.end_pb.where(t.end_pb.gt(0))
    ).abs().le(0.01)
    t["end_book"] = t.bps4 * t.units
    # 收盘时破净不等于成交仍有折价。只有实际成本低于起点账面值时，才检验折价是否消失。
    t["cushion"] = t.book & t.bps.gt(t.cost_unit)
    valid = t.cushion & t.end_book.notna()
    t["book_eroded"] = t.end_book.lt(t.cost_unit).where(valid)
    t["book_income_eroded"] = (t.end_book + t.paid).lt(t.cost_unit).where(valid)
    t["red"] = t.fp2.lt(0).where(t.fp2.notna())
    t["down"] = t.fp4.lt(t.p0).where(t.fp4.notna())
    t["loss"] = t.loss4.eq(100).where(ok)
    t["win"] = t.win4.eq(100).where(ok)
    return t


def summary(t: Any) -> Any:
    rows = []
    for label, g in [
        ("all", t),
        ("spaced", t[t.spaced]),
        ("clear", t[~t.conflict_cell]),
        ("single", t[t.hits.eq(1)]),
        *t.groupby("era"),
    ]:
        for group, part in [
            ("all", g),
            ("book", g[g.book]),
            ("book_checked", g[g.book & g.bps_match]),
            ("cushion", g[g.cushion & g.bps_match]),
            ("eroded", g[g.book_eroded.eq(True) & g.bps_match]),
            ("intact", g[g.book_eroded.eq(False) & g.bps_match]),
            ("other", g[~g.book]),
            ("still", g[g.still_low.eq(True)]),
            ("lost", g[g.still_low.eq(False)]),
            ("missing", g[~g.comparable]),
            ("peer_rescue", g[g.still_low.eq(True) & g.same_pool.eq(False)]),
        ]:
            ok = part[part.trade4.eq("ok")]
            row = {
                "scope": label,
                "group": group,
                "n": len(part),
                "firms": part.code.nunique(),
                "pending": part.trade4.isna().sum(),
                "unfilled": part.trade4.eq("首笔未成").sum(),
                "missing": part.trade4.eq("缺行情").sum(),
                "ok": len(ok),
                "traded_firms": ok.code.nunique(),
                "cagr": ok.cagr4.median() if len(ok) else np.nan,
            }
            for k in [
                "red",
                "down",
                "loss",
                "win",
                "book_eroded",
                "book_income_eroded",
                "pe_win",
                "pb_win",
            ]:
                row[k + "_n"] = part[k].count()
                row[k] = int(part[k].sum())
            for k in ["pe", "pb"]:
                fixed = ok[k + "_win"]
                row[k + "_actual"] = int(ok.win[fixed.notna()].sum())
                row[k + "_only_actual"] = (ok.win.eq(True) & fixed.eq(False)).sum()
                row[k + "_only_fixed"] = (ok.win.eq(False) & fixed.eq(True)).sum()
                row[k + "_excluded_loss"] = int(ok.loss[fixed.isna()].sum())
            rows.append(row)
    return pd.DataFrame(rows)


def paired(pairs: Any, t: Any) -> tuple[Any, Any]:
    """匹配在起点完成。对照当期及三年盈利率、杠杆和行情 PE，逐项要求两边有结果。"""
    for k in ("left", "right"):
        pairs = pairs.join(
            t.loc[pairs[k], ["red", "down", "win", "loss", "cagr4"]]
            .reset_index(drop=True)
            .add_prefix(k + "_")
        )
    rows = []
    for label, p in [
        ("all", pairs),
        ("spaced", pairs[pairs.spaced]),
        *pairs.groupby("era"),
    ]:
        for metric in ("red", "down", "win", "loss", "cagr4"):
            a, b = "left_" + metric, "right_" + metric
            s = p.dropna(subset=[a, b])
            rows.append(
                {
                    "scope": label,
                    "metric": metric,
                    "pairs": len(p),
                    "n": len(s),
                    "industries": s.industry.nunique(),
                    "still": s[a].mean(),
                    "lost": s[b].mean(),
                    "difference": s[a].mean() - s[b].mean(),
                }
            )
    return pairs, pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    z = normalize(x, hist)
    sample = matches(
        z, z.loc[z.value & z.comparable, "still_low"], "normal_low", price=True
    )
    t = reprice(z, attach(x), hist)
    assert len(t) == 1391 and t.trade4.eq("ok").sum() == 1074
    assert t.trade4.isna().equals(t.year.gt(2021))
    assert t.pe0.le(t.ref_pe0).all() and t.pb0.le(t.ref_pb0).all()
    assert not t.duplicated(KEY).any()
    pairs, comp = paired(sample, t)
    stats = summary(t)
    DEST.mkdir(exist_ok=True, parents=True)
    fields = [
        *KEY,
        "industry",
        "parent0",
        "parent1",
        "parent2",
        "pe0",
        "norm_pe",
        "peer_norm",
        "conflict",
    ]
    for name, df in [
        ("cases", t),
        ("peers", z[fields]),
        ("summary", stats),
        ("pairs", pairs),
        ("comparisons", comp),
    ]:
        df.to_csv(DEST / f"{name}.csv", index=False)
    print(
        stats.loc[
            stats.scope.eq("all"),
            ["group", "n", "ok", "red_n", "red", "win", "loss", "cagr"],
        ].to_string(index=False)
    )
    print(comp[comp.scope.eq("all")].to_string(index=False))


if __name__ == "__main__":
    main()
