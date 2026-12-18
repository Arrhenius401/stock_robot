"""单股买卖点的逐日执行契约，预期来自人工账户对账。"""
import sqlite3
from dataclasses import replace

import pandas as pd
import pytest

from stock_robot.backtest.daily import (
    DailyBar,
    ShareExchange,
    TradingCosts,
    simulate_single_stock,
)
from stock_robot.backtest.daily_dataset import load_model_samples, load_training
from stock_robot.backtest.daily_research import Parameters, score_values, signal_values
from stock_robot.data.schemas import AnalysisResult
from stock_robot.report.scoring import compute_score_summary


def bar(day, *, signal=None, member=True, opening: float | None = 10.0, close: float | None = 10.0, tradable=True):
    return DailyBar(f"2024-01-{day:02}", opening, close, tradable, member, signal)


def test_close_signal_next_open_and_full_exit_without_repeated_buy():
    result = simulate_single_stock("000001", [
        bar(2, signal="attack"), bar(3, signal="attack"),
        bar(4, signal="defend", opening=12, close=12), bar(5, opening=11.1, close=11.1),
    ], TradingCosts(0, 0, 0, 0, 0), initial_cash=10000)
    assert [(t["day"], t["side"], t["quantity"]) for t in result["trades"]] == [
        ("2024-01-03", "buy", 1000), ("2024-01-05", "sell", 1000)]
    assert result["metrics"]["net_return"] == pytest.approx(0.11)
    assert result["metrics"]["max_drawdown"] == pytest.approx(11100 / 12000 - 1)
    assert result["metrics"]["turnover"] == pytest.approx(1 + 11100 / 12000)


def test_suspension_renews_then_missing_signal_cancels_and_exit_remains_allowed():
    result = simulate_single_stock("000001", [
        bar(2, signal="attack"), bar(3, signal="attack", tradable=False),
        bar(4, signal=None, tradable=False), bar(5), bar(8, signal="attack"),
        bar(9, signal="defend"), bar(10, member=False),
    ], TradingCosts(0, 0, 0, 0, 0), initial_cash=10000)
    assert [t["day"] for t in result["trades"]] == ["2024-01-09", "2024-01-10"]
    assert any(e["event"] == "cancelled" for e in result["events"])
    blocked = simulate_single_stock("000001", [bar(2, signal="attack"), bar(3, member=False)],
                                    TradingCosts(0, 0, 0, 0, 0))
    assert not blocked["trades"]


def test_costs_lots_and_first_day_drawdown_include_initial_capital():
    result = simulate_single_stock("000001", [bar(2, signal="attack"), bar(3)],
                                    TradingCosts(0.0003, 5, 0.00001, 0.0005, 0.001), initial_cash=10000)
    trade = result["trades"][0]
    assert trade["quantity"] == 900
    assert trade["price"] == pytest.approx(10.01)
    assert trade["fees"] == pytest.approx(5 + 9009 * 0.00001)
    assert result["curve"][-1]["cash"] >= 0
    assert result["metrics"]["max_drawdown"] == pytest.approx((10000 - 9 - trade["fees"]) / 10000 - 1)
    small = simulate_single_stock("688001", [bar(2, signal="attack"), bar(3)],
                                 TradingCosts(0, 0, 0, 0, 0), initial_cash=1500)
    assert not small["trades"]


def test_gap_proxy_uses_previous_close_and_missing_quote_is_explicit():
    result = simulate_single_stock("000001", [
        bar(2, signal="attack"), bar(3, signal="attack", opening=11, close=11),
        bar(4, signal="defend", opening=11, close=11),
        replace(bar(5), open=None, close=None, tradable=False, missing_quote=True),
    ], TradingCosts(0, 0, 0, 0, 0), initial_cash=10000)
    assert result["trades"][0]["day"] == "2024-01-04"
    assert result["metrics"]["missing_quote_days"] == 1
    assert result["metrics"]["unresolved_shares"] == 900


def test_invalid_inputs_do_not_silently_produce_equity():
    with pytest.raises(ValueError):
        simulate_single_stock("000001", [bar(3), bar(2)], TradingCosts())
    with pytest.raises(ValueError):
        simulate_single_stock("000001", [bar(2)], TradingCosts(slippage=1))


@pytest.mark.parametrize("legacy", [True, False])
def test_training_uses_run_boundary_for_available_labels(tmp_path, legacy):
    path = tmp_path / "training.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE daily_model_eligibility(code TEXT,day TEXT,split TEXT,model_status TEXT,
              end_20 TEXT,end_40 TEXT,end_60 TEXT,return_20 REAL,return_40 REAL,return_60 REAL,
              can_open_position INTEGER,signal_close REAL,next_open REAL,missing_scores INTEGER,
              final REAL,signal TEXT,dividend_yield REAL);
            CREATE TABLE interface_financial_days(code TEXT,day TEXT,snapshot_id TEXT);
            CREATE TABLE financial_snapshot_timing(snapshot_id TEXT,has_unknown_update INTEGER,latest_update TEXT);
        """)
        db.executemany("""INSERT INTO daily_model_eligibility
            VALUES(?,?,?,?,?,?,?,0.1,0.2,0.3,1,10,10,0,5,'watch',0)""", [
            ("000001", "2023-09-01", "development", "eligible", "2023-10-01", "2023-11-01", "2023-12-31"),
            ("000002", "2023-09-01", "development", "overlaps_holdout", "2023-10-01", "2023-11-01", "2024-01-01"),
            ("000003", "2024-01-01", "holdout", "eligible", "2024-01-31", "2024-03-01", "2024-04-01"),
            ("000004", "2023-09-01", "development", "missing_label", "2023-10-01", None, None),
            ("000005", "2023-09-01", "development", "overlaps_holdout", "2023-10-01", "2023-11-01", "2024-01-01"),
        ])
        db.execute("UPDATE daily_model_eligibility SET missing_scores=1 WHERE code='000005'")
        if not legacy:
            db.execute("ALTER TABLE daily_model_eligibility DROP COLUMN split")
            db.execute("UPDATE daily_model_eligibility SET model_status='eligible' WHERE code='000002'")
    data, purged = load_training(path, boundary="2024-01-01")
    assert list(data["code"]) == ["000001"]
    assert purged == 1
    data, purged = load_training(path, boundary="2024-05-01")
    assert list(data["code"]) == ["000001", "000002", "000003"]
    assert purged == 0
    data = load_model_samples(path, start="2024-01-01", stop="2024-02-01")
    assert list(data["code"]) == ["000003"]
    data, _ = load_training(path, boundary="2024-01-01", horizons=(20,))
    assert list(data["code"]) == ["000001", "000002", "000004"]


def test_research_weighting_matches_report_rounding_and_keeps_signal_gate():
    frame = pd.DataFrame({"financial": [5.65, 9, 0, 8], "technical": [5.65, 8, 0, 8],
                          "valuation": [5.65, 7, 0, 8], "signal": ["watch", "watch", None, "watch"],
                          "pb_mrq": [1, 1, 1, -1]})
    weights = {"financial": 0.4, "technical": 0.3, "valuation": 0.3}
    expected = [compute_score_summary([
        AnalysisResult(dimension=key, status="ok", summary="", score=float(row[key]))
        for key in ("financial", "technical", "valuation")], weights=weights).final_score
        for row in frame.to_dict("records")]
    assert list(score_values(frame, (0.4, 0.3, 0.3))) == expected
    assert list(signal_values(frame, Parameters((0.4, 0.3, 0.3)))) == ["watch", "attack", "", "watch"]
    boundary = pd.DataFrame({"financial": [5.0], "technical": [4.0], "valuation": [5.35]})
    assert score_values(boundary, (0.3, 0.2, 0.25))[0] == 4.9


def test_prelisting_quotes_are_not_missing_but_held_delisted_quote_is():
    result = simulate_single_stock("000001", [
        replace(bar(2), open=None, close=None, tradable=False, missing_quote=True, outside_lifetime=True),
        bar(3, signal="attack"), bar(4),
        replace(bar(5), open=None, close=None, tradable=False, missing_quote=True, outside_lifetime=True),
    ], TradingCosts(0, 0, 0, 0, 0), initial_cash=10000)
    assert result["metrics"]["missing_quote_days"] == 1
    assert result["metrics"]["held_missing_quote_days"] == 1

def test_nitori_blocked_open_uses_latest_close_for_next_fill():
    from stock_robot.analysis.nitori import CloseDecision, action

    strong = CloseDecision(True, -0.2, -0.18, True, False, False)
    assert action(strong, held=False, recent_sale=True) is None
    bars = [DailyBar(f"2025-01-0{i}", 10, 10, i != 3, True, None) for i in (2, 3, 6)]
    result = simulate_single_stock("000001", bars, TradingCosts(),
                                   decision=lambda day, held, recent: action(strong, held, recent))
    assert [(t["day"], t["signal_day"]) for t in result["trades"]] == [("2025-01-06", "2025-01-03")]


def test_share_exchange_preserves_holdings_and_rechecks_signal():
    days = [bar(2, signal="attack"), bar(3, signal="defend"),
            bar(4, signal="defend", opening=None, close=None, tradable=False),
            bar(5, member=False, opening=None, close=None, tradable=False),
            bar(8, member=False, opening=None, close=None, tradable=False),
            bar(9, member=False, opening=None, close=None, tradable=False)]
    successor = [bar(8, member=False, opening=2.7, close=2.7),
                 bar(9, member=False, opening=2.8, close=2.8)]
    exchange = ShareExchange("601598", "2024-01-04", "2024-01-05", "2024-01-08", 38225, 10000)
    costs = TradingCosts(0, 0, 0, 0, 0)
    result = simulate_single_stock("600270", days, costs, initial_cash=10000,
                                   share_exchange=exchange, successor_bar={b.day: b for b in successor}.get,
                                   successor_signal=lambda day: "defend")
    assert [(t["day"], t["side"], t["quantity"]) for t in result["trades"]] == [
        ("2024-01-03", "buy", 1000), ("2024-01-09", "sell", 3822)]
    assert result["trades"][-1]["security_code"] == "601598"
    assert result["trades"][-1]["signal_day"] == "2024-01-08"
    assert result["curve"][2]["equity"] == 1
    assert result["curve"][3]["shares"] == 3822
    assert result["curve"][3]["equity"] == 1
    assert result["metrics"]["unresolved_shares"] == 0
    assert [e["event"] for e in result["events"]] == [
        "cancelled_share_exchange", "share_exchange", "successor_trade"]
    assert result["events"][1]["possible_additional_shares"] == 1

    def unavailable(day):
        pytest.fail(f"空仓不应读取继承证券行情 {day}")

    flat = simulate_single_stock("600270", [replace(b, signal=None) for b in days],
                                 costs, share_exchange=exchange, successor_bar=unavailable,
                                 successor_signal=lambda day: "attack")
    assert not flat["trades"] and not flat["events"]
    assert all(row["equity"] == 1 for row in flat["curve"])
