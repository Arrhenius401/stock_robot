"""研究 P2 股本专项。冻结计算机行业巨潮原文，仅离线检验历史价格条件。"""

import argparse
import json
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release, offset
from effects import CELL, KEY, NAMES, OUT, classify
from p2 import attach, inputs, spaced
from p2_bridge import holdings
from p2_safety import rolling

from stock_robot.domains.stock.financial.capital_history import (
    collect_capital_history,
    parse_capital_history,
)

DEST = OUT / "p2_capital"
RAW = DEST / "raw"
PINS = Path(__file__).with_name("p2_capital_inputs.json")
START = date(2005, 1, 1)
END = date(2025, 12, 31)
# 定向原报只用于核对单位和事件，不把后来披露的信息送入当时的估值。
CHECKS = [
    ("002236", "2015-10-26", 1160337257, "2015-10-26/1201717236"),
    ("300002", "2016-06-30", 1961091984, "2019-04-26/1206104796"),
    ("002065", "2017-06-30", 1569893780, "2017-08-30/1203895769"),
    ("002065", "2017-07-18", 3139787560, "2017-10-27/1204077536"),
    ("002065", "2018-08-28", 3115482375, "2022-04-29/1213213836"),
    ("002065", "2021-06-30", 3115482375, "2021-08-27/1210875337"),
    ("002065", "2021-10-26", 3205482375, "2021-10-23/1211362522"),
    ("300033", "2017-09-30", 537600000, "2017-10-30/1204086972"),
    ("300033", "2021-12-31", 537600000, "2022-03-01/1212471450"),
    ("000977", "2017-08-03", 1289252171, "2017-08-23/1203847395"),
    ("002152", "2017-06-30", 2428885725, "2017-08-26/1203870485"),
    ("002195", "2017-09-28", 3285446248, "2017-09-28/1204007427"),
    ("300168", "2017-09-30", 1031082642, "2018-01-26/1204369147"),
    ("600588", "2017-09-30", 1464217811, "2017-10-28/1204085857"),
]


def units(token: str) -> int:
    """用原始数字串换算万股，不把浮点舍入或半股当成真实股份。"""
    n = Decimal(token) * 10000
    if n < 0 or n != n.to_integral_value():
        raise ValueError("股本换算未得到非负整数")
    return int(n)


def load_events(
    fetch: bool, *, pins_file: Path = PINS, expected: tuple[int, int] = (2045, 31)
) -> Any:
    """默认只读锁定原文。显式补取缺件仍须通过原批次摘要，不以新版本覆盖旧研究。"""
    pins = json.loads(pins_file.read_bytes())
    missing = [
        {"symbol": k} for k, v in pins.items() if not (RAW / f"{v}.jsonbody").exists()
    ]
    if missing and fetch:
        collect_capital_history(missing, RAW, start_date=START, as_of=END)
    rows = []
    for symbol, digest in pins.items():
        path = RAW / f"{digest}.jsonbody"
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError(f"{symbol} 巨潮股本原文不符")
        result = parse_capital_history(raw, symbol, start_date=START, as_of=END)
        if not result["complete"]:
            raise ValueError(f"{symbol} 巨潮股本记录不完整")
        # 取回范围由变动日期确定。2026 年才公告的记录只留作事后诊断。
        for r in result["rows"] + result["excluded_rows"]:
            tok = r["source_numeric_tokens"]
            rows.append(
                {
                    "code": symbol,
                    "effective": r["effective_on"],
                    "notice": r["announced_on"],
                    "reason": r["source_fields"]["F002V"],
                    "count": units(tok["F003N"]),
                    "float_a": units(tok.get("F022N", "0")),
                    "listed": units(tok.get("F021N", "0")),
                    "locked": units(tok.get("F028N", "0")),
                    "sha256": digest,
                }
            )
    events = pd.DataFrame(rows).sort_values(["code", "effective", "notice"])
    if events.duplicated(["code", "effective"]).any():
        raise ValueError("一个变动日存在多版，先核实原报")
    assert (len(events), events.code.nunique()) == expected
    return events


def check_filings(events: Any) -> Any:
    records = []
    for code, day, expected, doc in CHECKS:
        item = events[(events.code == code) & (events.effective <= day)].iloc[-1]
        assert item["count"] == expected, (code, day)
        records.append(
            (code, day, expected, item.effective, item.notice, item.reason, doc)
        )
    return pd.DataFrame(
        records,
        columns=[
            "code",
            "as_of",
            "shares",
            "effective",
            "notice",
            "reason",
            "document",
        ],
    )


def select(events: Any, day: str) -> tuple[Any, bool]:
    """先按生效日排序，排除同日及未来公告。晚披露的变动只标记风险，不倒填股数。"""
    effective = events[events.effective <= day]
    known = effective[effective.notice < day]
    if known.empty:
        raise ValueError(f"{day} 缺可见股本")
    last = known.iloc[-1]
    return last, last["count"] != effective.iloc[-1]["count"]


def capital(x: Any, events: Any) -> Any:
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    rows = []
    for code, g in x.groupby("code"):
        ev = events[events.code == code]
        reports = {r.period: r for r in hist.reports(code)}
        for r in g.itertuples():
            item, late = select(ev, r.day)
            assert item["count"] == item.listed + item.locked and item["count"] > 0
            # 前一次可见股数与收盘价对应，普通 PE 仅作交叉检查，不反推或补齐股数。
            parent = rolling(
                reports,
                reports[date.fromisoformat(r.period)],
                0,
                "profit",
                date.fromisoformat(r.day),
            )
            rows.append(
                (
                    r.Index,
                    item.effective,
                    item.notice,
                    item.reason,
                    item["count"],
                    item.listed != item.float_a,
                    late,
                    parent,
                )
            )
    a = (
        pd.DataFrame(
            rows,
            columns=[
                "row",
                "effective",
                "notice",
                "reason",
                "known",
                "other_class",
                "late",
                "parent",
            ],
        )
        .set_index("row")
        .reindex(x.index)
    )
    assert a.notice.lt(x.day).all() and a.effective.le(x.day).all()
    a["pe_check"] = x.close * a.known / a.parent.where(a.parent.gt(0))
    a["pe_gap"] = a.pe_check - x.pe0
    a["pe_ok"] = a.pe_gap.abs().le(1e-6)
    a["old_pe_ok"] = (
        (x.close * x.shares / a.parent.where(a.parent.gt(0)) - x.pe0).abs().le(1e-6)
    )
    # 若任何一家公司存在跨股类或晚到变更，整组不用于比较，不静默改变同行集合。
    group = [x.day, x.industry]
    a["mixed_group"] = a.other_class.groupby(group).transform("any")
    a["late_group"] = a.late.groupby(group).transform("any")
    a["usable"] = ~(a.mixed_group | a.late_group)
    return a


def limits(z: Any) -> Any:
    """逐一移除同行。另将无法用行情对上的同行放在倍数两端，检验中位数影响。"""
    rows = []
    for _, g in z.groupby(CELL):
        for r in g[g.ref4_8.notna()].itertuples():
            peers = g[g.code.ne(r.code) & g.ape.notna()]
            m = peers.ape.tolist()
            assert len(m) >= 5 and np.isclose(median(m), r.ref_ape)
            unit = r.base / r.shares
            scale = 1.08**4
            values = (
                [
                    (unit * median(m[:i] + m[i + 1 :]) + 4 * r.dps) / scale
                    for i in range(len(m))
                ]
                if len(m) > 5
                else []
            )
            certain = peers[peers.pe_ok].ape.tolist()
            n = len(m) - len(certain)
            # 未核对者的倍数只假定为正。上下端不代表实际价格，不用于补值。
            low = (unit * median(certain + [0.0] * n) + 4 * r.dps) / scale
            high = (unit * median(certain + [float("inf")] * n) + 4 * r.dps) / scale
            rows.append(
                (
                    r.Index,
                    len(m),
                    n,
                    min(values, default=np.nan),
                    max(values, default=np.nan),
                    sum((v >= r.close) != r.test4 for v in values)
                    if values and r.any_core
                    else np.nan,
                    low,
                    high,
                )
            )
    return pd.DataFrame(
        rows,
        columns=[
            "row",
            "peers",
            "unconfirmed",
            "drop_min",
            "drop_max",
            "drop_flip",
            "bound_low",
            "bound_high",
        ],
    ).set_index("row")


def replay(x: Any, a: Any) -> Any:
    """只替换整组总股数，仍用冻结的原规则。停牌、未成交及缺行情保留原始状态。"""
    base = x.loc[~a.mixed_group].copy()
    original = base.copy()
    classify(original)
    assert original.test4.equals(base.test4) and np.allclose(
        original.ref4_8, base.ref4_8, equal_nan=True
    )
    z = base.copy()
    z["shares"] = a.known
    classify(z)
    assert z[NAMES].equals(base[NAMES])
    z = z.join(a[["pe_ok", "usable"]])
    z = z.join(limits(z))
    z["own_only"] = (z.base / z.shares * base.ref_ape + 4 * z.dps) / 1.08**4
    z["peer_only"] = (z.base / base.shares * z.ref_ape + 4 * base.dps) / 1.08**4
    r = x[
        [
            *KEY,
            "year",
            "industry",
            "period",
            "close",
            "pe0",
            "shares",
            "p0",
            "base",
            "any_core",
            *NAMES,
            "dps",
            "ape",
            "ref_ape",
            "ref4_8",
            "test4",
            "decision4",
        ]
    ].join(a)
    for col in ["dps", "ape", "ref_ape", "ref4_8", "test4", "decision4"]:
        r["new_" + col] = z[col]
    r = r.join(
        z[
            [
                "own_only",
                "peer_only",
                "peers",
                "unconfirmed",
                "drop_min",
                "drop_max",
                "drop_flip",
                "bound_low",
                "bound_high",
            ]
        ]
    )
    r["comparable"] = r.any_core & r.ref4_8.notna() & r.new_ref4_8.notna()
    r["flip"] = r.test4.ne(r.new_test4).where(r.comparable)
    r["robust"] = r.pe_ok & (r.bound_low.ge(r.close) | r.bound_high.lt(r.close))
    r["spaced"] = r.index.isin(spaced(r[r.usable & r.comparable], 4).index)
    return r


def summarize(cases: Any) -> Any:
    rows = []
    for label, t in [
        ("single", cases[~cases.mixed_group]),
        ("main", cases[cases.usable]),
        ("spaced", cases[cases.spaced]),
        ("bounds", cases[cases.usable & cases.robust]),
    ]:
        g = t[t.comparable]
        for key, part in [("all", g), *g.groupby(["test4", "new_test4"])]:
            ok = part[part.trade4 == "ok"]
            rows.append(
                {
                    "scope": label,
                    "group": str(key),
                    "n": len(part),
                    "firms": part.code.nunique(),
                    "dates": part.day.nunique(),
                    "before": part.test4.sum(),
                    "after": int(part.new_test4.sum()),
                    "flips": int(part.flip.sum()),
                    "complete": len(ok),
                    "loss_count": ok.loss4.sum() / 100,
                    "win_count": ok.win4.sum() / 100,
                    "median_cagr": ok.cagr4.median(),
                }
            )
    return pd.DataFrame(rows)


def earnings(cases: Any, events: Any) -> Any:
    """仅在起点评价完成后读取未来股数和实际持股。区分每股折算、起点条件、真实回报。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    trades = cases[cases.usable & cases.comparable & cases.trade4.eq("ok")]
    trades = trades.join(holdings(trades))
    rows = []
    for code, g in trades.groupby("code"):
        exchange = "sh" if code.startswith("6") else "sz"
        bars = {
            v[0]: v
            for v in json.loads(rel.read(f"daily/{exchange}.{code}.json"))["rows"]
        }
        reports = {r.period: r for r in hist.reports(code)}
        ev = events[events.code == code]
        for r in g.itertuples():
            end, late = select(ev, r.end4)
            action = (
                ev[ev.effective.between(r.filled, r.end4)]
                .reason.str.contains("配股")
                .any()
            )
            bar = bars[r.end4]
            unit = r.terminal / float(bar[4])
            assert np.isclose(unit * r.held, round(unit * r.held), rtol=0, atol=1e-6)
            assert np.isclose(
                (r.terminal + r.paid) * r.held / r.cost, r.mult4, rtol=1e-9
            )
            future = reports.get(offset(date.fromisoformat(r.period), 16))
            visible = (
                future is not None
                and str(future.notice) < r.end4
                and np.isfinite(r.fp4)
            )
            valid = visible and not late and not action and end.listed == end.float_a
            old_eps = r.converted4 / r.shares
            eps = r.fp4 * unit / end["count"] if valid else np.nan
            old_need = (r.close * 1.08**4 - 4 * r.dps) / r.ref_ape
            need = (r.close * 1.08**4 - 4 * r.new_dps) / r.new_ref_ape
            rows.append(
                (
                    code,
                    r.day,
                    r.end4,
                    end.effective,
                    end.notice,
                    end["count"],
                    late,
                    action,
                    visible,
                    unit,
                    old_eps,
                    eps,
                    old_need,
                    need,
                    r.mult4,
                )
            )
    t: Any = pd.DataFrame(
        rows,
        columns=[
            *KEY,
            "end",
            "effective",
            "notice",
            "end_shares",
            "late",
            "rights",
            "visible",
            "units",
            "legacy_eps",
            "eps",
            "legacy_need",
            "need",
            "wealth",
        ],
    )
    ok = t.eps.notna() & t.legacy_eps.notna()
    t["old_enough"] = t.legacy_eps.ge(t.legacy_need).where(ok)
    t["eps_only"] = t.eps.ge(t.legacy_need).where(ok)
    t["new_enough"] = t.eps.ge(t.need).where(ok)
    return t


def example(cases: Any, events: Any) -> Any:
    """东华软件跨期实例。报告期股数和新股上市股数分开，发行完成日仅做事后敏感性。"""
    r = cases[(cases.code == "002065") & (cases.day == "2017-09-29")].iloc[0]
    ev = events[events.code == r.code]
    end = ev[ev.effective.eq("2021-06-30")].iloc[0]
    issued = ev[ev.effective.eq("2021-10-26")].iloc[0]
    assert end.notice < r.end4 < issued.notice
    assert r.known == 3139787560 and r.trade4 == "ok"
    # 持有期间没有再送转。先前 7 月送股在买入前，不能重复加到未来每股盈利。
    assert (
        not ev.loc[ev.effective.gt(r.day) & ev.effective.le(r.end4), "reason"]
        .str.contains("送股|转增")
        .any()
    )
    rows = []
    for name, eps, pe in [
        ("legacy", r.converted4 / r.shares, r.ref_ape),
        ("period", r.fp4 / end["count"], r.new_ref_ape),
        ("issue_sensitivity", r.fp4 / issued["count"], r.new_ref_ape),
    ]:
        dps = r.dps if name == "legacy" else r.new_dps
        need = (r.close * 1.08**4 - 4 * dps) / pe
        rows.append(
            (name, eps, pe, need, eps >= need, (eps * pe + 4 * dps) / r.close, r.cagr4)
        )
    return pd.DataFrame(
        rows,
        columns=[
            "scope",
            "eps",
            "multiple",
            "required",
            "enough",
            "wealth",
            "actual_cagr",
        ],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fetch", action="store_true", help="仅从已有巨潮入口补取缺失原文"
    )
    args = parser.parse_args()
    x = inputs()
    cohort = x[x.industry.eq("计算机")]
    assert len(cohort) == 393 and cohort.day.nunique() == 30
    events = load_events(args.fetch)
    assert set(events.code) == set(cohort.code)
    checks = check_filings(events)
    a = capital(cohort, events)
    cases = replay(cohort, a)
    y = attach(x)
    cases = cases.join(
        y[
            [
                "trade4",
                "end4",
                "filled",
                "held",
                "cost",
                "mult4",
                "fp4",
                "converted4",
                "cagr4",
                "loss4",
                "win4",
            ]
        ]
    )
    stats = summarize(cases)
    realized = earnings(cases, events)
    example_rows = example(cases, events)
    for name, table in [
        ("events", events),
        ("filings", checks),
        ("cases", cases),
        ("summary", stats),
        ("earnings", realized),
        ("example", example_rows),
    ]:
        table.to_csv(DEST / f"{name}.csv", index=False)
    print(stats.to_string(index=False))
    print(example_rows.to_string(index=False))


if __name__ == "__main__":
    main()
