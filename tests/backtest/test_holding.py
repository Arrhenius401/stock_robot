"""单股账户的现金、股份和时点以小型手算窗口验证。"""

import hashlib
import json
from dataclasses import replace

import pytest

from stock_robot.backtest.daily import DailyBar, TradingCosts
from stock_robot.backtest.holding import (
    RULES,
    Intent,
    Observation,
    Policy,
    replay_holding,
)
from stock_robot.backtest.holding_inputs import Panel, calendar
from stock_robot.backtest.holding_stats import paired
from stock_robot.backtest.holding_study import ExcludedWindow, _window
from stock_robot.data.storage.financial_history import Release

FREE = TradingCosts(0, 0, 0, 0, 0)


def bars():
    return [
        DailyBar(f"2025-02-{i:02d}", 10, 10, True, i == 1, None) for i in range(1, 8)
    ]


def policy(name):
    return next(p for p in RULES if p.name == name)


def test_first_fill_cash_dividend_bonus_and_one_add():
    b = bars()
    b[2] = replace(b[2], dividend=1, bonus=0.5, open=6, close=6)
    for i in range(3, len(b)):
        b[i] = replace(b[i], open=6, close=6)
    obs = {i: Observation(bar.day, 0 if i == 0 else 0.2) for i, bar in enumerate(b)}
    result = replay_holding("600900", b, obs, 0, 6, policy("dip"), costs=FREE)
    assert [(o.shares, o.held, o.cash) for o in result.orders] == [
        (3000, 3000, 70000),
        (3300, 7800, 53200),
    ]
    assert result.balances[-1].value == 100000 and result.net == 0
    assert result.orders[0].day == b[1].day
    # 未来观察不得决定当前订单。
    obs[4] = Observation(b[4].day, 0)
    assert result == replay_holding("600900", b, obs, 0, 6, policy("dip"), costs=FREE)


def test_negative_base_decrease_restore_and_exit():
    b = bars()
    obs = {
        0: Observation(b[0].day, 0),
        1: Observation(
            b[1].day, 0, pe=0.7, adjusted_ttm=1, declines=1, adjusted_state="亏损扩大"
        ),
        2: Observation(b[2].day, 0, pe=0.7),
        3: Observation(b[3].day, 0, pe=0.7, adjusted_state="扭亏"),
        4: Observation(b[4].day, 0, adjusted_ttm=-1),
    }
    result = replay_holding("600900", b, obs, 0, 6, policy("defend"), costs=FREE)
    assert [(o.held, o.cash) for o in result.orders] == [
        (3000, 70000),
        (1500, 85000),
        (3000, 70000),
        (0, 100000),
    ]
    assert [o.day for o in result.orders] == [b[i].day for i in (1, 2, 4, 5)]


def test_buy_units_lag_costs_and_missing_path():
    b = bars()
    obs = {0: Observation(b[0].day, 0)}
    result = replay_holding("688256", b, obs, 0, 6, policy("hold30"), lag=2)
    assert result.orders[0].shares == 2996 and result.orders[0].fees > 0
    assert result.balances[0].shares == 0 and result.net < 0
    with pytest.raises(ValueError, match="首笔未成"):
        replay_holding("688256", b, obs, 0, 6, policy("hold30"), capital=6000)
    b[2] = replace(b[2], tradable=False)
    obs[1] = Observation(b[1].day, 0.2)
    result = replay_holding("600900", b, obs, 0, 6, policy("dip"))
    assert result.orders[-1].shares == 0 and result.orders[-1].reason
    b[3] = replace(b[3], missing_quote=True)
    with pytest.raises(ValueError, match="缺行情"):
        replay_holding("600900", b, obs, 0, 6, policy("hold30"))


def test_custom_policy_rejects_wrong_signal_and_uses_only_observed_days():
    b = bars()
    rule = Policy(
        "试验", 0.3, lambda s: Intent.ADD if s.adjusted_growth else Intent.WAIT
    )
    obs = {
        0: Observation(b[0].day, 0),
        2: Observation(b[2].day, 0.2, adjusted_growth=0.1),
    }
    a = replay_holding("600900", b, obs, 0, 3, rule, costs=FREE)
    assert [r.shares for r in a.orders] == [3000, 2000]
    obs[2] = replace(obs[2], day=b[3].day)
    with pytest.raises(ValueError, match="错位"):
        replay_holding("600900", b, obs, 0, 3, rule)


def test_calendar_truncated_month_and_hash_mismatch(tmp_path):
    file = tmp_path / "daily" / "sh.000300.json"
    file.parent.mkdir()
    raw = json.dumps(
        {"rows": [["2025-11-28"], ["2025-12-15"], ["2025-12-31"], ["2026-01-05"]]}
    ).encode()
    file.write_bytes(raw)
    release = Release(
        tmp_path / "db",
        "version",
        "digest",
        {"daily/sh.000300.json": hashlib.sha256(raw).hexdigest()},
    )
    assert calendar(release, "2025-12-15") == ["2025-11-28"]
    assert calendar(release, "2026-01-05")[-1] == "2025-12-31"
    file.write_bytes(b"{}")
    with pytest.raises(ValueError, match="摘要"):
        calendar(release, "2025-12-31")


def test_statistics_keep_company_and_month_estimators_separate():
    rows = [
        {
            "code": c,
            "day": d,
            "net": net,
            "baseline": 0.0,
            "delta": net,
            "dd": 0.0,
            "weight": 0.3,
            "weight_delta": 0.0,
            "dd_delta": 0.0,
        }
        for c, d, net in (
            ("A", "2020-01", 0.4),
            ("A", "2020-02", 0.0),
            ("B", "2020-01", -0.2),
        )
    ]
    result = paired(rows, 24, 42)
    assert result["delta"] == 0 and result["month_delta"] == pytest.approx(0.05)
    assert (
        result["month_interval"] is None
        and result["companies"] == 2
        and result["deep"] == 1
    )
    assert result == paired(rows, 24, 42)


def test_incomplete_window_preserves_earlier_orders_without_valuing_gap():
    b = bars()
    p = Panel(b, {0: Observation(b[0].day, 0.2)}, {}, [0, 6])
    valid = _window("600900", p, 0, 1, "base", True)
    b[-1] = replace(b[-1], missing_quote=True, close=None)
    with pytest.raises(ExcludedWindow, match="缺行情") as failure:
        _window("600900", p, 0, 1, "base", True)
    for name, outcome in valid.items():
        early = failure.value.partial[name]
        assert early.orders == outcome.orders
        assert early.balances == outcome.balances[:-1]
    b[1] = replace(b[1], tradable=False)
    with pytest.raises(ExcludedWindow, match="首笔未成") as blocked:
        _window("600900", p, 0, 1, "base", True)
    assert blocked.value.partial["hold30"].orders[0].reason == "无法交易"
