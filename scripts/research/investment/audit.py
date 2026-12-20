"""在仓库根目录用项目 Python 运行。只读冻结批次，结果单独写入 tmp/research/investment。"""

import itertools
import json
from collections import defaultdict
from datetime import date
from hashlib import sha256
from pathlib import Path

import numpy as np
import pandas as pd
from effects import BASE, OUT, read

from stock_robot.backtest.holding_inputs import calendar
from stock_robot.data.processing.financial_snapshot import offset, snapshot_from_reports
from stock_robot.data.storage.financial_history import FinancialHistory, Release

ROOT = Path("tmp/historical-financial-research")
FULL = ROOT / "accepted-full"
KEY = ["code", "day"]
GROUP = ["day", "industry"]


def cohort(x, meta):
    for fn in ("signals.csv", "orders.csv"):
        assert (
            sha256((FULL / fn).read_bytes()).hexdigest() == meta["results"][fn].lower()
        )
    s = read(FULL / "signals.csv")
    s = s[
        s.member
        & s.day.str.slice(5, 7).isin(["05", "09", "11"])
        & s.day.str[:4].between("2014", "2023")
    ].copy()
    assert len(s) == 9000 and s.groupby("day").size().eq(300).all()
    raw = read(BASE.parent / "industry/source.csv")
    s = s.merge(
        raw[KEY + ["industry", "status"]],
        on=KEY + ["industry"],
        how="left",
        validate="1:1",
    )
    assert s.status.isna().eq(s.industry.isin(["未分类", "银行", "非银金融"])).all()
    s["all_n"] = s.groupby(GROUP).code.transform("size")
    s["n"] = s.status.eq("ok").groupby([s.day, s.industry]).transform("sum")
    keep = s.status.eq("ok") & s.n.ge(6) & (2 * s.n >= s.all_n)
    s["reason"] = np.select(
        [s.status.isna(), ~s.status.eq("ok"), s.n.lt(6), 2 * s.n < s.all_n],
        ["行业范围", s.status.fillna(""), "同业不足六家", "覆盖不足一半"],
        default="纳入",
    )
    replay = read(BASE.parent / "advantage/replay.csv")
    assert len(replay) == keep.sum() == 6327
    s = s.merge(replay[KEY + ["r0", "r1", "r2"]], on=KEY, how="left", validate="1:1")
    assert s.r0.notna().equals(keep)
    complete = keep & s[["r0", "r1", "r2"]].notna().all(axis=1)
    s.loc[keep & ~complete, "reason"] = "缺三年收益率"
    keep = complete & complete.groupby([s.day, s.industry]).transform("sum").ge(6)
    s.loc[complete & ~keep, "reason"] = "三年可比不足六家"
    assert keep.sum() == len(x)
    s[KEY + ["industry", "reason", "all_n", "n"]].to_csv(
        OUT / "cohort.csv", index=False
    )
    print(s.reason.value_counts())
    z = x.merge(
        s[keep][KEY + ["industry", "period", "notice", "evidence", "all_n"]],
        on=KEY + ["industry", "period"],
        validate="1:1",
    )
    orders = read(FULL / "orders.csv")
    o = orders[orders.rule.eq("hold30")].rename(
        columns={"day": "filled", "start": "day"}
    )
    fields = ["filled", "price", "fees", "held", "cash"]
    match = z[KEY].merge(o[KEY + fields], on=KEY, how="left", validate="1:1")
    pd.testing.assert_frame_equal(z[fields], match[fields])
    assert len(z) == 6070 and z.groupby(GROUP).ngroups == 509
    return z


def values(r, qs):
    # 复核三组滚动扣非利润、平均资产收益率和预警所用单季同比。
    expected = {}
    for j in range(3):
        q = qs[4 * j]
        assets = q.report.values["assets"] + qs[4 * j + 4].report.values["assets"]
        p = q.metrics["adjusted"].ttm
        expected["p" + str(j)] = p
        expected["r" + str(j)] = p * 200 / assets
        if j < 2:
            expected["s" + str(j)] = q.metrics["revenue"].ttm
    a, b = [q.metrics["adjusted"] for q in qs[:2]]
    sales = qs[0].metrics["revenue"]
    expected.update(
        qa=a.quarter,
        qb=b.quarter,
        ya=a.yoy.base,
        yb=b.yoy.base,
        shares=qs[0].report.values["shares"],
        c0=qs[0].metrics["cashflow"].ttm,
    )
    alert = (
        all((v.yoy.ratio or 0) < 0 for v in (a, b)) and sales.quarter < sales.yoy.base
    )
    assert int(alert) == r.alert
    for k, v in expected.items():
        assert np.isclose(float(v), getattr(r, k), rtol=1e-11, atol=1e-7), (
            r.code,
            r.day,
            k,
        )


def versions(r, series, dataset):
    day = date.fromisoformat(r.day)
    snap = snapshot_from_reports(series, r.code, day, dataset=dataset, periods=13)
    qs = snap.quarters
    q = qs[0].report
    assert q is not None
    assert (
        str(q.period) == r.period
        and q.digest == r.evidence
        and str(q.notice) == r.notice
    )
    assert max(str(t.notice) for t in snap.inputs) == r.seen < r.day
    values(r, qs)
    # 三个滚动年度需连续十二季，最早期初资产另取一季。再往前的快照缓存不参与判断。
    used = [v.report for v in qs if v.report is not None]
    assert len(used) == 13 and all(v.notice < day for v in used)
    unknown = [j for j, v in enumerate(used) if v.updated is None]
    late = [j for j, v in enumerate(used) if v.updated and v.updated >= day]
    # 独立检查代数化简后仍有影响的期间，排除单季差分中间项相互抵消的影响。
    essential = {0, 4, 8, 12}
    for i in [0, 4, 8]:
        essential.add(i + q.period.month // 3)
    for i in [0, 1, 4, 5]:
        essential.add(i)
        if used[i].period.month != 3:
            essential.add(i + 1)
    next_year = {v.period: v.notice for v in series}
    return {
        "code": r.code,
        "day": r.day,
        "period": r.period,
        "notice": q.notice,
        "updated": q.updated,
        "next_notice": next_year.get(offset(q.period, 4)),
        "digest": q.digest,
        "notice_gap": (day - max(v.notice for v in used)).days,
        "late": len(late),
        "unknown": len(unknown),
        "latest_ok": 0 not in late + unknown,
        "old_ok": all(j < 4 for j in late + unknown),
        "strict": not (late or unknown),
        "reduced_ok": essential.isdisjoint(late + unknown),
        "late_offsets": "|".join(map(str, late)),
        "updates": "|".join(str(v.updated) for v in used),
        "notices": "|".join(str(v.notice) for v in used),
        "digests": "|".join(v.digest for v in used),
        "all_n": r.all_n,
    }


def prices(r, bars, actions, next_day, ends):
    bar = bars[r.day]
    assert float(bar[4]) == r.close and r.close > 0
    trade = bar[6] == "1" and all(float(bar[j] or 0) > 0 for j in [1, 4, 5])
    for k, i in [("pe0", 7), ("pb0", 8)]:
        val = float(bar[i] or 0)
        assert np.isclose(
            getattr(r, k), val if trade and val > 0 else np.nan, equal_nan=True
        )
    units = 1
    past = defaultdict(float)
    for d in sorted(actions, reverse=True):
        if d <= r.day:
            cash, bonus = actions[d]
            units *= 1 + bonus
            past[int(d[:4])] += cash / units
    for j in [1, 2, 3]:
        assert np.isclose(past[r.year - j], getattr(r, "div" + str(j)))
    if pd.notna(r.filled):
        assert r.filled == next_day[r.day] and r.filled > r.day
        assert np.isclose(r.cost, r.held * r.price + r.fees)
    for h in [2, 4]:
        end = getattr(r, "end" + str(h))
        if r.year + h > 2025:
            assert pd.isna(end) and pd.isna(getattr(r, "trade" + str(h)))
            continue
        assert end == ends[str(r.year + h) + r.day[4:7]]
        cagr = getattr(r, "cagr" + str(h))
        if getattr(r, "trade" + str(h)) != "ok":
            assert pd.isna(cagr)
            continue
        assert r.day < r.filled < end
        count = r.held
        gross = 0
        for d in sorted(actions):
            if r.filled < d <= end:
                cash, bonus = actions[d]
                gross += count * cash
                count += int(count * bonus + 0.5)
        # 按原实验期末收盘估值，闲置现金不计入股票年化。
        delta = gross + count * float(bars[end][4]) - r.cost
        assert abs(delta / 1000 - getattr(r, "net" + str(h))) < 1e-7
        assert abs(100 * ((1 + delta / r.cost) ** (1 / h) - 1) - cagr) < 1e-7
    return trade


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    meta = json.loads((FULL / "manifest.json").read_bytes())
    h = FinancialHistory(ROOT / "accepted.sqlite")
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert meta["source_sha256"] == h.batch["source_sha256"] == rel.digest
    assert meta["dataset_id"] == h.batch["dataset_id"]
    days = calendar(rel, "2025-12-31")
    next_day = dict(itertools.pairwise(days))
    ends = {d[:7]: d for d in days}
    x = read(BASE / "outcomes.csv")
    s = read(BASE / "signals.csv")
    pd.testing.assert_frame_equal(s, x[s.columns])
    z = cohort(x, meta)
    rows = []
    for code, g in z.groupby("code"):
        rr = h.reports(code)
        assert len(rr) == len({v.period for v in rr})
        exchange = "sh" if code.startswith("6") else "sz"
        bars = {
            v[0]: v
            for v in json.loads(rel.read(f"daily/{exchange}.{code}.json"))["rows"]
        }
        actions = defaultdict(lambda: [0.0, 0.0])
        for ev in json.loads(rel.read(f"dividends-by-issuer/{code}.json")):
            d = (ev["除权除息日"] or "")[:10]
            if d and ev["方案进度"] == "实施分配":
                actions[d][0] += (ev["现金分红-现金分红比例"] or 0) / 10
                actions[d][1] += (ev["送转股份-送转总比例"] or 0) / 10
        for r in g.itertuples():
            assert r.day == ends[r.day[:7]]
            data = versions(r, rr, meta["dataset_id"])
            data["trading"] = prices(r, bars, actions, next_day, ends)
            rows.append(data)
    a = pd.DataFrame(rows)
    print(
        a[["latest_ok", "old_ok", "strict", "reduced_ok", "unknown", "trading"]].sum()
    )
    a.to_csv(OUT / "versions.csv", index=False)
    print("通过", len(a), rel.digest)
