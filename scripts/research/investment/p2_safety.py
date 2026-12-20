"""研究 P2-A。核对流动性、利润来源与现金回收，限冻结样本的描述性对照。"""

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release, offset
from effects import CELL, KEY, OUT, median_other
from p2 import attach, inputs, spaced

DEST = OUT / "p2_safety"
FIELDS = [
    "LD",
    "SD",
    "CASH_RATIO",
    "CL_TL",
    "CA_TA",
    "LIABILITY",
    "TOTAL_ASSETS_PK",
    "ZCFZL",
    "NETCASH_OPERATE_PK",
    "XJLLB",
    "CHZZTS",
    "YSZKZZTS",
    "INTEREST_DEBT_RATIO",
    "INTEREST_COVERAGE_RATIO",
    "INTSTCOVRATE",
]
METRICS = ["red", "cash_negative", "fall", "loss2", "loss4"]
CUTOFF = date(2025, 12, 31)


def rolling(reports: dict, anchor: Any, years: int, field: str, day: date) -> float:
    """同季滚动数从累计值重建。未来目标须为观察日之后披露，截止日可见。"""
    t = offset(anchor.period, 4 * years)
    end = offset(t, -(t.month // 3))
    values = []
    for q in (t, end, offset(t, -4)):
        r = reports.get(q)
        if (
            r is None
            or r.values[field] is None
            or r.notice is None
            or r.notice > (CUTOFF if years > 0 else day)
            or (years <= 0 and r.notice == day)
            or (r.issuer, r.industry_type, r.scope, r.currency)
            != (anchor.issuer, anchor.industry_type, anchor.scope, anchor.currency)
        ):
            return np.nan
        if years > 0 and q == t and r.notice <= day:
            return np.nan
        values.append(r.values[field])
    a, b, c = values
    return float(a + b - c)


def read_reports(x: Any) -> Any:
    """保留来源的原始比率及与财务库核对所需的键。未来值只作评价标签。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    history = FinancialHistory(ROOT / "accepted.sqlite")
    assert (
        rel.digest
        == history.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, g in x.groupby("code"):
        reports = {r.period: r for r in history.reports(code)}
        source = f"eastmoney-financial-snapshots/{code}.json"
        raw = json.loads(rel.read(source))
        indexed = {v["REPORT_DATE"][:10]: v for v in raw}
        assert len(indexed) == len(raw)
        for r in g.itertuples():
            day, t = date.fromisoformat(r.day), date.fromisoformat(r.period)
            anchor, prev = reports[t], reports[offset(t, -4)]
            current, prior = indexed[r.period], indexed[str(prev.period)]
            for v, ref in [(current, anchor), (prior, prev)]:
                assert v["SECURITY_CODE"] == code and v["ORG_CODE"] == anchor.issuer
                assert v["CURRENCY"] == "CNY" and ref.issuer == anchor.issuer
                assert v["NOTICE_DATE"][:10] == str(ref.notice) < r.day
            assert str(anchor.notice) == r.seen and t.month in (3, 6, 9)
            info = {k: current.get(k) for k in FIELDS}
            info.update(
                row=r.Index,
                prior_notice=str(prev.notice),
                updated=str(anchor.updated),
                source_sha=rel.inputs[source],
                inventory_prev=prior.get("CHZZTS"),
                receive_prev=prior.get("YSZKZZTS"),
                parent=rolling(reports, anchor, 0, "profit", day),
                future_cash=rolling(reports, anchor, 2, "cashflow", day),
                future_profit=rolling(reports, anchor, 2, "adjusted", day),
            )
            for j in range(3):
                amount = rolling(reports, anchor, -j, "cashflow", day)
                assert np.isclose(amount, getattr(r, f"c{j}"), rtol=1e-10, atol=0.01)
            rows.append(info)
    a = pd.DataFrame(rows).set_index("row").reindex(x.index)
    assert a.index.is_unique and len(a) == 6070
    # CL_TL 以百分数记录。XJLLB 的分子是年内累计经营现金流，不能直接跨季比较。
    a["cl"] = a.LIABILITY * a.CL_TL / 100
    a["ca"] = a.TOTAL_ASSETS_PK * a.CA_TA / 100
    for left, right in [
        (a.ca / a.cl, a.LD),
        (a.NETCASH_OPERATE_PK / a.cl, a.XJLLB),
        (100 * a.LIABILITY / a.TOTAL_ASSETS_PK, a.ZCFZL),
        (a.ZCFZL, x.d0),
    ]:
        assert np.allclose(left, right, rtol=1e-8, atol=1e-8)
    return a


def filings(z: Any) -> Any:
    """定向查账。人工录自合并报表，万科为元，美的为千元。短债按各自披露范围列示。"""
    cases = [
        # 万科半年报 PDF 页 19、43、48、49、55、56、96。管理层短期有息负债以亿元披露。
        {
            "code": "000002",
            "doc": "2021-08-30/1210900675",
            "scale": 1,
            "funds": 195216042918.38,
            "restricted": 8230264455.11,
            "equivalents": 186985778463.27,
            "short": 843.0e8,
            "interest_debt": 2687.1e8,
            "reported_cover": 6.18,
            "current": 1632249742415.54,
            "inventory": 1047878152587.47,
            "due": 1380851941342.12,
            "cash": 6781560273.77,
            "purchases": 2434880525.35,
        },
        # 美的财务报表 PDF 页 1、2、4、63、65、75。另含短融，保留一年内到期的租赁等。
        {
            "code": "000333",
            "doc": "2021-08-31/1210925582",
            "scale": 1000,
            "funds": 63426726,
            "restricted": 26949489,
            "equivalents": 36068617,
            "short": 11946120 + 1458314 + 3020791,
            "interest_debt": np.nan,
            "reported_cover": np.nan,
            "current": 259639879,
            "inventory": 34499525,
            "due": 196649863,
            "cash": 20176410,
            "purchases": 3447518,
        },
    ]
    data = (
        pd.DataFrame(cases)
        .merge(z[z.day.eq("2021-09-30")], on="code", validate="1:1")
        .copy()
    )
    assert len(data) == 2 and data.period.eq("2021-06-30").all()
    assert data.doc.str[:10].equals(data.seen)
    for col in [
        "funds",
        "restricted",
        "equivalents",
        "short",
        "interest_debt",
        "current",
        "inventory",
        "due",
        "cash",
        "purchases",
    ]:
        data[col] *= data.scale
    for left, right in [
        (data.current, data.ca),
        (data.due, data.cl),
        (data.cash, data.NETCASH_OPERATE_PK),
        ((data.current - data.inventory) / data.due, data.SD),
    ]:
        assert np.allclose(left, right, rtol=1e-9)
    data["after_restrictions"] = data.funds - data.restricted
    data["short_cover"] = data.equivalents / data.short
    data["after_purchases"] = data.cash - data.purchases
    data["debt_assets"] = data.interest_debt / data.TOTAL_ASSETS_PK * 100
    return data[
        [
            *KEY,
            "doc",
            "funds",
            "restricted",
            "after_restrictions",
            "equivalents",
            "short",
            "short_cover",
            "cash",
            "purchases",
            "after_purchases",
            "LD",
            "SD",
            "ZCFZL",
            "debt_assets",
            "INTEREST_DEBT_RATIO",
            "reported_cover",
            "INTEREST_COVERAGE_RATIO",
            "INTSTCOVRATE",
        ]
    ]


def flags(z: Any) -> Any:
    """只用起点字段。指标为真表示待检查的一侧，缺字段不分到任一侧。"""
    b: Any = pd.DataFrame(index=z.index)
    valid = z.CL_TL.between(0, 100) & z.cl.gt(0) & z.SD.between(0, z.LD)
    b["high_debt"] = z.d0.gt(z.groupby(CELL).d0.transform(median_other))
    b["current"] = z.LD.lt(1).where(valid)
    b["quick"] = z.SD.lt(1).where(valid)
    cover = (z.c0 / z.cl).where(valid)
    peer = cover.groupby([z.day, z.industry]).transform(median_other)
    b["cash_liability"] = cover.lt(peer).where(cover.notna() & peer.notna())
    b["outflow"] = z.c0.lt(0)
    b["cash_gap"] = (z.c0 + z.c1 + z.c2).lt(z.p0 + z.p1 + z.p2).where(z.stable)
    # 归母利润与扣非利润之差仅指非经常性净影响，不等同于造假。
    b["nonrecurring"] = z.parent.gt(z.p0).where(z.parent.notna())
    b["receivables"] = z.YSZKZZTS.gt(z.receive_prev).where(
        z.YSZKZZTS.ge(0) & z.receive_prev.ge(0)
    )
    b["inventory"] = z.CHZZTS.gt(z.inventory_prev).where(
        z.CHZZTS.ge(0) & z.inventory_prev.ge(0)
    )
    return b


def matches(z: Any, side: Any, feature: str, *, price: bool) -> Any:
    """同日同行贪心匹配。控制盈利率和杠杆，检验杠杆本身时仅控制盈利率。"""
    cols = ["r0", "quality"] if feature == "high_debt" else ["r0", "quality", "d0"]
    if price:
        # 行情普通 PE 不依赖本地冻结的 TOTAL_SHARE。无正倍数时不进入估值配对。
        cols.append("pe0")
    rank = z.groupby(CELL)[cols].rank(pct=True).to_numpy()
    pairs = []
    for idx in z.loc[side.index].groupby(CELL).groups.values():
        a = idx[side.loc[idx].to_numpy(dtype=bool)]
        b = idx[~side.loc[idx].to_numpy(dtype=bool)]
        gap = np.abs(rank[a, None] - rank[b])
        i, j = np.where(gap.max(axis=2) <= 0.25)
        used = set()
        for d, left, right in sorted(
            zip(gap.sum(axis=2)[i, j], a[i], b[j], strict=True)
        ):
            if left not in used and right not in used:
                used.update([left, right])
                pairs.append((left, right, d))
    p: Any = pd.DataFrame(pairs, columns=["left", "right", "distance"])
    left, right = (z.loc[p[k]].reset_index(drop=True) for k in ["left", "right"])
    assert left[CELL].equals(right[CELL])
    assert len(set(p.left) | set(p.right)) == 2 * len(p)
    p = p.join(left[[*KEY, "year", "industry", "era"]])
    p["other"] = right.code
    p["signal"] = feature
    p["price"] = price
    # 两侧共享占用表。未成交和后续标签缺失也占用四年，防止事后选择。
    busy = {}
    p["spaced"] = False
    for r in p.sort_values(["day", "distance", "code"]).itertuples():
        if all(busy.get(c, "") < r.day[:7] for c in (r.code, r.other)):
            p.at[r.Index, "spaced"] = True
            busy[r.code] = busy[r.other] = str(r.year + 4) + r.day[4:7]
    return p


def study(z: Any, b: Any) -> tuple[Any, Any, Any]:
    """同一指标的完整样本、分段和去重对照。配对时每项结果要求两侧都可用。"""
    pool = z.p0.gt(0) & z.alert.eq(0)
    assert pool.sum() == 4890 and z.index.equals(pd.RangeIndex(len(z)))
    pairs, rows, coverage = [], [], []
    for name in b:
        side = b.loc[pool, name].dropna().astype(bool)
        p = matches(z, side, name, price=False)
        priced = matches(z, side, name, price=True)
        pairs.extend([p, priced])
        coverage.append(
            {
                "signal": name,
                "pool": pool.sum(),
                "valid": len(side),
                "flagged": side.sum(),
                "excluded": pool.sum() - len(side),
                "pairs": len(p),
                "price_pairs": len(priced),
            }
        )
        s = z.loc[side.index]
        for label, t in [
            ("raw", s),
            ("raw_spaced", spaced(s, 4)),
            ("matched", p),
            ("spaced", p[p.spaced]),
            *p.groupby("era"),
            ("priced", priced),
            ("priced_spaced", priced[priced.spaced]),
            *((f"priced_{era}", group) for era, group in priced.groupby("era")),
        ]:
            if label.startswith("raw"):
                left, right = t[side.loc[t.index]], t[~side.loc[t.index]]
            else:
                left, right = z.loc[t.left], z.loc[t.right]
            for metric in METRICS:
                a, c = (q[metric].reset_index(drop=True) for q in (left, right))
                low = high = date_mean = np.nan
                if not label.startswith("raw"):
                    keep = a.notna() & c.notna()
                    a, c = a[keep], c[keep]
                    valid = t.reset_index(drop=True).loc[keep]
                    d = a - c
                    # 配对名单固定。逐行业剔除和日期等权分别检查行业集中与起点集中。
                    by = d.groupby(valid.industry).agg(["size", "sum"])
                    others = (d.sum() - by["sum"]) / (len(d) - by["size"]).replace(
                        0, np.nan
                    )
                    low, high = others.min(), others.max()
                    date_mean = d.groupby(valid.day).mean().mean()
                rows.append(
                    {
                        "signal": name,
                        "scope": label,
                        "metric": metric,
                        "n1": a.count(),
                        "n0": c.count(),
                        "rate1": a.mean(),
                        "rate0": c.mean(),
                        "diff": a.mean() - c.mean(),
                        "events1": a.sum() / 100,
                        "events0": c.sum() / 100,
                        "omit_min": low,
                        "omit_max": high,
                        "date_mean": date_mean,
                    }
                )
    return (
        pd.DataFrame(coverage),
        pd.concat(pairs, ignore_index=True),
        pd.DataFrame(rows),
    )


def main() -> None:
    x = inputs()
    a = read_reports(x)
    z = x.join(a)
    checks = filings(z)
    b = flags(z)
    y = attach(x)
    assert np.allclose(a.future_profit, y.fp2, rtol=1e-10, atol=0.01, equal_nan=True)
    z = z.join(y[["fp2", "loss2", "loss4", "trade2", "trade4"]]).copy()
    z["fall"] = (100 * z.fp2.lt(z.p0)).where(z.fp2.notna())
    for col, v in [("red", a.future_profit), ("cash_negative", a.future_cash)]:
        z[col] = (100 * v.lt(0)).where(v.notna())
    coverage, pairs, stats = study(z, b)
    keys = [
        *KEY,
        "industry",
        "year",
        "period",
        "seen",
        "r0",
        "quality",
        "d0",
        "pe0",
        "p0",
        "p1",
        "p2",
        "c0",
        "c1",
        "c2",
        "alert",
        "fp2",
        "trade2",
        "trade4",
        *METRICS,
    ]
    cases = pd.concat([z[keys], a, b.add_prefix("flag_")], axis=1)
    DEST.mkdir(exist_ok=True, parents=True)
    for name, table in [
        ("cases", cases),
        ("filings", checks),
        ("coverage", coverage),
        ("pairs", pairs),
        ("results", stats),
    ]:
        table.to_csv(DEST / f"{name}.csv", index=False)
        print(name, len(table))


if __name__ == "__main__":
    main()
