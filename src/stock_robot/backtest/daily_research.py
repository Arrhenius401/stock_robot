"""离线单股买卖点研究：基准、时间滚动校准、锁参后留出评估。

运行：.venv/Scripts/python -m stock_robot.backtest.daily_research --dataset <构建目录> --output <新目录> --holdout-start YYYY-MM-DD
"""
import argparse
import hashlib
import json
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import cache, partial
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd

from stock_robot.backtest.daily import (
    DailyBar,
    ShareExchange,
    TradingCosts,
    simulate_single_stock,
)
from stock_robot.backtest.daily_dataset import (
    RESEARCH_HORIZONS,
    HistoricalScorer,
    load_model_samples,
    load_samples,
    load_training,
    number,
    read_bars,
    read_json,
    stock_return_labels,
)
from stock_robot.report.signal import Signal

DIMENSIONS = ("financial", "technical", "valuation")


@dataclass(frozen=True)
class Parameters:
    weights: tuple[float, float, float] = (0.3, 0.2, 0.25)
    attack: float = 7
    watch: float = 4

    def signal(self, row: dict) -> Signal | None:
        if row.get("signal") is None or bool(pd.isna(row.get("signal"))):
            return None
        if self == Parameters():
            return cast(Signal, row["signal"])
        pairs = [(number(row.get(k)), w) for k, w in zip(DIMENSIONS, self.weights, strict=True)]
        valid = [(v, w) for v, w in pairs if v is not None and np.isfinite(v) and w > 0]
        if not valid:
            return None
        score = round(sum(v * w for v, w in valid) / sum(w for _, w in valid), 1)
        negative_pb = number(row.get("pb_mrq"))
        if score >= self.attack and not (negative_pb is not None and negative_pb < 0):
            return "attack"
        return "watch" if score >= self.watch else "defend"


def score_values(frame: pd.DataFrame, weights: tuple[float, float, float]) -> np.ndarray:
    """与报告一致的有效权重归一及 Python 一位小数舍入。"""
    numerator = np.zeros(len(frame))
    denominator = np.zeros(len(frame))
    for key, weight in zip(DIMENSIONS, weights, strict=True):
        values = frame[key].to_numpy(dtype=float)
        valid = np.isfinite(values)
        numerator += np.where(valid, values * weight, 0)
        denominator += valid * weight
    raw = np.divide(numerator, denominator, out=np.full(len(frame), np.nan), where=denominator > 0)
    scores = np.round(raw, 1)
    ties = np.isfinite(raw) & np.isclose(np.mod(raw * 10, 1), 0.5, atol=1e-11, rtol=0)
    # NumPy 的算术可能在最后一位与 Python 浮点不同；临界值必须连乘加一起按报告重算。
    tied_rows = frame.loc[ties, list(DIMENSIONS)].itertuples(index=False, name=None)
    fixed = []
    for row in tied_rows:
        valid = [(float(v), w) for v, w in zip(row, weights, strict=True) if pd.notna(v) and w > 0]
        fixed.append(round(sum(v*w for v, w in valid) / sum(w for _, w in valid), 1))
    scores[ties] = fixed
    return scores


def signal_values(frame: pd.DataFrame, params: Parameters) -> np.ndarray:
    if params == Parameters():
        return frame["signal"].fillna("").to_numpy()
    scores = score_values(frame, params.weights)
    negative_pb = frame["pb_mrq"].to_numpy(dtype=float) < 0
    values = np.where((scores >= params.attack) & ~negative_pb, "attack",
                      np.where(scores >= params.watch, "watch", "defend"))
    values[frame["signal"].isna().to_numpy() | ~np.isfinite(scores)] = ""
    return values


def fit_parameters(frame: pd.DataFrame, *, weights_enabled: bool) -> tuple[Parameters, pd.DataFrame]:
    """同时优化买入后收益和卖出后避损，所有候选仅使用训练期标签。"""
    base = Parameters()
    grid = [base.weights]
    if weights_enabled:
        grid += [(a / 10, b / 10, (10-a-b) / 10) for a in range(11) for b in range(11-a)]
    targets = frame[["return_20", "return_40", "return_60"]].mean(axis=1).to_numpy()
    days, day_index = np.unique(frame["day"].to_numpy(), return_inverse=True)
    negative_pb = frame["pb_mrq"].to_numpy(dtype=float) < 0
    records = []
    for weights in grid:
        scores = score_values(frame, weights)
        for attack in (6.0, 6.5, 7.0, 7.5, 8.0):
            buy = (scores >= attack) & ~negative_pb
            for watch in (3.0, 3.5, 4.0, 4.5, 5.0):
                sell = scores < watch
                counts = [int(mask.sum()) for mask in (buy, sell)]
                coverage = [int(np.unique(day_index[mask]).size) for mask in (buy, sell)]
                eligible = min(counts) >= 1000 and min(coverage) >= 60
                means = []
                for mask in (buy, sell):
                    n = np.bincount(day_index[mask], minlength=len(days))
                    total = np.bincount(day_index[mask], weights=targets[mask], minlength=len(days))
                    means.append(float(np.mean(total[n > 0] / n[n > 0])) if np.any(n > 0) else None)
                objective = (means[0] - means[1]) / 2 if eligible else None
                normalized = np.array(weights) / sum(weights)
                distance = float(np.abs(normalized - np.array(base.weights) / sum(base.weights)).sum()
                                 + abs(attack-base.attack) + abs(watch-base.watch))
                records.append({"financial_weight": weights[0], "technical_weight": weights[1],
                                "valuation_weight": weights[2], "attack": attack, "watch": watch,
                                "buy_count": counts[0], "sell_count": counts[1], "buy_days": coverage[0],
                                "sell_days": coverage[1], "buy_return": means[0], "sell_return": means[1],
                                "objective": objective, "eligible": eligible, "distance": distance})
    table = pd.DataFrame(records)
    valid = table.loc[table["eligible"]].sort_values(
        ["objective", "distance", "financial_weight", "technical_weight", "valuation_weight", "attack", "watch"],
        ascending=[False, True, True, True, True, True, True])
    if valid.empty:
        raise ValueError("训练期买卖两类样本覆盖不足，不能选择参数")
    best = valid.iloc[0]
    return Parameters((float(best["financial_weight"]), float(best["technical_weight"]), float(best["valuation_weight"])),
                      float(best["attack"]), float(best["watch"])), table


def label_metrics(frame: pd.DataFrame, params: Parameters) -> dict:
    signals = signal_values(frame, params)
    result = {}
    for level in ("attack", "watch", "defend"):
        selected = frame.loc[signals == level]
        result[level] = {"count": len(selected), **{
            f"mean_return_{h}": float(selected[f"return_{h}"].mean()) if len(selected) else None
            for h in (20, 40, 60)}}
    return result


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_share_exchanges(path: Path) -> dict[str, ShareExchange]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='corporate_actions'").fetchone():
            return {}
        return {old: ShareExchange(new, suspended, issued, tradable, numerator, denominator)
                for old, new, suspended, issued, tradable, numerator, denominator in db.execute(
                    """SELECT old_code,new_code,suspended_from,issued_day,tradable_from,numerator,denominator
                       FROM corporate_actions""")}


def historical_bar(scorer: HistoricalScorer, day: str, member: bool, signal: Signal | None) -> DailyBar:
    outside_lifetime = bool((scorer.listed and day < scorer.listed) or (scorer.delisted and day > scorer.delisted))
    return bar_from_quote(scorer.quotes.get(day), day, member, signal, outside_lifetime)


def bar_from_quote(quote: dict | None, day: str, member: bool, signal: Signal | None,
                   outside_lifetime: bool = False) -> DailyBar:
    opening = number(quote.get("open")) if quote else None
    close = number(quote.get("close")) if quote else None
    trading = bool(quote and quote.get("tradestatus") == "1")
    tradable = trading and (number(quote.get("volume")) or 0) > 0 if quote else False
    missing = quote is None or (trading and (not opening or not close))
    return DailyBar(day, opening if opening and opening > 0 else None,
                    close if close and close > 0 else None, tradable, member, signal, missing, outside_lifetime)


class ResearchRun:
    def __init__(self, root: Path, output: Path, *, holdout_start: str, resume: bool = False):
        # 先验证研究数据库与清单的对应关系，再初始化结果库。恢复运行时兼容旧结果库结构。
        self.root, self.output = root, output
        self.database = root / "hs300-daily-interface-candidates.sqlite"
        self.manifest = read_json(root / "manifest.json")
        actual = sha256(self.database)
        accepted = self.manifest["database_sha256"]
        if actual != accepted and not any(
            Path(entry["to"]).resolve() == root and (entry["database_sha256"] or "").casefold() == actual
            for relocation in (root.parent.parent).glob("relocation-*.json")
            for entry in read_json(relocation)
        ):
            raise ValueError("数据库散列与快照清单不一致")
        self.share_exchanges = load_share_exchanges(self.database.resolve())
        output.mkdir(parents=True, exist_ok=resume)
        if resume:
            original = read_json(output / "run.json")
            if original["database_sha256"] != actual or original.get("holdout_start", "2025-01-01") != holdout_start:
                raise ValueError("恢复运行的数据源或留出起点与原运行不一致")
        self.db = sqlite3.connect(output / "research.sqlite")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS supplemental_scores(code TEXT,day TEXT,payload TEXT,PRIMARY KEY(code,day));
            CREATE TABLE IF NOT EXISTS equity(phase TEXT,model TEXT,code TEXT,day TEXT,equity REAL,cash REAL,shares INTEGER,
              signal TEXT,member INTEGER,missing_quote INTEGER,pending TEXT,PRIMARY KEY(phase,model,code,day));
            CREATE TABLE IF NOT EXISTS trades(phase TEXT,model TEXT,code TEXT,day TEXT,signal_day TEXT,side TEXT,
              price REAL,quantity INTEGER,notional REAL,fees REAL,security_code TEXT);
            CREATE TABLE IF NOT EXISTS events(phase TEXT,model TEXT,code TEXT,payload TEXT);
        """)
        if not any(column[1] == "security_code" for column in self.db.execute("PRAGMA table_info(trades)")):
            self.db.execute("ALTER TABLE trades ADD COLUMN security_code TEXT")
            self.db.execute("UPDATE trades SET security_code=code")
        benchmark = read_json(root / "daily/sh.000300.json")
        self.benchmark = {r[0]: dict(zip(benchmark["fields"], r, strict=True)) for r in benchmark["rows"]}
        self.calendar = sorted(self.benchmark)
        self.costs = TradingCosts()
        write_json(output / ("resumed-run.json" if resume else "run.json"), {"created_at": datetime.now().astimezone().isoformat(),
                   "database": str(self.database), "database_sha256": actual,
                   "holdout_start": holdout_start, "horizons": RESEARCH_HORIZONS,
                   "source_manifest_sha256": sha256(root / "sources.json"),
                   "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                   "research_sources": {p.name: sha256(p) for p in Path(__file__).parent.glob("daily*.py")},
                   "costs": asdict(self.costs), "initial_cash_per_symbol": 1000000,
                   "accounting": "独立单股全买全卖，扣费用不复权价格回报，纳入已核验换股，不含分红送转",
                   "label_basis": "stock_price_return", "training_objective": "买入组标签均值减卖出组标签均值的一半，20/40/60日等权、组内按日等权",
                   "minimum_signal_rows": 1000, "minimum_signal_days": 60,
                   "execution_proxy": "相对前一有效收盘涨8%禁买、跌8%禁卖；非盘口验证"})

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def replay(self, phase: str, name: str, start: str, end: str,
               schedule: Callable[[str], Parameters], *, strict: bool = False) -> dict:
        # 按指定阶段和策略重算逐股交易及净值，清理该组合的旧结果后再保存本次统计。
        for table in ("equity", "trades", "events"):
            self.db.execute(f"DELETE FROM {table} WHERE phase=? AND model=?", (phase, name))
        self.db.commit()
        frame = load_samples(self.database, end=end)
        frame = frame.loc[frame["day"] >= start]
        dates = [d for d in self.calendar if start <= d <= end]
        summaries, years = [], []
        parity = []
        @cache
        def successor_quotes(symbol: str) -> dict:
            try:
                return read_bars(self.root, symbol)
            except FileNotFoundError:
                return {}

        @cache
        def successor_scorer(symbol: str) -> HistoricalScorer | None:
            try:
                return HistoricalScorer(self.root, symbol)
            except FileNotFoundError:
                return None

        for index, (code, group) in enumerate(frame.groupby("code", sort=True)):
            code = str(code)
            scorer = HistoricalScorer(self.root, code)
            rows = {r["day"]: r for r in group.to_dict("records")}
            # 每标的按时间分散抽取，不查看未来标签；基准运行先验证复算口径。
            if phase == "baseline":
                scored = group.loc[group["signal"].notna()]
                for position in sorted({0, len(scored)//2, len(scored)-1}) if len(scored) else []:
                    expected = scored.iloc[position]
                    actual = scorer.score(expected["day"])
                    for key in (*DIMENSIONS, "final", "signal"):
                        a, b = actual.get(key), expected[key]
                        if (a is None and pd.isna(b)) or a == b:
                            continue
                        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and abs(a-b) < 1e-9:
                            continue
                        raise ValueError(f"评分对账不一致 {code} {expected['day']} {key}: {a} != {b}")
                    parity.append({"code": code, "day": expected["day"], "matched": True})
            def supplemental(symbol: str, source: HistoricalScorer, day: str) -> Signal | None:
                stored = self.db.execute("SELECT payload FROM supplemental_scores WHERE code=? AND day=?", (symbol, day)).fetchone()
                if stored:
                    row = json.loads(stored[0])
                else:
                    row = source.score(day)
                    self.db.execute("INSERT INTO supplemental_scores VALUES(?,?,?)", (symbol, day, json.dumps(row, ensure_ascii=False)))
                return None if strict and not row["strict"] else schedule(day).signal(row)

            bars = []
            for day in dates:
                row = rows.get(day, {})
                signal = schedule(day).signal(row)
                if strict and (pd.isna(row.get("latest_update")) or row.get("has_unknown_update") != 0
                               or str(row["latest_update"]) >= day):
                    signal = None
                bars.append(historical_bar(scorer, day, bool(row.get("can_open_position", False)), signal))
            exchange = self.share_exchanges.get(code)

            def successor_signal(symbol: str, day: str) -> Signal | None:
                source = successor_scorer(symbol)
                return supplemental(symbol, source, day) if source else None

            result = simulate_single_stock(
                code, bars, self.costs, outside_signal=partial(supplemental, code, scorer),
                share_exchange=exchange,
                successor_bar=(lambda day, symbol=exchange.successor:
                               bar_from_quote(successor_quotes(symbol).get(day), day, False, None))
                if exchange else None,
                successor_signal=partial(successor_signal, exchange.successor) if exchange else None,
            )
            summaries.append({"code": code, **result["metrics"]})
            self.db.executemany("INSERT INTO equity VALUES(?,?,?,?,?,?,?,?,?,?,?)", [
                (phase, name, code, r["day"], r["equity"], r["cash"], r["shares"], r["signal"],
                 int(r["member"]), int(r["missing_quote"]), r["pending"]) for r in result["curve"]])
            self.db.executemany("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,?)", [
                (phase, name, code, r["day"], r["signal_day"], r["side"], r["price"], r["quantity"],
                 r["notional"], r["fees"], r.get("security_code", code)) for r in result["trades"]])
            self.db.executemany("INSERT INTO events VALUES(?,?,?,?)", [
                (phase, name, code, json.dumps(r, ensure_ascii=False)) for r in result["events"]])
            prior = 1.0
            for year in sorted({r["day"][:4] for r in result["curve"]}):
                series = [r["equity"] for r in result["curve"] if r["day"].startswith(year)]
                peak, mdd = prior, 0.0
                for value in series:
                    peak = max(peak, value)
                    mdd = min(mdd, value / peak - 1)
                years.append({"code": code, "year": year, "net_return": series[-1] / prior - 1, "max_drawdown": mdd})
                prior = series[-1]
            self.db.commit()
            if index % 25 == 0:
                print(f"{phase}/{name}: {index+1}/{frame['code'].nunique()} 标的完成", flush=True)
        table = pd.DataFrame(summaries)
        annual = pd.DataFrame(years)
        table.to_csv(self.output / f"{phase}-{name}-stocks.csv", index=False)
        annual.to_csv(self.output / f"{phase}-{name}-years.csv", index=False)
        active = table.loc[table["trade_count"] > 0]
        result_summary = {"symbols": len(table), "traded_symbols": len(active),
                          "all_symbols_mean": table.drop(columns="code").mean().to_dict(),
                          "traded_symbols_mean": active.drop(columns="code").mean().to_dict() if len(active) else {},
                          "traded_symbols_median": active.drop(columns="code").median().to_dict() if len(active) else {},
                          "annual_independent_mean": cast(pd.DataFrame, annual.groupby("year")[["net_return", "max_drawdown"]].mean()).to_dict("index"),
                          "benchmark_return": float(self.benchmark[dates[-1]]["close"]) / float(self.benchmark[dates[0]]["close"]) - 1}
        write_json(self.output / f"{phase}-{name}.json", result_summary)
        if parity:
            write_json(self.output / "baseline-score-parity.json", parity)
        return result_summary


def run_research(
    root: Path, output: Path, *, holdout_start: str, baseline_only: bool = False, resume: bool = False,
) -> None:
    # 以留出期起始日期划分开发范围和验证范围，恢复运行时按已有锁定记录继续。
    boundary = date.fromisoformat(holdout_start)
    holdout_end = read_json(root / "manifest.json")["settings"]["end"]
    if boundary.isoformat() != holdout_start or not "2018-01-01" < holdout_start <= holdout_end:
        raise ValueError(f"留出起点须为 2018-01-01 之后至 {holdout_end} 之间的 YYYY-MM-DD 日期")
    development_end = (boundary - timedelta(days=1)).isoformat()
    if resume and (output / "holdout-lock.json").exists():
        raise ValueError("已进入留出评估的运行不能重新拟合参数；请保留锁定结果")
    run = ResearchRun(root, output, holdout_start=holdout_start, resume=resume)
    try:
        run.replay("baseline", "old", "2018-01-01", development_end, lambda _: Parameters())
        if baseline_only:
            return
        folds, schedules = [], {"thresholds": {}, "weights": {}}
        for year in range(2019, int(development_end[:4]) + 1):
            fold_start = f"{year}-01-01"
            fold_stop = min(f"{year+1}-01-01", holdout_start)
            train, purged = load_training(run.database, boundary=fold_start)
            train = stock_return_labels(train, root)
            print(f"训练 {year}: {len(train)} 条，清除跨折标签 {purged} 条", flush=True)
            fold = {"validation_year": year, "train_rows": len(train), "purged": purged, "models": {}}
            validation = load_model_samples(run.database, start=fold_start, stop=fold_stop, labels_before=holdout_start)
            validation = stock_return_labels(validation, root)
            fold["old_labels"] = label_metrics(validation, Parameters())
            for name, schedule in schedules.items():
                params, candidates = fit_parameters(train, weights_enabled=name == "weights")
                schedule[str(year)] = params
                candidates.to_csv(output / f"fold-{year}-{name}-candidates.csv", index=False)
                fold["models"][name] = {"parameters": asdict(params), "validation_labels": label_metrics(validation, params)}
            folds.append(fold)
            write_json(output / "rolling-folds.json", folds)
        if folds:
            run.replay("rolling", "old", "2019-01-01", development_end, lambda _: Parameters())
            for name, schedule in schedules.items():
                run.replay("rolling", name, "2019-01-01", development_end, lambda day, s=schedule: s[day[:4]])
        # 两组均在开发期拟合并锁定，不按留出结果选模型。
        train, purged = load_training(run.database, boundary=holdout_start)
        train = stock_return_labels(train, root)
        locked = {"label_basis": "stock_price_return", "training_rows": len(train), "purged": purged, "holdout_start": holdout_start, "horizons": RESEARCH_HORIZONS, "models": {}}
        parameters = {}
        for name in schedules:
            params, candidates = fit_parameters(train, weights_enabled=name == "weights")
            parameters[name] = params
            locked["models"][name] = asdict(params)
            candidates.to_csv(output / f"locked-{name}-candidates.csv", index=False)
        write_json(output / "locked-parameters.json", locked)
        lock_sha = sha256(output / "locked-parameters.json")
        write_json(output / "holdout-lock.json", {"lock_sha256": lock_sha,
                   "locked_at": datetime.now().astimezone().isoformat(), "production_parameters_changed": False})
        print(f"参数已锁定 {lock_sha}，开始留出评估", flush=True)
        holdout_stop = (date.fromisoformat(holdout_end) + timedelta(days=1)).isoformat()
        holdout = load_model_samples(run.database, start=holdout_start, stop=holdout_stop)
        holdout = stock_return_labels(holdout, root)
        comparison = {}
        for name, params in {"old": Parameters(), **parameters}.items():
            comparison[name] = {"labels": label_metrics(holdout, params),
                                "strict_labels": label_metrics(holdout.loc[holdout["point_in_time_status"] == "eligible"], params)}
            run.replay("holdout", name, holdout_start, holdout_end, lambda _, p=params: p)
            run.replay("strict-holdout", name, holdout_start, holdout_end, lambda _, p=params: p, strict=True)
        comparison["financial_version_coverage"] = {
            "development": train["point_in_time_status"].value_counts().to_dict(),
            "holdout": holdout["point_in_time_status"].value_counts().to_dict(),
            "limitation": "严格版本过滤改变信号覆盖，不能恢复未知历史财务值或识别修订数值的因果影响"}
        write_json(output / "holdout-comparison.json", comparison)
        if sha256(output / "locked-parameters.json") != lock_sha:
            raise ValueError("留出评估期间参数锁发生变化")
    finally:
        run.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="单股买卖点模型离线研究")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="必须为不存在的新目录")
    parser.add_argument("--holdout-start", required=True, help="留出集首个观察日，YYYY-MM-DD")
    parser.add_argument("--baseline-only", action="store_true")
    parser.add_argument("--resume", action="store_true", help="复用留出评估前的补算缓存，重新执行研究")
    args = parser.parse_args()
    run_research(args.dataset.resolve(), args.output.resolve(), holdout_start=args.holdout_start,
                 baseline_only=args.baseline_only, resume=args.resume)


if __name__ == "__main__":
    main()
