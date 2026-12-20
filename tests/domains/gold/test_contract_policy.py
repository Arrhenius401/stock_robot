"""黄金专用结果策略：当前价格有效性与历史覆盖分开判断。"""

from datetime import UTC, date, datetime, timedelta

from stock_robot.domains.gold.models import GoldBar, GoldObservation, GoldRules
from stock_robot.domains.gold.policy import classify_gold
from stock_robot.domains.gold.sources import empty_series

NOW = datetime(2026, 10, 26, 10, tzinfo=UTC)
TODAY = NOW.date()
RULES = GoldRules()


def daily(key, end=TODAY, count=2200):
    result = empty_series(key, NOW, "")
    result.status, result.error = "ok", None
    dates = [end - timedelta(days=count - i - 1) for i in range(count)]
    if key in ("domestic", "international"):
        result.bars = [GoldBar(trade_date=d, open=100, high=101, low=99, close=100) for d in dates]
    else:
        result.observations = [GoldObservation(observation_date=d, value=1) for d in dates]
    return result


def reserves(end_month=9):
    result = empty_series("china_reserves", NOW, "")
    result.status, result.error = "ok", None
    dates = []
    for year, first, last in ((2025, 1, 12), (2026, 1, end_month)):
        for month in range(first, last + 1):
            after = date(year + (month == 12), month % 12 + 1, 1)
            dates.append(after - timedelta(days=1))
    result.observations = [GoldObservation(observation_date=d, value=100) for d in dates]
    return result


def test_incomplete_history_keeps_usable_price_but_is_partial():
    short = daily("domestic", count=80)
    assert short.bars[-1].close == 100
    assert classify_gold(short, None, NOW, RULES) == "partial"


def test_monthly_history_requires_contiguous_month_end_data():
    complete = reserves()
    assert classify_gold(complete, None, NOW, RULES) == "complete"
    complete.observations.pop(5)
    assert classify_gold(complete, None, NOW, RULES) == "partial"


def test_stale_data_is_partial_and_future_dates_are_failed():
    stale = daily("domestic", end=NOW.date() - timedelta(days=11))
    assert classify_gold(stale, None, NOW, RULES) == "partial"
    future = daily("domestic", end=NOW.date() + timedelta(days=1))
    assert classify_gold(future, None, NOW, RULES) == "failed"


def test_different_source_freshness_limits_are_respected():
    for key in ("dollar", "fx"):
        assert classify_gold(daily(key, end=TODAY - timedelta(days=14)), None, NOW, RULES) == "complete"
        assert classify_gold(daily(key, end=TODAY - timedelta(days=15)), None, NOW, RULES) == "partial"
    assert classify_gold(reserves(end_month=7), None, NOW, RULES) == "complete"
    assert classify_gold(reserves(end_month=6), None, NOW, RULES) == "partial"


def test_five_year_rank_requires_prior_warmup():
    item = daily("real_yield", count=1827)
    assert classify_gold(item, None, NOW, RULES) == "partial"
    assert classify_gold(daily("real_yield", count=2200), None, NOW, RULES) == "complete"
