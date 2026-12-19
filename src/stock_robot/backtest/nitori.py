"""使用已验收逐日库回放 Nitori 锁定版本。"""
from collections import defaultdict
from pathlib import Path

from stock_robot.analysis.nitori import MODEL, action, close_history
from stock_robot.backtest.daily import DailyBar, TradingCosts, simulate_single_stock
from stock_robot.backtest.daily_dataset import (
    HistoricalScorer,
    number,
    read_bars,
    read_json,
)


def replay(database: Path, code: str, start: str, end: str) -> dict:
    # 按日期回放策略信号与可用行情，并将可确认的派息和其他分派对齐到交易过程。
    if start < "2025-01-01" or start > end:
        raise ValueError("锁定版回测起点须在 2025 年及以后，且不得晚于终点")
    history = close_history(database, code, end)
    quotes = read_bars(database.parent, code)
    distributions = defaultdict(lambda: [0.0, 0.0])
    for event in read_json(database.parent / "dividends-by-issuer" / f"{code}.json"):
        day = str(event.get("除权除息日") or "")[:10]
        if start <= day <= end and event["方案进度"] == "实施分配":
            distributions[day][0] += (event.get("现金分红-现金分红比例") or 0) / 10
            distributions[day][1] += (event.get("送转股份-送转总比例") or 0) / 10
    bars = []
    for day, signal in history.items():
        if day < start:
            continue
        q = quotes.get(day, {})
        tradable = q.get("tradestatus") == "1" and (number(q.get("volume")) or 0) > 0
        dividend, bonus = distributions[day]
        bars.append(DailyBar(day, number(q.get("open")), number(q.get("close")), tradable,
                             signal.member, None, missing_quote=not q, dividend=dividend, bonus=bonus))
    scorer = None

    def decide(day: str, held: bool, recent_sale: bool) -> str | None:
        nonlocal scorer
        signal = history[day]
        outside = False
        if held and not signal.member and not signal.exit:
            if scorer is None:
                scorer = HistoricalScorer(database.parent, code)
            outside = scorer.score(day)["signal"] == "defend"
        return action(signal, held, recent_sale, outside)

    result = simulate_single_stock(code, bars, TradingCosts(), decision=decide)
    for row in result["curve"]:
        signal = history[row["day"]]
        row.update(q10=signal.q10, q25=signal.q25, entry=signal.enter, reentry=signal.reenter,
                   exit_on_model=signal.exit)
    return {"model": MODEL, "code": code, "start": start, "end": end, **result}
