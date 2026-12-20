"""研究 P2-E。拆分一年内首次重估达标的原因，不成交、不回填后续经营信息。"""

import json
from datetime import date
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release
from effects import CELL, KEY, NAMES, OUT
from p2 import inputs, spaced
from p2_bridge import TARGET
from p2_income import events
from p2_safety import rolling

DEST = OUT / "p2_recheck"


def schedule(x: Any) -> tuple[Any, Any]:
    """只用同一证券的后续月末资料，12 个月按月份序号判定，包含次年同月。"""
    x = x.copy()
    x["month"] = x.year * 12 + x.day.str[5:7].astype(int)
    assert set(x.day.str[5:7]) == {"05", "09", "11"} and not x.duplicated(KEY).any()
    x["eligible"] = x.pe0.gt(0) & x.ref_pe0.gt(0)
    x["price"] = x.close * x.ref_pe0 / x.pe0 / TARGET
    x["passes"] = x.eligible & x.price.ge(x.close)
    x["trigger"] = x.passes & x.any_core
    source = x[x.any_core & x.eligible & x.year.le(2021)]
    starts = source[~source.passes]
    # 先隔开起点，后续缺记录或始终未达标也占用四年。
    spaced_all = spaced(source, 4).index
    spaced_wait = spaced(starts, 4).index
    calendar = x[["month", "day"]].drop_duplicates().sort_values("month")
    assert len(calendar) == 30
    groups = {k: g.sort_values("month") for k, g in x.groupby("code")}
    base, reviews = [], []
    for i, r in starts.iterrows():
        z = groups[r.code]
        future = z[z.month.between(r.month + 1, r.month + 12)]
        targets = calendar[calendar.month.between(r.month + 1, r.month + 12)]
        assert len(targets) == 3
        available = future[future.eligible]
        active = available[available.any_core]
        valid = active[active.passes]
        if len(valid):
            status = "首次达标"
        elif not len(future):
            status = "无后续观察"
        elif not len(available):
            status = "无可估观察"
        elif not len(active):
            status = "可估时逻辑均未成立"
        else:
            status = "逻辑成立但价格未达标"
        when = valid.day.iloc[0] if len(valid) else ""
        base.append(
            {
                "row": i,
                "when": when,
                "next_row": valid.index[0] if len(valid) else None,
                "status": status,
                "spaced": i in spaced_wait,
                "spaced_all": i in spaced_all,
                "observed": len(future),
                "priced": len(available),
                "active": len(active),
                "any_price": future.passes.any(),
                "any_logic": future.any_core.any(),
                "price_without_logic": (future.passes & ~future.any_core).any(),
                "earlier_gap": (
                    (targets.day < when) & ~targets.day.isin(future.day)
                ).any()
                if when
                else None,
            }
        )
        for d in targets.day:
            item = future[future.day.eq(d)]
            observation = {
                "code": r.code,
                "day": r.day,
                "review": d,
                "present": not item.empty,
                "first": d == when,
            }
            if not item.empty:
                observation.update(
                    item.iloc[0][
                        [
                            "industry",
                            "close",
                            "pe0",
                            "ref_pe0",
                            "price",
                            "any_core",
                            "passes",
                            "trigger",
                            *NAMES,
                        ]
                    ].to_dict()
                )
            reviews.append(observation)
    cols = [
        *KEY,
        "industry",
        "era",
        "period",
        "close",
        "pe0",
        "ref_pe0",
        "price",
        *NAMES,
    ]
    return starts[cols].join(pd.DataFrame(base).set_index("row")), pd.DataFrame(reviews)


def bridge(old: Any, new: Any, units: float, cash: float) -> dict:
    """用起点每股为单位。将同一价格差额按现金、含息价格、隐含盈利与同行倍数加总。"""
    start = old.close / old.pe0
    end = new.close / new.pe0 * units
    first = start * old.ref_pe0 / TARGET - old.close
    last = end * new.ref_pe0 / TARGET - new.close * units
    # 两种替换顺序取均值，乘积交叉项对半分，避免次序决定归因。除息现金只用于解释股价。
    values = {
        "price_effect": old.close - (new.close * units + cash),
        "cash_effect": cash,
        "implied_effect": (end - start) * (old.ref_pe0 + new.ref_pe0) / (2 * TARGET),
        "peer_effect": (new.ref_pe0 - old.ref_pe0) * (start + end) / (2 * TARGET),
    }
    assert first < 0 <= last and np.isclose(
        sum(values.values()), last - first, rtol=1e-10, atol=1e-9
    )
    return {
        **values,
        "initial_gap": first,
        "final_gap": last,
        "units": units,
        "later_equivalent": new.close * units,
        "implied0": start,
        "implied1": end,
        "leader": max(values, key=lambda k: values[k]),
        "price_down": old.close > new.close * units + cash,
        "price_alone": first + values["price_effect"] >= 0,
        "raw_price_alone": first + values["price_effect"] + cash >= 0,
        "earnings_alone": end * old.ref_pe0 / TARGET >= old.close,
        "peer_alone": start * new.ref_pe0 / TARGET >= old.close,
        "without_price": last - values["price_effect"] >= 0,
        "without_cash": last - cash >= 0,
        "without_implied": start * new.ref_pe0 / TARGET >= new.close * units,
        "without_peer": end * old.ref_pe0 / TARGET >= new.close * units,
    }


def peers(old: Any, new: Any, lookup: dict) -> dict:
    """只在行业未变、两次都有正 PE 的共同同行至少五家时，复算两端的判断。"""
    groups = []
    for r in (old, new):
        group = {k: v for k, v in lookup[(r.day, r.industry)].items() if k != r.code}
        assert len(group) >= 5 and np.isclose(median(group.values()), r.ref_pe0)
        groups.append(group)
    a, b = groups
    common = a.keys() & b.keys()
    result = {
        "peers0": len(a),
        "peers1": len(b),
        "common": len(common),
        "new_peers": ",".join(sorted(b.keys() - a.keys())),
        "lost_peers": ",".join(sorted(a.keys() - b.keys())),
        "changed": a.keys() != b.keys(),
        "industry_changed": old.industry != new.industry,
    }
    if old.industry == new.industry and len(common) >= 5:
        left = median([a[k] for k in common])
        right = median([b[k] for k in common])
        result.update(
            same_ref0=left,
            same_ref1=right,
            same_pass0=left >= old.pe0 * TARGET,
            same_pass1=right >= new.pe0 * TARGET,
            same_cross=left < old.pe0 * TARGET and right >= new.pe0 * TARGET,
        )
    return result


def explain(x: Any, starts: Any) -> Any:
    """先识别原信号，再取首次达标时已可见的公司与同行资料。"""
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest
        == hist.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    lookup = {
        k: dict(zip(v.code, v.pe0, strict=True))
        for k, v in x[x.pe0.gt(0)].groupby(CELL)
    }
    rows = []
    for code, g in starts[starts.when.ne("")].groupby("code"):
        actions = events(rel, code, False)
        reports = {r.period: r for r in hist.reports(code)}
        for i, r in g.iterrows():
            old, new = x.loc[i], x.loc[int(r.next_row)]
            assert old.day < new.day == r.when and old.code == new.code == code
            units, cash = 1.0, 0.0
            for day, payment, bonus in actions:
                if r.day < day <= new.day:
                    cash += units * payment
                    units *= 1 + bonus
            a = {k for k in NAMES if old[k]}
            b = {k for k in NAMES if new[k]}
            row = {
                "row": i,
                "later_pe": new.pe0,
                "later_ref": new.ref_pe0,
                "later_close": new.close,
                "later_industry": new.industry,
                "later_period": new.period,
                "initial_logic": ",".join(sorted(a)),
                "later_logic": ",".join(sorted(b)),
                "overlap": bool(a & b),
                "same_set": a == b,
                "retained": a <= b,
                **bridge(old, new, units, cash),
                **peers(old, new, lookup),
            }
            for j, s in enumerate((old, new)):
                anchor = reports[date.fromisoformat(s.period)]
                row[f"parent{j}"] = rolling(
                    reports, anchor, 0, "profit", date.fromisoformat(s.day)
                )
            rows.append(row)
    return starts.join(pd.DataFrame(rows).set_index("row"))


def summarize(t: Any) -> Any:
    rows = []
    for name, z in [
        ("all", t),
        ("spaced", t[t.spaced]),
        ("spaced_all", t[t.spaced_all]),
        *t.groupby("era"),
    ]:
        g = z[z.when.ne("")]
        common = g[g.same_cross.notna()]
        f = g[g.implied1.gt(g.implied0)]
        row = {
            "scope": name,
            "starts": len(z),
            "triggered": len(g),
            "firms": g.code.nunique(),
            "no_observation": z.observed.eq(0).sum(),
            "complete": z.observed.eq(3).sum(),
            "missing_price": z.status.eq("无可估观察").sum(),
            "no_logic": z.status.eq("可估时逻辑均未成立").sum(),
            "miss_price": z.status.eq("逻辑成立但价格未达标").sum(),
            "common_n": len(common),
            "old_pass": int(common.same_pass0.eq(True).sum()),
            "later_failed": common.same_pass1.eq(False).sum(),
            "cash": g.cash_effect.gt(0).sum(),
            "bonus": g.units.gt(1).sum(),
            "implied_up": len(f),
            "total_also_up": f.parent1.gt(f.parent0).sum(),
            "peer_up": g.later_ref.gt(g.ref_pe0).sum(),
        }
        for k in (
            "overlap",
            "retained",
            "same_set",
            "industry_changed",
            "changed",
            "same_cross",
            "price_down",
            "earlier_gap",
            "price_alone",
            "raw_price_alone",
            "earnings_alone",
            "peer_alone",
            "without_price",
            "without_cash",
            "without_implied",
            "without_peer",
        ):
            # 缺失值和不同布尔类型混存时，先转成逐项判断再计数。
            row[k] = int(g[k].eq(True).sum())
        assert (
            row["same_cross"]
            == (common.same_pass0.eq(False) & common.same_pass1.eq(True)).sum()
        )
        for k in ("price", "cash", "implied", "peer"):
            row["leader_" + k] = g.leader.eq(k + "_effect").sum()
        rows.append(row)
    return pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    starts, reviews = schedule(x)
    cases = explain(x, starts)
    assert len(cases) == 1040 and not cases.duplicated(KEY).any()
    assert (
        len(reviews) == 3 * len(cases)
        and reviews["first"].sum() == cases.when.ne("").sum() == 244
    )
    summary = summarize(cases)
    DEST.mkdir(exist_ok=True, parents=True)
    for name, df in [("cases", cases), ("reviews", reviews), ("summary", summary)]:
        df.to_csv(DEST / f"{name}.csv", index=False)
    print(summary.set_index("scope").T.to_string())


if __name__ == "__main__":
    main()
