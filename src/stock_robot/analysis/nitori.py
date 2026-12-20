"""Nitori 锁定树模型与逐日决策，报告与回测共用。"""
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pandas as pd

from stock_robot.core.paths import model_dir

MODEL = "nitori-twin-250-v1"
TITLE = "Nitori Twin 250 v1"


@lru_cache(maxsize=1)
def _models() -> tuple[dict, ...]:
    root = model_dir() / "nitori/twin-250/v1"
    hashes = json.loads((root / "manifest.json").read_bytes())["artifacts_sha256"]
    models = []
    for name in ("model-250-q0.10.json", "model-250-q0.25.json"):
        content = (root / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != hashes[name]:
            raise ValueError(f"锁定权重校验失败：{name}")
        models.append(json.loads(content))
    return tuple(models)


def _predict(model: dict, features: dict) -> float:
    values = [features[key] for key in model["features"]]
    result = model["initial"]
    for tree in model["trees"]:
        node = tree[0]
        while "value" not in node:
            value = values[node["feature_idx"]]
            missing = value is None or math.isnan(value)
            left = node["missing_go_to_left"] if missing else value <= node["num_threshold"]
            node = tree[node["left"] if left else node["right"]]
        result += node["value"]
    return result


@dataclass(frozen=True)
class CloseDecision:
    member: bool
    q10: float | None
    q25: float | None
    enter: bool
    reenter: bool
    exit: bool


def close_history(database: Path, code: str, end: str) -> dict[str, CloseDecision]:
    """只读收盘可知字段，交易日计时包含停牌日。"""
    first, second = _models()
    boundary = first["training_through"]
    if end <= boundary:
        raise ValueError("请求日期早于锁定权重的可用日期")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = {row["day"]: dict(row) for row in conn.execute("""
            SELECT day,can_open_position,signal,financial,technical,valuation,
                   pe_ttm,pb_mrq,dividend_yield FROM daily_model_eligibility
            WHERE code=? AND day>? AND day<=? ORDER BY day
        """, (code, boundary, end))}
        latest = conn.execute("SELECT MAX(day) FROM daily_samples").fetchone()[0]
    if not rows or not latest or end > latest:
        raise ValueError("逐日库未覆盖请求的股票或日期")
    raw = json.loads((database.parent / "daily/sh.000300.json").read_bytes())
    close = pd.DataFrame(raw["rows"], columns=raw["fields"]).set_index("date")["close"].astype(float)
    if not close.index.is_unique or not close.index.is_monotonic_increasing or end > str(close.index[-1]):
        raise ValueError("沪深 300 日线覆盖不足或日期异常")
    returns = close.pct_change(60)
    volatility = close.pct_change().rolling(20).std()
    history = {}
    last_positive = None
    for i, day in enumerate(close.loc[:end].index):
        if day <= boundary:
            continue
        row = rows.get(day, {})
        member = bool(row.get("can_open_position"))
        q10 = q25 = None
        enter = renew = weak = False
        if member and row.get("signal") is not None:
            row.update(market_return_60=returns[day], market_volatility_20=volatility[day])
            if not all(math.isfinite(row[k]) for k in ("market_return_60", "market_volatility_20")):
                raise ValueError("指数历史不足 60 个交易日")
            q10, q25 = _predict(first, row), _predict(second, row)
            enter, renew = q10 >= first["upper"], q25 >= second["upper"]
            weak = q25 <= second["lower"]
        if enter or renew:
            last_positive = i
        expired = last_positive is not None and i - last_positive >= 10
        history[day] = CloseDecision(member, q10, q25, enter, enter and renew, weak or expired)
    return history


def action(decision: CloseDecision, held: bool, recent_sale: bool, outside_defend: bool = False) -> str | None:
    if held:
        return "sell" if decision.exit or outside_defend else None
    return "buy" if (decision.reenter if recent_sale else decision.enter) else None


def report_signal(database: str, code: str, day: str) -> tuple[dict | None, str]:
    # 读取指定日期之前的回测信号，分别给出空仓、持仓和近期退出状态下的动作。
    if not database or not day:
        return None, f"{TITLE} 缺少逐日库路径或收盘日期"
    try:
        path = Path(database)
        decision = close_history(path, code, day).get(day)
        if decision is None:
            return None, f"{TITLE} 缺少 {day} 收盘数据"
        outside_defend = False
        if not decision.member and not decision.exit:
            from stock_robot.backtest.daily_dataset import HistoricalScorer

            outside_defend = HistoricalScorer(path.parent, code).score(day)["signal"] == "defend"
    except (OSError, sqlite3.Error, ValueError, KeyError) as error:
        return None, f"{TITLE} 数据不可用：{error}"
    flat = "尝试买入" if action(decision, False, False) else "等待"
    held = "尝试卖出" if action(decision, True, False, outside_defend) else "继续持有"
    recent = "可再次买入" if action(decision, False, True) else "等待"
    scores = (f"第10分位 {decision.q10:.2%}，第25分位 {decision.q25:.2%}。"
              if decision.q10 is not None and decision.q25 is not None else "当日无双分位预测。")
    return {"level": "attack" if decision.enter else "defend" if held == "尝试卖出" else "watch",
            "label": f"{TITLE} · 空仓{flat}，持仓{held}",
            "basis": f"{day} 收盘。{scores}距上次卖出不足10个交易日：{recent}。次日开盘尝试成交。"}, ""
