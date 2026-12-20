"""三市场事实报告的除息核对、覆盖口径、月末回放与失败隔离。"""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic
from unittest.mock import Mock

import pytest

from stock_robot.analysis.deep_holding import cash_sum, segment, windows
from stock_robot.data.collection_state import make_record
from stock_robot.data.providers import deep_distributions as dist
from stock_robot.data.providers import deep_facts
from stock_robot.data.providers import deep_holding as source
from stock_robot.data.providers.deep_facts import Facts, Period, identify
from stock_robot.data.providers.deep_holding import Holding, Month, month
from stock_robot.report.deep_facts import build_facts
from stock_robot.report.deep_holding import holding_rows

DAY = date(2026, 1, 15)
END = month(DAY) - 1
NOW = datetime(2026, 1, 16, tzinfo=UTC)


def sample() -> Facts:
    return Facts(
        security=identify("AAPL"),
        day=DAY,
        cutoff=DAY,
        fetched=NOW,
        close=Decimal(100),
        periods=[
            Period(
                start=date(2025, 1, 1),
                end=date(2025, 12, 31),
                kind="全年",
                currency="USD",
                basis="US GAAP",
                filed=date(2026, 1, 10),
                reference="10-K abc",
                cash=Decimal(100),
                profit=Decimal(10),
            )
        ],
    )


def history() -> Holding:
    months = {}
    for k in range(END - 90, END + 1):
        y, m = divmod(k - 1, 12)
        months[k] = Month(day=date(y, m + 1, 28), close=100, cash=0, index=100)
    return Holding(
        symbol="AAPL",
        market="US",
        day=DAY,
        close=100,
        months=months,
        conflicts=[],
        splits=[],
        receipts={},
        record=make_record("示例", "complete", collected_at=NOW),
    )


def test_ex_date_cash_retained_and_recovery_from_purchase():
    h = history()
    start = END - 24
    h.months[start].cash = 25
    h.months[start + 1].close = 78
    h.months[start + 1].cash = 2
    h.months[start + 2].close = 98
    h.months[start + 3].close = 123
    h.months[start + 4].close = 98
    h.splits = [h.months[start + 3].day]
    win = segment(h, start, 24)
    assert win and win.income == 2 and win.net == 2
    assert win.drawdown == 20 and win.underwater and win.recovered == 2
    h.months[start + 2].close = 97
    late = segment(h, start, 2)
    assert late and late.underwater and late.recovered is None


def test_same_start_dates_no_backfill_or_future_market():
    h = history()
    start = END - 71
    h.months[start - 6].index = 90
    h.months[start + 1].index = 200
    series = windows(h)
    assert all(len(x) == 48 for x in series.values())
    assert series[24][0].market == "上涨"
    assert series[24][0].start == str(h.months[start].day)
    h.months[END].close = None
    assert all(len(x) == 47 for x in windows(h).values())
    h.months[END - 24].cash = None
    assert cash_sum(h, END - 24) is None
    series = windows(h)
    assert len(series[24]) == 23
    assert [w.start for w in series[6]] == [w.start for w in series[24]]
    assert series[24][0].start == str(h.months[start].day)


def test_snapshot_refuses_other_symbol_and_preserves_valid_zero():
    f = sample()
    h = history()
    f.holding = h
    md = build_facts(f)
    assert "三年未见现金派息" in md and "月末未跌破本金" in md
    assert md == build_facts(Facts.model_validate_json(f.model_dump_json()))
    h.months[END].cash = None
    assert "三年未见现金派息" not in build_facts(f)
    h.symbol = "MSFT"
    assert "持有期未核实" in build_facts(f)


def test_all_cash_dividends_and_declining_price():
    f = sample()
    f.holding = h = history()
    for k in (END, END - 12, END - 24):
        h.months[k].cash = 2
    h.months[END].close = 80
    rows = {}
    holding_rows(f, rows)
    assert "连续三年" in rows[30][0] and "股价下跌推高" in rows[32][0]
    assert "-18.00%" in rows[33][0]


def test_mismatched_adjustment_and_missing_event_only_break_that_period():
    prev = DAY - timedelta(days=1)
    prices = {prev: (100.0, 98.0, True), DAY: (98.0, 98.0, True)}
    assert not source._reconcile(prices, {DAY: 2.0}, set())
    assert source._reconcile(prices, {DAY: 1.0}, set()) == {DAY}
    assert source._reconcile(prices, {}, set()) == {DAY}
    assert source._reconcile(
        {prev: (100.0, 100.0, True), DAY: (10.0, 10.0, True)}, {}, {DAY}
    ) == {DAY}


def test_daily_currency_timestamp_identity_and_split_boundary():
    t = NOW.timestamp() - 3600
    raw = {
        "meta": {
            "symbol": "AAPL",
            "instrumentType": "EQUITY",
            "currency": "USD",
            "exchangeTimezoneName": "America/New_York",
            "dataGranularity": "1d",
        },
        "timestamp": [t],
        "indicators": {
            "quote": [{"close": [100], "volume": [5]}],
            "adjclose": [{"adjclose": [98]}],
        },
    }
    assert source._daily(raw, "AAPL", "US", DAY, False)[DAY] == (100, 98, True)
    with pytest.raises(ValueError):
        source._daily(raw, "MSFT", "US", DAY, False)
    raw["meta"]["currency"] = "HKD"
    with pytest.raises(ValueError):
        source._daily(raw, "AAPL", "US", DAY, False)
    with pytest.raises(ValueError):
        source._events({"events": {"splits": {"x": {"date": t + 86400}}}}, "US", DAY)
    with pytest.raises(ValueError):
        source._events(
            {
                "events": {
                    "dividends": {"x": {"date": t, "amount": 2, "currency": "JPY"}}
                }
            },
            "US",
            DAY,
        )


def test_zero_volume_hk_only_replaced_when_neighbours_and_volume_match(monkeypatch):
    dates = [DAY + timedelta(days=i) for i in (-1, 0, 1)]
    prices = {d: (100.0, 99.0, d != DAY) for d in dates}
    rows = [[str(d), 100, 99 if d == DAY else 100, 100, 99, 1] for d in dates]
    monkeypatch.setattr(source, "tencent_history", lambda *a: rows)
    assert source._confirm_hk("00700", prices, [DAY], {}) == {DAY: 99}
    rows[2][2] = 150
    assert not source._confirm_hk("00700", prices, [DAY], {})


def test_sec_same_accession_cash_and_capex():
    f = sample()

    def field(v: int, accn: str = "abc"):
        return {
            "units": {
                "USD": [
                    {
                        "start": "2025-01-01",
                        "end": "2025-12-31",
                        "filed": "2026-01-10",
                        "accn": accn,
                        "form": "10-K",
                        "val": v,
                    }
                ]
            }
        }

    tags = {
        "NetCashProvidedByUsedInOperatingActivities": field(100),
        "PaymentsOfDividends": field(30),
        "PaymentsToAcquirePropertyPlantAndEquipment": field(90),
    }
    payload = {"facts": {"us-gaap": tags}}
    f.distribution = dist.sec_distribution(f, payload)
    assert "扣除资本开支后未覆盖派息" in build_facts(f)
    tags["PaymentsOfDividends"] = field(30, "another")
    assert dist.sec_distribution(f, payload) is None


def test_hk_statement_cross_check_and_incomplete_capex(monkeypatch):
    f = sample()
    f.security = identify("00700.HK")
    f.periods[0].currency = "CNY"
    entries = [
        {
            "SECUCODE": "00700.HK",
            "START_DATE": "2025-01-01",
            "REPORT_DATE": "2025-12-31",
            "STD_ITEM_CODE": key,
            "AMOUNT": val,
        }
        for key, val in [("003999", 100), ("007004", -30), ("005005", -90)]
    ]
    monkeypatch.setattr(dist, "financial_statement", lambda *a: entries)
    f.distribution = dist.local_distribution(f, Mock())
    assert "资本开支未核全" in build_facts(f)
    f.periods[0].cash = Decimal(99)
    assert dist.local_distribution(f, Mock()) is None


def test_cn_sum_implemented_only_and_exclude_share_changes():
    f = sample()
    f.security = identify("600036")
    f.periods[0].currency = "CNY"
    rows = [
        {
            "SECURITY_CODE": "600036",
            "REPORT_DATE": period,
            "ASSIGN_PROGRESS": "实施分配",
            "NOTICE_DATE": "2026-01-02",
            "EX_DIVIDEND_DATE": "2026-01-12",
            "BASIC_EPS": 2,
            "PRETAX_BONUS_RMB": 4,
            "BONUS_IT_RATIO": 0,
        }
        for period in ["2025-06-30", "2025-12-31"]
    ]
    web = Mock()
    web.fetch.side_effect = lambda *a: json.dumps(
        {"success": True, "result": {"pages": 1, "count": len(rows), "data": rows}}
    )
    v = dist.local_distribution(f, web)
    assert v and v.paid == Decimal(".8") and v.eps == 2
    rows[0]["BONUS_IT_RATIO"] = 1
    assert dist.local_distribution(f, web) is None


def test_failed_history_keeps_independent_facts(monkeypatch):
    f = sample()
    fetch = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(deep_facts, "collect_holding", fetch)
    deep_facts._supplement_holding(f, Mock(), monotonic() + 60)
    assert f.holding is None and f.periods[0].profit == 10
    assert any("未计算持有期" in gap for gap in f.gaps)
    f.day = DAY - timedelta(days=1)
    deep_facts._supplement_holding(f, Mock(), monotonic() + 60)
    assert fetch.call_count == 1


def test_provider_excludes_unfinished_month_and_checks_independent_close(monkeypatch):
    dates = [
        date(2025, 12, n) for n in range(1, 32) if date(2025, 12, n).weekday() < 5
    ] + [DAY]

    def chart(code):
        is_index = code == "^GSPC"
        adj = [100.0] * len(dates)
        if not is_index:
            adj[0] = 98
        raw = {
            "meta": {
                "symbol": code,
                "currency": "USD",
                "exchangeTimezoneName": "America/New_York",
                "instrumentType": "INDEX" if is_index else "EQUITY",
                "dataGranularity": "1d",
            },
            "timestamp": [
                datetime(d.year, d.month, d.day, 15, tzinfo=UTC).timestamp()
                for d in dates
            ],
            "indicators": {
                "quote": [{"close": [100.0] * len(dates), "volume": [1] * len(dates)}],
                "adjclose": [{"adjclose": adj}],
            },
        }
        return raw, "test"

    monkeypatch.setattr(source, "_chart", chart)
    result = source.collect_holding(identify("AAPL"), DAY, 100)
    h = result.value
    assert h and set(h.months) == {END} and h.months[END].cash is None
    assert h.conflicts == [dates[1]] and result.record.result_state == "partial"
    with pytest.raises(ValueError, match="独立收盘价"):
        source.collect_holding(identify("AAPL"), DAY, 90)
