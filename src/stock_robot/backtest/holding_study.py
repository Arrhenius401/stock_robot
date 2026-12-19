"""离线财务库、经营事件查询和单股对照实验。运行 python -m stock_robot.backtest.holding_study --help。"""

from __future__ import annotations

import argparse
import csv
import json
import platform
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

from stock_robot.analysis.operating_risk import operating_risk
from stock_robot.backtest.daily import TradingCosts
from stock_robot.backtest.holding import (
    RULES,
    IncompleteHolding,
    Outcome,
    replay_holding,
)
from stock_robot.backtest.holding_inputs import Panel, calendar, panel
from stock_robot.backtest.holding_stats import describe
from stock_robot.data.processing.financial_snapshot import LIMITATION, get_financials
from stock_robot.data.storage.financial_history import (
    FinancialHistory,
    Release,
    import_release,
)
from stock_robot.data.storage.source_files import SourceFileReceipt, publish_source_json

BASE = {
    "hold30": "hold40",
    "hold50": "hold40",
    "dip": "hold40",
    "pe": "dip",
    "pb": "dip",
    "up": "dip",
    "defend": "hold30",
}
CASES = {
    "base": (1, TradingCosts()),
    "late": (2, TradingCosts()),
    "double": (
        1,
        TradingCosts(**{k: 2 * v for k, v in asdict(TradingCosts()).items()}),
    ),
}


def _hash(file: Path) -> str:
    return SourceFileReceipt.inspect(file).sha256


def _code_hash() -> dict[str, str]:
    src = Path(__file__).resolve().parents[1]
    files = [
        *sorted((src / "backtest").glob("holding*.py")),
        src / "backtest/daily.py",
        src / "analysis/operating_risk.py",
        src / "data/processing/financial_snapshot.py",
        src / "data/storage/financial_history.py",
    ]
    return {p.name: _hash(p) for p in files}


def _pair(
    code: str, day: str, end: str, sample: str, groups: dict, a: Outcome, b: Outcome
) -> dict:
    return {
        "code": code,
        "day": day,
        "end": end,
        "sample": sample,
        **groups,
        "net": a.net,
        "dd": a.drawdown,
        "weight": a.weight,
        "baseline": b.net,
        "delta": a.net - b.net,
        "dd_delta": a.drawdown - b.drawdown,
        "weight_delta": a.weight - b.weight,
    }


class ExcludedWindow(ValueError):
    def __init__(self, reason: str, partial: dict[str, IncompleteHolding | Outcome]):
        super().__init__(reason)
        self.partial = partial


def _window(
    code: str, p: Panel, m: int, months: int, case: str, trace: bool
) -> dict[str, Outcome]:
    # 在同一持有窗口中按策略和成本设定演算，保留因行情或交易条件不足而无法配对的情况。
    start, end = p.ends[m], p.ends[m + months]
    if start not in p.observations or p.observations[start].drawdown is None:
        raise ExcludedWindow("无预热", {})
    results: dict[str, Outcome] = {}
    failed: dict[str, IncompleteHolding] = {}
    lag, cost = CASES[case]
    for policy in RULES:
        try:
            results[policy.name] = replay_holding(
                code,
                p.bars,
                p.observations,
                start,
                end,
                policy,
                lag=lag,
                costs=cost,
                trace=trace,
            )
        except IncompleteHolding as exc:
            failed[policy.name] = exc
        except ValueError as exc:
            if str(exc) == "初始风险条件不允许开仓" and policy.name == "defend":
                continue
            raise
    if failed:
        reason = (
            "缺行情" if any(str(e) == "缺行情" for e in failed.values()) else "首笔未成"
        )
        raise ExcludedWindow(reason, {**results, **failed})
    return results


class Tables:
    def __init__(self, root: Path, stack: ExitStack):
        self.root = root
        self.stack = stack
        self.writers: dict[str, csv.DictWriter] = {}

    def put(self, table: str, values: dict):
        if table not in self.writers:
            file = self.stack.enter_context(
                (self.root / (table + ".csv")).open(
                    "x", encoding="utf-8-sig", newline=""
                )
            )
            self.writers[table] = csv.DictWriter(file, fieldnames=list(values))
            self.writers[table].writeheader()
        self.writers[table].writerow(values)


def run_study(
    release: Release,
    history: FinancialHistory,
    output: Path,
    sample: dict[str, str],
    *,
    start: str = "2013-01-01",
    end: str = "2025-12-31",
    months: int = 24,
    seed: int = 20261214,
    cases: tuple[str, ...] = ("base",),
    trace: tuple[str, str] | None = None,
) -> dict:
    # 在固定数据发布批次上构建样本并汇总各持有期结果。发布统计和清单前复核研究代码与数据来源的一致性。
    if (
        not sample
        or set(sample) - set(history.symbols)
        or not cases
        or len(set(cases)) != len(cases)
        or set(cases) - set(CASES)
    ):
        raise ValueError("公司或交易情景无效")
    if months not in (6, 12, 24) or date.fromisoformat(start) >= date.fromisoformat(
        end
    ):
        raise ValueError("实验区间无效")
    days = calendar(release, end)
    if trace and (trace[0] not in sample or trace[1] not in days):
        raise ValueError("跟踪窗口不在样本或日历中")
    code_hash = _code_hash()
    source_hash = _hash(release.database.parent / "sources.json")
    if output.resolve().is_relative_to(release.database.parent):
        raise ValueError("实验目录不得位于已发布数据集内")
    output.mkdir(parents=True, exist_ok=False)
    counts: Counter[str] = Counter()
    cohorts = defaultdict(list)
    with ExitStack() as stack:
        tables = Tables(output, stack)
        con = stack.enter_context(release.verified_connection())
        for code, label in sorted(sample.items()):
            data = panel(release, con, history, code, days, start)
            counts["观察月末"] += sum(data.bars[i].member for i in data.ends)
            counts["可用扣非同比"] += sum(
                data.bars[i].member and s.adjusted_growth is not None
                for i, s in data.observations.items()
            )
            counts["可用近四季扣非"] += sum(
                data.bars[i].member and s.adjusted_ttm is not None
                for i, s in data.observations.items()
            )
            for t, s in data.observations.items():
                tables.put(
                    "signals",
                    {
                        "code": code,
                        "member": data.bars[t].member,
                        **asdict(s),
                        **data.groups[t],
                    },
                )
            for m, t in enumerate(data.ends[:-months]):
                if not data.bars[t].member:
                    continue
                day = days[t]
                last = days[data.ends[m + months]]
                for case in cases:
                    key = {"code": code, "start": day, "end": last, "case": case}
                    save = trace == (code, day)
                    try:
                        accounts = _window(code, data, m, months, case, save)
                    except ExcludedWindow as exc:
                        for name, partial in exc.partial.items():
                            context = {**key, "rule": name}
                            for order in partial.orders:
                                tables.put(
                                    "excluded_orders", {**context, **asdict(order)}
                                )
                            for balance in partial.balances:
                                tables.put(
                                    "excluded_balances", {**context, **asdict(balance)}
                                )
                        counts[case + "/" + str(exc)] += 1
                        tables.put(
                            "excluded", {**key, "rule": "all", "reason": str(exc)}
                        )
                        continue
                    counts[case + "/可比"] += 1
                    if "defend" not in accounts:
                        counts[case + "/防御初始不准入"] += 1
                        tables.put(
                            "excluded",
                            {
                                **key,
                                "rule": "defend",
                                "reason": "初始风险条件不允许开仓",
                            },
                        )
                    for name, a in accounts.items():
                        context = {**key, "rule": name}
                        tables.put(
                            "accounts",
                            {
                                **context,
                                "net": a.net,
                                "dd": a.drawdown,
                                "weight": a.weight,
                            },
                        )
                        for order in a.orders:
                            if order.reason:
                                counts[case + "/受阻订单/" + order.reason] += 1
                            tables.put("orders", {**context, **asdict(order)})
                        for balance in a.balances:
                            tables.put("balances", {**context, **asdict(balance)})
                        if name in BASE:
                            other = BASE[name]
                            cohorts[case + "/" + name + "-" + other].append(
                                _pair(
                                    code,
                                    day,
                                    last,
                                    label,
                                    data.groups[t],
                                    a,
                                    accounts[other],
                                )
                            )
    if code_hash != _code_hash() or source_hash != _hash(
        release.database.parent / "sources.json"
    ):
        raise ValueError("运行期间代码或输入清单变化，结果不发布")
    if not cohorts:
        raise ValueError("没有可比较的账户")
    summary = {k: describe(rows, months, seed) for k, rows in cohorts.items()}
    publish_source_json(output / "statistics.json", summary)
    metadata: dict[str, Any] = {
        "release": release.version,
        "source_sha256": release.digest,
        "source_manifest": source_hash,
        "dataset_id": history.batch["dataset_id"],
        "limitation": LIMITATION,
        "code": code_hash,
        "execution": "除权后开盘涨幅至少9.9%不买、跌幅至少9.9%不卖。分红和送转按除权除息日计入可用现金和持股。相近仓位组按事后日均仓位差不超过1个百分点筛选。",
        "last_complete_day": days[-1],
        "python": platform.python_version(),
        "numpy": np.__version__,
        "start": start,
        "end": end,
        "months": months,
        "seed": seed,
        "sample": sample,
        "trace": trace,
        "cases": {k: {"lag": CASES[k][0], "costs": asdict(CASES[k][1])} for k in cases},
        "counts": dict(counts),
        "capital": 100000,
        "baseline": BASE,
        "results": {p.name: _hash(p) for p in sorted(output.iterdir())},
    }
    publish_source_json(output / "manifest.json", metadata)
    return metadata


def main():
    # 共用命令入口处理持有研究的构建、查询和运行，各子命令在进入研究流程前校验各自参数。
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "query", "run"):
        task = sub.add_parser(name)
        task.add_argument("--database", type=Path, required=True)
        if name != "query":
            task.add_argument("--catalog", type=Path, required=True)
        if name == "query":
            task.add_argument("--symbol", required=True)
            task.add_argument("--as-of", type=date.fromisoformat, required=True)
            task.add_argument("--periods", type=int, default=4)
        if name == "run":
            task.add_argument("--output", type=Path, required=True)
            task.add_argument(
                "--sample", type=Path, help="公司代码到分组名称的 JSON 对象，默认全部"
            )
            task.add_argument("--start", default="2013-01-01")
            task.add_argument("--end", default="2025-12-31")
            task.add_argument("--months", choices=(6, 12, 24), type=int, default=24)
            task.add_argument("--stress", action="store_true")
            task.add_argument("--trace", nargs=2, metavar=("CODE", "DAY"))
    args = parser.parse_args()
    if args.command == "build":
        result = import_release(Release.open(args.catalog), args.database)
        print(json.dumps(result.value, ensure_ascii=False))
        return
    history = FinancialHistory(args.database)
    if args.command == "query":
        view = get_financials(history, args.symbol, args.as_of, periods=args.periods)
        print(
            json.dumps(
                {
                    "batch": history.batch,
                    "snapshot": asdict(view),
                    "risk": asdict(operating_risk(view)),
                },
                ensure_ascii=False,
                default=str,
            )
        )
        return
    sample = (
        json.loads(args.sample.read_bytes())
        if args.sample
        else dict.fromkeys(history.symbols, "全样本")
    )
    if not isinstance(sample, dict) or not all(
        isinstance(v, str) and v for v in sample.values()
    ):
        raise ValueError("样本格式不符")
    info = run_study(
        Release.open(args.catalog),
        history,
        args.output,
        sample,
        start=args.start,
        end=args.end,
        months=args.months,
        cases=tuple(CASES) if args.stress else ("base",),
        trace=tuple(args.trace) if args.trace else None,
    )
    print(json.dumps(info["counts"], ensure_ascii=False))


if __name__ == "__main__":
    main()
