"""研究 P2。按冻结的食品饮料名单恢复可见股数，离线复核两个行业的原参考价。"""

import json
from datetime import date
from hashlib import sha256
from math import isclose
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd
from audit import ROOT, FinancialHistory
from effects import CELL, KEY, NAMES, OUT, read
from p2 import attach, inputs
from p2_capital import (
    END,
    RAW,
    START,
    capital,
    load_events,
    replay,
    select,
    summarize,
    units,
)
from p2_safety import rolling

from stock_robot.domains.stock.financial.capital_history import (
    VERSION,
    capital_url,
    parse_capital_history,
)

DEST = OUT / "p2_share_basis"
PINS = Path(__file__).with_name("p2_share_basis_inputs.json")
OLD = Path(__file__).with_name("p2_reinvestment_inputs.json")


def food_events(codes: set[str]) -> Any:
    """复用原两份锁定原文，新增批次来自同一巨潮采集器。失败件也锁定，不自动重试。"""
    old = json.loads(OLD.read_bytes())
    pins = json.loads(PINS.read_bytes())
    receipt = json.loads((DEST / "acquisition.json").read_bytes())
    assert (receipt["version"], receipt["start_date"], receipt["as_of"]) == (
        VERSION,
        str(START),
        str(END),
    )
    assert old.keys().isdisjoint(pins) and (old | pins).keys() == codes
    assert {s: v["content_sha256"] for s, v in receipt["items"].items()} == pins
    assert not pins["603517"] and "403" in receipt["items"]["603517"]["error"]
    rows = []
    for code, digest in (old | pins).items():
        if digest is None:
            continue
        root = RAW if code in old else DEST / "raw"
        raw = (root / f"{digest}.jsonbody").read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError(f"{code} 股本原文摘要不符")
        if code in pins:
            assert receipt["items"][code]["complete"] and receipt["url"] == capital_url(
                code
            )
        parsed = parse_capital_history(raw, code, start_date=START, as_of=END)
        if not parsed["complete"]:
            raise ValueError(f"{code} 原件未能完整解析")
        for r in parsed["rows"] + parsed["excluded_rows"]:
            tok = r["source_numeric_tokens"]
            rows.append(
                {
                    "code": code,
                    "effective": r["effective_on"],
                    "notice": r["announced_on"],
                    "reason": r["source_fields"]["F002V"],
                    "count": units(tok["F003N"]),
                    "listed": units(tok["F021N"]),
                    "float_a": units(tok["F022N"]) if "F022N" in tok else None,
                    "locked": units(tok["F028N"]) if "F028N" in tok else None,
                    "sha256": digest,
                }
            )
    events = pd.DataFrame(rows).sort_values(["code", "effective", "notice"])
    assert len(events) == 1212 and events.code.nunique() == 22
    assert not events.duplicated(["code", "effective"]).any()
    return events


def observed(x: Any, events: Any) -> Any:
    """用观察日实际可见的最后变动。披露滞后只作事后标记，不替换股数。"""
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    rows = []
    for code, g in x.groupby("code"):
        ev = events[events.code.eq(code)]
        if ev.empty:
            continue
        reports = {r.period: r for r in hist.reports(code)}
        for r in g.itertuples():
            item, late = select(ev, r.day)
            total = item["count"]
            # 没有单列限售时，仅接受流通股本本身等于总数，保留限售字段为空。
            assert total > 0 and pd.notna(item.float_a) and item.float_a <= item.listed
            if pd.isna(item.locked):
                assert total == item.listed
            else:
                assert total == item.listed + item.locked
            parent = rolling(
                reports,
                reports[date.fromisoformat(r.period)],
                0,
                "profit",
                date.fromisoformat(r.day),
            )
            mixed = item.float_a != item.listed
            rows.append(
                {
                    "row": r.Index,
                    "effective": item.effective,
                    "notice": item.notice,
                    "reason": item.reason,
                    "known": total,
                    "other_class": mixed,
                    "late": late,
                    "parent": parent,
                    "pe_check": r.close * total / parent
                    if not mixed and parent > 0
                    else np.nan,
                }
            )
    a = pd.DataFrame(rows).set_index("row").reindex(x.index)
    known = a.known.notna()
    assert (
        a.notice[known].lt(x.day[known]).all()
        and a.effective[known].le(x.day[known]).all()
    )
    assert x.loc[~known, "code"].tolist() == ["603517"] * 3
    a["pe_gap"] = a.pe_check - x.pe0
    check = a.pe_gap.notna()
    a["pe_ok"] = a.pe_gap.abs().le(1e-6)
    a["old_pe_ok"] = (
        (x.close[check] * x.shares[check] / a.parent[check] - x.pe0[check])
        .abs()
        .le(1e-6)
    )
    # 标记可重叠。不能先去掉缺件的公司，再用缩小的同行组重新计算中位数。
    keys = [x.day, x.industry]
    a["missing_group"] = (~known).groupby(keys).transform("any")
    a["mixed_group"] = a.other_class.eq(True).groupby(keys).transform("any")
    a["late_group"] = a.late.eq(True).groupby(keys).transform("any")
    a["usable"] = ~(a.missing_group | a.mixed_group | a.late_group)
    return a


def verify_price(x: Any, cases: Any, events: Any) -> None:
    """不用向量化分类函数。逐家复选生效股数，再独立算股息上限和其他同行中位数。"""
    for _, group in cases[cases.usable].groupby(CELL):
        assert len(group) == x.day.eq(group.day.iloc[0]).sum()
        for row in group.itertuples():
            origin = x.loc[row.Index]
            prior = events[
                events.code.eq(row.code)
                & events.notice.lt(row.day)
                & events.effective.le(row.day)
            ]
            assert prior.loc[prior.effective.idxmax(), "count"] == row.known
            others = group[group.code.ne(row.code) & group.p0.gt(0)]
            for shares, col, price, passed in [
                (row.shares, "shares", row.ref4_8, row.test4),
                (row.known, "known", row.new_ref4_8, row.new_test4),
            ]:
                base = min(row.p0, median([row.p0, origin.p1, origin.p2]))
                if base <= 0 or len(others) < 5:
                    assert pd.isna(price) and not passed
                    continue
                multiple = median(others.close * others[col] / others.p0)
                paid = [origin.div1, origin.div2, origin.div3]
                dividend = 0
                if min(paid) > 0:
                    dividend = min(
                        sum(paid) / 3 * row.p0 / max(row.p0, origin.p1), row.p0 / shares
                    )
                rate = (base * multiple / shares + 4 * dividend) / 1.08**4
                assert isclose(rate, price, rel_tol=1e-10)
                assert passed == (row.any_core and row.close <= rate)


def coverage(cases: Any) -> Any:
    """各排除原因会重叠，保留同日原始分母和受影响的公司名单。"""
    rows = []
    for day, g in cases.groupby("day"):
        missing = g.known.isna()
        mixed = g.other_class.eq(True)
        late = g.late.eq(True)
        assert g.usable.eq(not (missing | mixed | late).any()).all()
        rows.append(
            {
                "day": day,
                "members": len(g),
                "missing": " ".join(g.code[missing]),
                "mixed": " ".join(g.code[mixed]),
                "late": " ".join(g.code[late]),
                "usable": g.usable.all(),
                "original_hits": g.any_core.sum(),
                "pe_compared": g.pe_gap.count(),
                "pe_matched": g.pe_ok.sum(),
                "old_pe_matched": g.old_pe_ok.sum(),
                "recalculated": g.new_ref4_8.count(),
            }
        )
    return pd.DataFrame(rows)


def main() -> None:
    x = inputs()
    food = x[x.industry.eq("食品饮料")]
    tech = x[x.industry.eq("计算机")]
    assert (len(food), food.code.nunique(), food.day.nunique()) == (335, 23, 30)
    events = food_events(set(food.code))
    a = observed(food, events)
    usable = a.usable
    revised = replay(food[usable], a[usable])
    cases = food[
        [
            *KEY,
            "year",
            "industry",
            "period",
            "close",
            "shares",
            "pe0",
            "p0",
            "base",
            "dps",
            "ape",
            "ref_ape",
            "any_core",
            *NAMES,
            "test4",
            "decision4",
            "ref4_8",
        ]
    ].join(a)
    cases = cases.join(revised[revised.columns.difference(cases.columns)])
    # 旧算法把无法核行情的同行纳入不确定性边界；逐笔证据中与明确不符区分。
    cases["pe_ok"] = cases.pe_ok.where(cases.pe_gap.notna())
    assert cases.loc[~usable, "new_test4"].isna().all()
    verify_price(food, cases, events)

    # 原行业同一算法重算，逐项比对旧输出。两行业均先冻结起点才接入交易结果。
    old_events = load_events(False)
    control = replay(tech, capital(tech, old_events))
    verify_price(tech, control, old_events)
    saved = read(OUT / "p2_capital/cases.csv")
    pd.testing.assert_frame_equal(
        control.reset_index(drop=True), saved[control.columns], check_dtype=False
    )
    outcomes = attach(x)[["trade4", "cagr4", "loss4", "win4"]]
    cases = cases.join(outcomes)
    control = control.join(outcomes)
    comparison = []
    for cohort in (cases, control):
        part = cohort[cohort.usable].copy()
        part["comparable"] = part.comparable.eq(True)
        part["spaced"] = part.spaced.eq(True)
        part["robust"] = part.robust.eq(True)
        stats = summarize(part)
        comparison.append(
            stats[stats.scope.ne("single")].assign(industry=part.industry.iloc[0])
        )
    result = pd.concat(comparison, ignore_index=True)
    groups = coverage(cases)
    events.to_csv(DEST / "events.csv", index=False)
    groups.to_csv(DEST / "groups.csv", index=False)
    cases.to_csv(DEST / "cases.csv", index=False)
    result.to_csv(DEST / "summary.csv", index=False)
    print(result[result.group.eq("all")].to_string(index=False))


if __name__ == "__main__":
    main()
