"""P2-B 业务连续性复核。供应商同比用于找矛盾，原报只替换两个案例的起点。"""

import argparse
import io
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release, offset
from effects import BASE, KEY, OUT, read
from p2_drivers import predict, start
from p2_safety import rolling
from pypdf import PdfReader

from stock_robot.domains.stock.archive.source_archive import (
    collect_documents,
    read_archived_pdf,
)

DEST = OUT / "p2_continuity"
ARCHIVE = DEST / "archive"
DAY = "2017-11-30"
# 累计口径与原预测的营业收入一致，不能混用营业总收入或单季同比。
METRICS = {
    "revenue": ("OPERATE_INCOME_PK", "OI_YOYRATIO_PK"),
    "profit": ("PARENTNETPROFIT", "PARENTNETPROFITTZ"),
    "adjusted": ("KCFJCXSYJLR", "KCFJCXSYJLRTZ"),
}
# 同一观察日、同一行业。按 2016 三季报、2016 年报、2017 三季报排列。
DOCS = {
    "002352": [
        (
            "2016-10-28/1202794967",
            "9f2a01d6c00fe03109137bd95ce18936717481de0bb99558cdca6ce5471d7d7a",
        ),
        (
            "2017-03-13/1203150372",
            "2eaa4eda6b2a9d780f1072ac28b0e34ce15f603ee5654abbf45d073fd9222b14",
        ),
        (
            "2017-10-27/1204081097",
            "3120d2183610930c4519fc0c0cc3d06b107a8e238cf0b729f5d51c687684f633",
        ),
    ],
    "600009": [
        (
            "2016-10-29/1202801644",
            "e427285a243df6f8fa065ffb8215863f4747406c276956c1ba19050cf4005190",
        ),
        (
            "2017-03-18/1203172372",
            "c5ca7cd1b2e4a7d689472965a521f8813d4bd04ce0f81f58e31f5bfbb69d3268",
        ),
        (
            "2017-10-28/1204085344",
            "dc58446ebe82887eb33a2441a99509675b8691bae04b9d669661303c39fe710f",
        ),
    ],
}


def inspect_panel(x: Any) -> Any:
    """逐起点核对滚动数和相隔一年的累计数。旧批次没有原报比较列。"""
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    hist = FinancialHistory(ROOT / "accepted.sqlite")
    assert (
        rel.digest
        == hist.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, group in x.groupby("code"):
        source = f"eastmoney-financial-snapshots/{code}.json"
        raw = json.loads(rel.read(source))
        indexed = {v["REPORT_DATE"][:10]: v for v in raw}
        assert len(indexed) == len(raw)
        reports = {r.period: r for r in hist.reports(code)}
        for obs in group.itertuples():
            t = date.fromisoformat(obs.period)
            day = date.fromisoformat(obs.day)
            anchor, prior = reports[t], reports[offset(t, -4)]
            assert str(anchor.notice) == obs.seen < obs.day
            parts = set()
            for i in range(3):
                q = offset(t, -4 * i)
                parts.update((q, offset(q, -4), offset(q, -(q.month // 3))))
                for key, field in [("s", "revenue"), ("p", "adjusted")]:
                    amount = rolling(reports, anchor, -i, field, day)
                    assert np.isclose(
                        amount, getattr(obs, f"{key}{i}"), rtol=1e-10, atol=0.01
                    )
            used = [reports[p] for p in sorted(parts)]
            assert all(r.notice < day and r.symbol == code for r in used)
            row: dict[str, Any] = {
                "code": code,
                "day": obs.day,
                "period": obs.period,
                "source_sha": rel.inputs[source],
                "issuer": anchor.issuer,
                "issuers": len({r.issuer for r in used}),
                "updates_unknown": any(not r.updated for r in used),
                "later_update": any(r.updated and r.updated >= day for r in used),
                "notice": str(anchor.notice),
                "updated": str(anchor.updated),
                "prior_notice": str(prior.notice),
                "prior_updated": str(prior.updated),
            }
            current = indexed[obs.period]
            prev = indexed[str(prior.period)]
            for field, (key, rate) in METRICS.items():
                a, b, y = current[key], prev[key], current.get(rate)
                for v, ref, record in [(a, anchor, current), (b, prior, prev)]:
                    assert (
                        record["ORG_CODE"] == ref.issuer
                        and record["SECURITY_CODE"] == code
                    )
                    assert (Decimal(str(v)) if v is not None else None) == ref.values[
                        field
                    ]
                row[field], row[field + "_prev"], row[field + "_reported"] = a, b, y
                delta = 100 * (a / b - 1) if a is not None and b and b > 0 else None
                row[field + "_calculated"] = delta
                # 按披露常用的两位百分数核对。正基数下再单列增减方向不一致。
                state = "缺资料"
                if b is not None and b <= 0:
                    state = "基数非正"
                elif y is not None and delta is not None:
                    d, v = round(delta, 2), round(y, 2)
                    state = (
                        "一致"
                        if d == v
                        else "方向不同"
                        if np.sign(d) != np.sign(v)
                        else "幅度不同"
                    )
                row[field + "_state"] = state
            rows.append(row)
    checks = pd.DataFrame(rows)
    assert len(checks) == 4617 and not checks.duplicated(KEY).any()
    for f in METRICS:
        print(f, checks[f + "_state"].value_counts().to_dict())
    print(
        "issuers, later, unknown",
        checks.issuers.value_counts().to_dict(),
        checks.later_update.sum(),
        checks.updates_unknown.sum(),
    )
    return checks


def breakdown(x: Any) -> Any:
    """利润变动按上年利润率固定后分解。比较两项是否在未来仍保持正贡献。"""
    raw = read(BASE.parent / "industry/source.csv")
    blocks = []
    for h in (2, 4):
        pred = predict(x, h)
        g = pred.merge(
            raw[[*KEY, f"fs{h}", f"fp{h}"]], on=KEY, validate="1:1", how="left"
        )
        g["h"] = h
        g["sales_effect"] = (g.s0 - g.s1) * g.p1 / g.s1
        g["rate_effect"] = g.p0 - g.p1 - g.sales_effect
        g["driver"] = np.select(
            [
                g.sales_effect.gt(0) & g.rate_effect.gt(0),
                g.sales_effect.gt(0),
                g.rate_effect.gt(0),
            ],
            ["均正", "仅收入为正", "仅利润率为正"],
            default="均未增加",
        )
        g["mature"] = g.year.le(2025 - h)
        g["actual"] = g[f"fp{h}"]
        valid = g.actual.notna() & g[f"fs{h}"].gt(0)
        assert g.loc[~g.mature, "actual"].isna().all()
        g["sales_future"] = ((g[f"fs{h}"] - g.s0) * g.m0).where(valid)
        g["rate_future"] = g.actual - g.p0 - g.sales_future
        g["sales_up"] = g.sales_future.gt(0).where(valid)
        g["margin_up"] = g.rate_future.gt(0).where(valid)
        g["profit_up"] = g.actual.gt(g.p0).where(g.actual.notna())
        for method in ["flat", "both"]:
            g["error_" + method] = 100 * (g[method] - g.actual).abs() / g.s0
        blocks.append(g)
    return pd.concat(blocks, ignore_index=True)


def summarize(g: Any) -> Any:
    """保留缺资料和未到期分母，去重在看后果前完成。"""
    rows = []
    for name, frame in [("全部", g), ("去重", g[g.spaced]), *g.groupby("era")]:
        for (h, driver), t in frame.groupby(["h", "driver"]):
            rows.append(
                {
                    "scope": name,
                    "h": h,
                    "driver": driver,
                    "n": len(t),
                    "firms": t.code.nunique(),
                    "mature": t.mature.sum(),
                    "profit_n": t.actual.count(),
                    "both_n": t.rate_future.count(),
                    "sales_up": t.sales_up.sum(),
                    "margin_up": t.margin_up.sum(),
                    "profit_up": t.profit_up.sum(),
                    "flat": t.error_flat.median(),
                    "combined": t.error_both.median(),
                }
            )
    return pd.DataFrame(rows)


def pages(code: str, fetch: bool) -> tuple[list[PdfReader], list[dict]]:
    """三份合并报告原件逐份锁定，2016 年年报和 2017 年三季报必须在起点前公开。"""
    urls = [
        f"https://static.cninfo.com.cn/finalpage/{doc}.PDF" for doc, _ in DOCS[code]
    ]
    if fetch:
        collect_documents(
            [{"source_url": u} for u in urls],
            ARCHIVE,
            allowed_hosts={"static.cninfo.com.cn"},
        )
    index = json.loads((ARCHIVE / "manifest.json").read_bytes())["documents"]
    pdfs = []
    refs = []
    for (doc, sha), url in zip(DOCS[code], urls, strict=True):
        rec = index[url]
        assert rec["sha256"] == sha and rec["source_url"] == url and doc[:10] < DAY
        raw = read_archived_pdf(ARCHIVE, rec, max_bytes=10_000_000)
        pdfs.append(PdfReader(io.BytesIO(raw)))
        refs.append(
            {
                "code": code,
                "day": DAY,
                "notice": doc[:10],
                "url": url,
                "sha": sha,
                "fetched": rec["fetched_at"],
                "version": 1,
                "unit": "元",
            }
        )
    return pdfs, refs


def verify_case(code: str, check: Any, fetch: bool) -> tuple[list[dict], dict, dict]:
    """限定页、表、列、单位和主体。用年报的分季度表交叉检查合并口径。"""
    pdfs, refs = pages(code, fetch)
    sf = code == "002352"
    cells = []

    def page(i: int, p: int) -> str:
        return pdfs[i].pages[p - 1].extract_text()

    def amounts(i: int, p: int, labels: list[str]) -> dict:
        # 表中百分比和每股值均不含千位分隔符。保留列间空格，避免同比粘入下个金额。
        text = page(i, p)
        block = re.split("经营活动产生的|加权平均", text[text.index("营业收入") :])[0]
        assert "扣除非经常性损益" in "".join(block.split())
        nums = [
            Decimal(s.replace(",", ""))
            for s in re.findall(r"\d{1,3}(?:,\d{3})+\.\d{2}", block)
        ]
        n = len(labels)
        assert len(nums) == len(METRICS) * n
        matrix = {}
        for j, field in enumerate(METRICS):
            matrix[field] = nums[j * n : (j + 1) * n]
            for label, value in zip(labels, matrix[field], strict=True):
                cells.append(
                    dict(**refs[i], page=p, period=label, field=field, value=value)
                )
        return matrix

    for i, year in enumerate((2016, 2016, 2017)):
        title = "".join(page(i, 1).split())
        issuer = ("马鞍山鼎泰" if i == 0 else "顺丰控股") if sf else "上海国际机场"
        assert issuer in title and str(year) + "年" in title
    assert refs[2]["notice"] == check.notice and refs[0]["notice"] == check.prior_notice
    old = amounts(0, 3, ["2016Q3", "2016YTD"] if sf else ["2016YTD", "2015YTD"])
    now = amounts(2, 3, ["2017Q3", "2017YTD"] if sf else ["2017YTD", "2016YTD"])
    fiscal = amounts(1, 9 if sf else 5, ["2016", "2015", "2014"])
    quarter = amounts(1, 10 if sf else 6, [f"2016Q{i}" for i in range(1, 5)])
    if sf:
        assert "反向购买" in "".join(page(2, 3).split())
        assert "快递物流行业" in "".join(page(1, 8).split())
        assert "合并财务报表比较信息是泰森控股及其子公司" in "".join(page(1, 9).split())
    case: dict[str, Any] = {"code": code, "day": DAY}
    for field in METRICS:
        assert sum(quarter[field]) == fiscal[field][0]
        before = sum(quarter[field][:3], Decimal(0))
        current = now[field][int(sf)]
        original = old[field][int(sf)]
        frozen = Decimal(str(getattr(check, field + "_prev")))
        case[field + "_frozen_prior"] = frozen
        case[field + "_original_prior"] = original
        case[field + "_comparable_prior"] = before
        case[field + "_original_current"] = current
        case[field + "_ttm"] = current + quarter[field][-1]
        if not sf:
            assert before == original == now[field][1] == frozen
        elif field == "adjusted":
            assert frozen == original != before
            assert f"{(current / before - 1) * 100:.2f}%" in page(2, 3)
        else:
            assert frozen == before != original
    # 两家公司最新合并利润表均提供同口径前三季度营业收入、成本及归母利润。
    for field, p in [("revenue", 19 if sf else 14), ("profit", 20 if sf else 16)]:
        pair = "".join(
            f"{case[field + k]:,.2f}"
            for k in ["_original_current", "_comparable_prior"]
        )
        assert pair in "".join(page(2, p).split())
    p = 19 if sf else 14
    line = "".join(page(2, p).split()).split("其中：营业成本")[1].split("利息支出")[0]
    cost = [
        Decimal(s.replace(",", ""))
        for s in re.findall(r"\d{1,3}(?:,\d{3})+\.\d{2}", line)
    ]
    assert len(cost) == (2 if sf else 4)
    current_cost, prior_cost = cost[-2:]
    for label, v in zip(["2017YTD", "2016YTD"], cost[-2:], strict=True):
        cells.append(dict(**refs[2], page=p, period=label, field="cost", value=v))
    # 分开营业成本导致的毛利率变化与其余扣非利润率变化，不将残差解释为定价能力。
    for version in ("frozen", "original"):
        if version == "original":
            a, b, c, d = (
                case[k]
                for k in (
                    "revenue_original_current",
                    "revenue_comparable_prior",
                    "adjusted_original_current",
                    "adjusted_comparable_prior",
                )
            )
            case["gross_change_pp"] = 100 * (prior_cost / b - current_cost / a)
            case["cost_effect"] = a * case["gross_change_pp"] / 100
        else:
            a, b, c, d = (
                Decimal(str(getattr(check, k)))
                for k in ("revenue", "revenue_prev", "adjusted", "adjusted_prev")
            )
        case[version + "_sales_effect"] = (a - b) * d / b
        case[version + "_rate_effect"] = c - d - case[version + "_sales_effect"]
        case[version + "_growth"] = 100 * (c / d - 1)
    case["other_rate_effect"] = case["original_rate_effect"] - case["cost_effect"]
    return cells, case, fiscal


def scenarios(g: Any, checks: Any, fetch: bool) -> None:
    """同起点、同终点。仅换起点口径，原报情景用最近三个完整财年替代不可比的滚动历史。"""
    cells, cases, forecasts = [], [], []
    for code in DOCS:
        chk = checks[checks.code.eq(code) & checks.day.eq(DAY)].iloc[0]
        records, row, fiscal = verify_case(code, chk, fetch)
        cells.extend(records)
        cases.append(row)
        rev, adj = fiscal["revenue"], fiscal["adjusted"]
        annual_margin = median(float(a / s) for a, s in zip(adj, rev, strict=True))
        for r in g[g.day.eq(DAY) & g.code.eq(code)].itertuples():
            assert r.industry == "交通运输" and np.isclose(
                r.s0, float(row["revenue_ttm"]), atol=0.01, rtol=0
            )
            sales = r.s0 * float(rev[0] / rev[2]) ** (r.h / 2)
            for method, forecast in {
                "原滚动不变": r.flat,
                "同口径滚动不变": float(row["adjusted_ttm"]),
                "原滚动联合": r.both,
                "年报同口径联合": sales * annual_margin,
            }.items():
                forecasts.append(
                    {
                        "code": code,
                        "day": DAY,
                        "h": r.h,
                        "method": method,
                        "forecast": forecast,
                        "actual": r.actual,
                        "error": 100 * abs(forecast - r.actual) / r.s0,
                    }
                )
    assert len(cells) == 70 and len(forecasts) == 16
    for name, rows in [("cells", cells), ("originals", cases), ("forecast", forecasts)]:
        pd.DataFrame(rows).to_csv(DEST / f"{name}.csv", index=False)
    print(pd.DataFrame(forecasts).round(4).to_string(index=False))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fetch", action="store_true", help="按锁定的巨潮文件清单补取六份报告"
    )
    args = parser.parse_args()
    x = start()
    x = x[x.eligible].copy()
    checks = inspect_panel(x)
    g = breakdown(x)
    assert g.groupby("h").actual.count().to_dict() == {2: 4612, 4: 3684}
    stats = summarize(g)
    DEST.mkdir(parents=True, exist_ok=True)
    scenarios(g, checks, args.fetch)
    checks.to_csv(DEST / "checks.csv", index=False)
    keep = [
        *KEY,
        "era",
        "industry",
        "spaced",
        "mature",
        "h",
        "s0",
        "s1",
        "p0",
        "p1",
        "sales_effect",
        "rate_effect",
        "driver",
        "actual",
        "sales_future",
        "rate_future",
        "error_flat",
        "error_both",
    ]
    g[keep].to_csv(DEST / "drivers.csv", index=False)
    stats.to_csv(DEST / "summary.csv", index=False)
    print(stats.head(16).round(3).to_string(index=False))


if __name__ == "__main__":
    main()
