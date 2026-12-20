"""P2 深化。用冻结年报检验盈利回报、估值倍数及股息情景。"""

import itertools
import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from audit import FULL, ROOT, FinancialHistory, Release
from effects import KEY, NAMES, OUT
from p2 import attach, inputs, spaced

DEST = OUT / "p2_intrinsic"
CUTOFF = date(2025, 12, 31)
HORIZON = 4
TERMINAL_GROWTH = 0.02
TERMINAL_ROE = 0.12
DISCOUNT = 0.10
STAGE_GROWTH = 0.04


def annual_data(x: Any) -> Any:
    """将供应商年报指标与已归档报表按证券、报告期及公告日核对。"""
    release = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    history = FinancialHistory(ROOT / "accepted.sqlite")
    assert (
        release.digest
        == history.batch["source_sha256"]
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    fields = ["ROEKCJQ", "ROIC", "BPS", "FCFF_FORWARD", "FCFF_BACK", "TOTAL_SHARE"]
    for code, group in x.groupby("code"):
        reports = {r.period: r for r in history.reports(code)}
        raw: Any = pd.DataFrame(
            json.loads(release.read(f"eastmoney-financial-snapshots/{code}.json"))
        )
        raw["period"] = pd.to_datetime(raw.REPORT_DATE).dt.date
        raw["notice"] = pd.to_datetime(raw.NOTICE_DATE, errors="coerce").dt.date
        raw = raw[raw.REPORT_DATE.str[5:10].eq("12-31") & raw.SECURITY_CODE.eq(code)]
        # 同期出现多个候选时不替来源猜测版本。
        raw = raw.loc[~raw.duplicated(subset=["period"], keep=False)].copy()
        raw[fields] = (
            raw[fields]
            .apply(pd.to_numeric, errors="coerce")
            .replace([np.inf, -np.inf], np.nan)
        )
        by_year = {}
        for item in raw.itertuples(index=False):
            report = reports.get(item.period)
            if (
                report is not None
                and report.notice == item.notice
                and report.values["adjusted"] is not None
            ):
                by_year[item.period.year] = (item, report)
        for r in group.itertuples():
            asof, period = date.fromisoformat(r.day), date.fromisoformat(r.period)
            visible = {
                y: v
                for y, v in by_year.items()
                if v[0].period <= period and v[0].notice < asof
            }
            y = max(visible, default=0)
            window = [visible.get(i) for i in (y, y - 1, y - 2)]
            row = {
                "row": r.Index,
                "annual_year": y or np.nan,
                "annual_notice": visible[y][0].notice.isoformat() if y else "",
                "parent_equity": reports[period].values["parent_equity"] is not None,
            }
            for i, entry in enumerate(window):
                if entry is None:
                    continue
                item, report = entry
                if item.BPS > 0:
                    row[f"roe{i}"] = item.ROEKCJQ / 100
                    row[f"roic{i}"] = item.ROIC / 100
                if i == 0:
                    row["forward_present"] = np.isfinite(item.FCFF_FORWARD)
                    row["back_present"] = np.isfinite(item.FCFF_BACK)
                    row["annual_bps"] = item.BPS
                    row["annual_def"] = item.ROEKCJQ
                    row["annual_profit"] = float(report.values["adjusted"])
                    archival_shares = report.values["shares"]
                    if (
                        archival_shares is not None
                        and archival_shares > 0
                        and item.BPS > 0
                        and np.isclose(item.TOTAL_SHARE, float(archival_shares))
                    ):
                        row["book_return"] = float(report.values["adjusted"]) / (
                            item.BPS * float(archival_shares)
                        )
            for h in (2, 4):
                later = by_year.get(y + h)
                if later is not None:
                    item, _ = later
                    if asof < item.notice <= CUTOFF and item.BPS > 0:
                        row[f"future_roe{h}"] = item.ROEKCJQ / 100
                        row[f"future_roic{h}"] = item.ROIC / 100
            rows.append(row)
    return pd.DataFrame(rows).set_index("row").reindex(x.index)


def stable_multiple(rate: float, growth: float, roe: float) -> float:
    """估值日利润倍数。稳定增长需要留存 g/ROE，且股权折现率须高于增长率。"""
    if not 0 <= growth < rate or roe <= 0 or growth > roe:
        raise ValueError("稳定期增长、折现率或资本回报不适用")
    return (1 + growth) * (1 - growth / roe) / (rate - growth)


def two_stage_multiple(
    rate: float, growth: float, roe: Any, terminal_growth: float, terminal_roe: float
) -> tuple[Any, Any]:
    """按增长需要扣除再投资。观测 ROE 只作未来净资产回报的情景代理。"""
    terminal = stable_multiple(rate, terminal_growth, terminal_roe)
    if growth < 0:
        raise ValueError("首阶段仅测非负盈利增长")
    ratio = (1 + growth) / (1 + rate)
    first = (1 - growth / roe) * sum(ratio**year for year in range(1, HORIZON + 1))
    last = ratio**HORIZON * terminal
    return first + last, last


def dividend_multiple(rate: float, growth: Any) -> Any:
    """给定起点每股派息，计算四年增长及之后稳定增长的现值倍数。"""
    ratio = (1 + growth) / (1 + rate)
    terminal = (1 + TERMINAL_GROWTH) / (rate - TERMINAL_GROWTH)
    return (
        sum(ratio**year for year in range(1, HORIZON + 1)) + ratio**HORIZON * terminal
    )


def reverse_dividend(dps: Any, price: Any, rate: float) -> tuple[Any, Any]:
    """反求前四年派息增速。超出测试区间的起点按方向保留。"""
    ratio = price / dps.where(dps.gt(0))
    lo = np.full(len(ratio), -0.2)
    hi = np.full(len(ratio), 0.3)
    valid = ratio.between(dividend_multiple(rate, -0.2), dividend_multiple(rate, 0.3))
    status = np.select(
        [
            ratio.isna(),
            ratio.lt(dividend_multiple(rate, -0.2)),
            ratio.gt(dividend_multiple(rate, 0.3)),
        ],
        ["缺持续股息", "低于区间", "高于区间"],
        default="区间内",
    )
    for _ in range(45):
        mid = (lo + hi) / 2
        smaller = dividend_multiple(rate, mid) < ratio
        lo, hi = np.where(smaller, mid, lo), np.where(smaller, hi, mid)
    result = pd.Series((lo + hi) / 2, index=ratio.index).where(valid)
    assert np.allclose(dividend_multiple(rate, result[valid]), ratio[valid], rtol=1e-12)
    return result, status


def scenarios(x: Any) -> Any:
    """估值前固定假设，不据历史收益挑选参数。"""
    x = x.copy()
    eps = x.base / x.shares
    x["roe3"] = x[["roe0", "roe1", "roe2"]].median(axis=1, skipna=False)
    x["roic3"] = x[["roic0", "roic1", "roic2"]].median(axis=1, skipna=False)
    x["eligible"] = (
        eps.gt(0) & x.roe3.ge(STAGE_GROWTH) & x.alert.eq(0) & x.ref4_8.notna()
    )
    roe = x.roe3.where(x.eligible)
    mul, tv = two_stage_multiple(
        DISCOUNT, STAGE_GROWTH, roe, TERMINAL_GROWTH, TERMINAL_ROE
    )
    x["retention"] = STAGE_GROWTH / roe
    x["terminal_weight"] = tv / mul
    x["two_stage"] = eps * mul
    fixed, _ = two_stage_multiple(
        DISCOUNT, STAGE_GROWTH, TERMINAL_ROE, TERMINAL_GROWTH, TERMINAL_ROE
    )
    x["fixed_roe"] = eps * fixed
    x["earnings"] = x.p0 / x.shares / DISCOUNT
    x["old"] = x.ref4_8
    x["dividend"] = x.dps.where(x.dps.gt(0)) * dividend_multiple(DISCOUNT, STAGE_GROWTH)
    x["required_growth"], x["reverse_status"] = reverse_dividend(
        x.dps, x.close, DISCOUNT
    )
    for rate in (0.08, 0.10, 0.12):
        for growth in (0.0, 0.02, 0.04):
            m, _ = two_stage_multiple(rate, STAGE_GROWTH, roe, growth, TERMINAL_ROE)
            x[f"scenario_{rate:.2f}_{growth:.2f}"] = eps * m
    return x


def comparison(z: Any) -> tuple[Any, Any]:
    """共同样本按日期选择前四分之一。起点选择不读取后续交易字段。"""
    summaries = []
    cases = []
    eligible = z[z.eligible & z.any_core].copy()
    for universe, group, models in (
        ("all", eligible, ["two_stage", "fixed_roe", "earnings", "old"]),
        (
            "dividend",
            eligible[eligible.dividend.notna()],
            ["two_stage", "fixed_roe", "earnings", "old", "dividend"],
        ),
    ):
        for h in (2, 4):
            buckets = ["day", "industry"]
            within_industry = group[group.groupby(buckets).code.transform("size").ge(4)]
            for scope, sample in (
                ("full", group),
                ("spaced", spaced(group, h)),
                ("industry", within_industry),
            ):
                sample = sample[sample.year.le(2025 - h)]
                for model in models:
                    score = sample[model] / sample.close
                    # 低倍数的简单对照和所有模型共用相同名额、日期和证券池。
                    order = sample.assign(score=score).sort_values(
                        ["day", "score", "code"], ascending=[True, False, True]
                    )
                    byday = order.groupby(
                        buckets if scope == "industry" else ["day"], sort=False
                    )
                    select = byday.cumcount() < np.ceil(
                        byday.code.transform("size") / 4
                    )
                    for side, flag in (
                        ("top", select),
                        ("rest", ~select),
                        ("above", order.score.ge(1)),
                        ("below", order.score.lt(1)),
                    ):
                        s = order[flag]
                        status = s[f"trade{h}"]
                        ret = s[f"cagr{h}"]
                        part = s[
                            [*KEY, "year", "era", "industry", "score", *NAMES]
                        ].assign(
                            model=model,
                            side=side,
                            universe=universe,
                            scope=scope,
                            h=h,
                            status=status,
                            cagr=ret,
                            net=s[f"net{h}"],
                            loss=s[f"loss{h}"],
                            win=s[f"win{h}"],
                        )
                        cases.append(part)
                        for era, t in (("both", part), *part.groupby("era")):
                            ok = t[t.status.eq("ok")]
                            account = t.net.where(t.status.ne("首笔未成"), 0)
                            summaries.append(
                                {
                                    "universe": universe,
                                    "h": h,
                                    "scope": scope,
                                    "model": model,
                                    "side": side,
                                    "era": era,
                                    "n": len(t),
                                    "complete": len(ok),
                                    "firms": ok.code.nunique(),
                                    "median": ok.cagr.median(),
                                    "loss": ok.loss.mean(),
                                    "win": ok.win.mean(),
                                    "account_n": account.count(),
                                    "account": account.mean(),
                                    "date_net": account.groupby(t.day).mean().mean(),
                                }
                            )
    return pd.DataFrame(summaries), pd.concat(cases, ignore_index=True)


def operating(z: Any) -> Any:
    """按起点回报率区间检查未来 ROE、ROIC 以及每股盈利，缺失分别计数。"""
    result = []
    for name in ("roe", "roic"):
        source = f"{name}3"
        bands = pd.cut(z[source], [-np.inf, 0, 0.08, 0.12, 0.20, np.inf], right=False)
        for h in (2, 4):
            future = f"future_{name}{h}"
            for scope, s in (("full", z), ("spaced", spaced(z, h)), *z.groupby("era")):
                for band, t in s.groupby(bands, observed=True):
                    valid = t.dropna(subset=[future])
                    eps = t[f"converted{h}"].dropna()
                    result.append(
                        {
                            "field": name,
                            "h": h,
                            "scope": scope,
                            "band": str(band),
                            "n": len(t),
                            "future_n": len(valid),
                            "firms": valid.code.nunique(),
                            "initial": valid[source].median(),
                            "future": valid[future].median(),
                            "above12": 100 * valid[future].ge(0.12).mean(),
                            "error_self": (valid[source] - valid[future])
                            .abs()
                            .median(),
                            "error_fixed": (0.12 - valid[future]).abs().median(),
                            "eps_n": len(eps),
                            "eps_grow": 100 * eps.gt(t.loc[eps.index, "p0"]).mean(),
                        }
                    )
    return pd.DataFrame(result)


def grids() -> Any:
    rows = []
    for rate, growth, roe in itertools.product(
        (0.08, 0.10, 0.12), (0.0, 0.02, 0.04), (0.08, 0.12, 0.20)
    ):
        rows.append(
            {
                "discount": rate,
                "growth": growth,
                "roe": roe,
                "multiple": stable_multiple(rate, growth, roe),
            }
        )
    return pd.DataFrame(rows)


def dividend_evidence(z: Any) -> Any:
    """按原持有期起点股数计算实际除息金额，只给完整成交样本计算金额。"""
    release = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        release.digest
        == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    rows = []
    for code, s in z[z.dps.gt(0)].groupby("code"):
        events = {}
        for ev in json.loads(release.read(f"dividends-by-issuer/{code}.json")):
            day = (ev["除权除息日"] or "")[:10]
            if day and ev["方案进度"] == "实施分配":
                dividend, bonus = events.get(day, (0.0, 0.0))
                events[day] = (
                    dividend + (ev["现金分红-现金分红比例"] or 0) / 10,
                    bonus + (ev["送转股份-送转总比例"] or 0) / 10,
                )
        for r in s.itertuples():
            actual = np.nan
            if r.trade4 == "ok":
                shares, cash = r.held, 0.0
                for d, (div, bonus) in sorted(events.items()):
                    if r.filled < d <= r.end4:
                        cash += shares * div
                        shares += int(shares * bonus + 0.5)
                actual = cash / r.held if r.held > 0 else np.nan
            need = r.dps * sum((1 + r.required_growth) ** h for h in range(1, 5))
            fixed = r.dps * sum((1 + STAGE_GROWTH) ** h for h in range(1, 5))
            rows.append(
                (
                    r.code,
                    r.day,
                    r.reverse_status,
                    r.required_growth,
                    r.trade4,
                    actual,
                    need,
                    fixed,
                    r.cagr4,
                )
            )
    return pd.DataFrame(
        rows,
        columns=[
            *KEY,
            "status",
            "growth",
            "trade",
            "actual",
            "required_cash",
            "fixed_cash",
            "cagr4",
        ],
    )


def sensitivity(z: Any) -> Any:
    """用相同盈利和再投资假设，逐项检查九种终值设定是否达到现价。"""
    sample = z[z.eligible & z.any_core]
    ratios = sample[[k for k in sample if k.startswith("scenario_")]].div(
        sample.close, axis=0
    )
    meets = ratios.ge(1)
    all_meet = meets.all(axis=1)
    any_meet = meets.any(axis=1)
    rows = []
    for logic, part in (
        ("all", sample),
        *((name, sample[sample[name]]) for name in NAMES),
    ):
        idx = part.index
        rows.append(
            {
                "logic": logic,
                "n": len(part),
                "always": int(all_meet.loc[idx].sum()),
                "never": int((~any_meet.loc[idx]).sum()),
                "depends": int((any_meet & ~all_meet).loc[idx].sum()),
                "terminal_share": part.terminal_weight.median(),
                "reinvestment": part.retention.median(),
                "low": ratios.loc[idx].min(axis=1).median(),
                "high": ratios.loc[idx].max(axis=1).median(),
            }
        )
    return pd.DataFrame(rows)


def main() -> None:
    signals = inputs()
    annual = annual_data(signals)
    x = scenarios(signals.join(annual))
    # 后续标签仅用于评价。年度未来指标也只在汇总时读取。
    z = attach(x)
    results, cases = comparison(z)
    dividend = dividend_evidence(z)
    metrics = {
        "annual": z[
            [
                *KEY,
                "industry",
                "era",
                "eligible",
                "any_core",
                "close",
                *annual.columns,
                "roe3",
                "roic3",
                "two_stage",
                "fixed_roe",
                "earnings",
                "old",
                "dividend",
                "retention",
                "terminal_weight",
                *[k for k in z if k.startswith("scenario_")],
            ]
        ],
        "grid": grids(),
        "operating": operating(z),
        "comparison": results,
        "cases": cases,
        "dividend": dividend,
        "sensitivity": sensitivity(z),
    }
    DEST.mkdir(parents=True, exist_ok=True)
    for name, part in metrics.items():
        part.to_csv(DEST / f"{name}.csv", index=False)
        print(name, len(part))


if __name__ == "__main__":
    main()
