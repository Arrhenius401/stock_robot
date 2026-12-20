"""以公司和连续月份为单位做配对对照，重叠窗口不当作独立试验。"""

from collections import defaultdict
from statistics import fmean, median

import numpy as np


def _interval(values: list[float], block: int, seed: int) -> list[float]:
    n = len(values)
    starts = np.random.default_rng(seed).integers(
        0, n, (3000, (n + block - 1) // block)
    )
    idx = ((starts[:, :, None] + np.arange(block)) % n).reshape(3000, -1)[:, :n]
    return np.percentile(np.asarray(values)[idx].mean(axis=1), [2.5, 97.5]).tolist()


def _average(rows: list[dict], key: str, by: str) -> list[float]:
    groups = defaultdict(list)
    for r in rows:
        groups[r[by]].append(r[key])
    return [fmean(groups[k]) for k in sorted(groups)]


def paired(
    rows: list[dict], months: int, seed: int, *, uncertainty: bool = True
) -> dict:
    """每行已对齐同一证券、建仓日、期限、成本情景和基准。"""
    firms = _average(rows, "delta", "code")
    monthly = _average(rows, "delta", "day")
    result = {
        "windows": len(rows),
        "companies": len(firms),
        "starts": len(monthly),
        "losses": sum(r["net"] < 0 for r in rows),
        "deep": sum(r["net"] <= -0.1 for r in rows),
        "baseline_losses": sum(r["baseline"] < 0 for r in rows),
        "delta": fmean(firms),
        "month_delta": fmean(monthly),
    }
    for key in ("net", "dd", "weight", "baseline", "dd_delta", "weight_delta"):
        result[key] = fmean(_average(rows, key, "code"))
    if uncertainty:
        # 事后在相近日均仓位内配对，只解释风险敞口，绝不反向生成交易信号。
        matched = [r for r in rows if abs(r["weight_delta"]) <= 0.01]
        result["similar_weight_windows"] = len(matched)
        result["similar_weight_delta"] = (
            fmean(_average(matched, "delta", "code")) if matched else None
        )
        result["firm_interval"] = _interval(firms, 1, seed) if len(firms) > 1 else None
        # 月份缺口不能拼成连续历史，覆盖不足两个整块时不给区间。
        times = sorted({int(r["day"][:4]) * 12 + int(r["day"][5:7]) for r in rows})
        result["month_interval"] = (
            _interval(monthly, months, seed)
            if len(times) >= 2 * months and times[-1] - times[0] + 1 == len(times)
            else None
        )
        sizes = {}
        for n in (30, 100, 300, 500):
            if n >= len(firms):
                continue
            rng = np.random.default_rng(seed + n)
            a = np.asarray(firms)
            means = [
                a[rng.choice(len(a), n, replace=False)].mean() for _ in range(1000)
            ]
            sizes[str(n)] = np.percentile(means, [2.5, 97.5]).tolist()
        result["company_subsamples"] = sizes
    return result


def describe(rows: list[dict], months: int, seed: int) -> dict:
    # 先构造配对的持有期统计，再按起始月份和市值分组计算对比结果。
    base = paired(rows, months, seed)
    size_by_month = defaultdict(list)
    for r in rows:
        if r["size"] is not None:
            size_by_month[r["day"]].append(r["size"])
    med = {k: median(v) for k, v in size_by_month.items()}
    groups = defaultdict(list)
    for r in rows:
        size = (
            "未知"
            if r["size"] is None
            else "大"
            if r["size"] >= med[r["day"]]
            else "小"
        )
        era = (
            "2019年前及当年"
            if r["end"] < "2020"
            else "2020年起"
            if r["day"] >= "2020"
            else "跨期"
        )
        for key, value in (
            ("industry", r["industry"]),
            ("profit", r["profit"]),
            ("size", size),
            ("era", era),
            ("sample", r["sample"]),
        ):
            groups[key + "=" + value].append(r)
    base["groups"] = {
        name: paired(part, months, seed, uncertainty=False)
        for name, part in sorted(groups.items())
    }
    return base
