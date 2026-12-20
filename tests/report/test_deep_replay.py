"""验证比较规则不跨证券、不借用后报版本、不顺延交易日。"""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from stock_robot.analysis.deep_holding import windows
from stock_robot.analysis.deep_replay import business_replay, valuation_replay
from stock_robot.data.collection_state import make_record
from stock_robot.data.providers.deep_facts import (
    Facts,
    Period,
    Releases,
    identify,
    sec_periods,
)
from stock_robot.data.providers.deep_holding import Holding, Month, month
from stock_robot.data.providers.deep_releases import mainland
from stock_robot.data.schemas import ValuationData
from stock_robot.report.deep_facts import build_facts

DAY = date(2026, 12, 18)
CLOSE = date(2024, 10, 31)


def period(y: int, profit: int = 10) -> Period:
    return Period(
        start=date(y, 1, 1),
        end=date(y, 9, 30),
        currency="USD",
        kind="累计",
        basis="US GAAP",
        fiscal=f"{y} Q3",
        filed=date(y, 10, 25),
        revenue=Decimal(y),
        profit=Decimal(profit),
        reference=f"10-Q {y}",
    )


def sample() -> tuple[Facts, Holding, Releases]:
    months = {}
    for k in range(month(DAY) - 80, month(DAY)):
        y, m = divmod(k, 12)
        d = date(y, m + 1, 1) - timedelta(days=1)
        months[k] = Month(day=d, close=100, cash=0, index=100)
    now = datetime(2026, 12, 18, tzinfo=UTC)
    h = Holding(
        symbol="MSFT",
        market="US",
        day=DAY,
        close=100,
        months=months,
        conflicts=[],
        splits=[],
        receipts={},
        record=make_record("测试行情", "complete", collected_at=now),
    )
    releases = Releases(
        symbol=h.symbol, issuer="CIK 1", periods=[period(2024, 20), period(2023)]
    )
    f = Facts(
        security=identify(h.symbol),
        issuer=releases.issuer,
        day=DAY,
        cutoff=DAY,
        close=Decimal(100),
        fetched=now,
        periods=[period(2026, 30), period(2025)],
        holding=h,
        releases=releases,
    )
    return f, h, releases


def observations(f, h):
    return business_replay(f, h, windows(h)[24])[0]


def test_announcement_on_last_day_waits_and_immature_return_excluded():
    f, h, r = sample()
    r.periods[0].filed = CLOSE
    obs = observations(f, h)[-1]
    assert obs.match and obs.day == date(2024, 11, 30)
    r.periods[0].filed = date(2024, 11, 30)
    assert observations(f, h)[-1].window is None
    r.periods[0].filed = CLOSE
    del h.months[month(CLOSE)]
    assert observations(f, h)[-1].window is None


def test_missing_trade_does_not_slide_to_later_purchase():
    f, h, _ = sample()
    h.months[month(CLOSE)].close = None
    assert observations(f, h)[-1].match is None
    assert "未找到相似起点" not in build_facts(f)


def test_earlier_version_retained_until_revision_is_visible():
    f, h, r = sample()
    changed = period(2024, -10)
    changed.filed = CLOSE
    changed.reference = "10-Q/A 2"
    r.periods.append(changed)
    assert observations(f, h)[-1].match is True
    changed.filed = CLOSE - timedelta(days=1)
    assert observations(f, h)[-1].match is False
    changed.basis = "新口径"
    assert observations(f, h)[-1].match is None
    r.periods.pop(0)
    assert all(x.match is None for x in observations(f, h))


def test_same_day_conflict_and_current_revision_cannot_fill_past():
    f, h, r = sample()
    r.periods[0].revised = CLOSE
    assert observations(f, h)[-1].match is None
    r.periods[0].revised = None
    r.periods.append(period(2024, 9))
    assert observations(f, h)[-1].match is None
    r.periods.pop()
    r.periods[1].revised = date(2025, 1, 1)
    assert observations(f, h)[-1].match is None


@pytest.mark.parametrize("field", ["symbol", "issuer"])
def test_replay_isolated_by_issuer_and_share_class(field):
    f, h, r = sample()
    setattr(r, field, "OTHER")
    assert not observations(f, h)


def test_matching_and_absent_observations_are_distinct():
    f, _, r = sample()
    md = build_facts(f)
    assert "仅 1 个历史案例" in md and "2024-10-31" in md
    assert md == build_facts(Facts.model_validate_json(f.model_dump_json()))
    r.periods[0].profit = Decimal(-10)
    assert "未找到相似起点" in build_facts(f)
    f.releases = None
    assert "未回填现行修订值" in build_facts(f)


def test_valuation_uses_exact_month_end_and_same_source_target():
    f, h, _ = sample()
    f.valuation = ValuationData(
        symbol="MSFT",
        date=DAY,
        pe_as_of=DAY,
        pb_as_of=DAY,
        pe_ttm=200,
        pb=30,
        history_source="历史曲线",
        extended_pe_history={DAY: 10, CLOSE: 12},
        extended_pb_history={DAY: 2, CLOSE: 1.6},
    )

    def matched():
        return next(
            x.match for x in valuation_replay(f, windows(h)[24])[0] if x.day == CLOSE
        )

    assert matched() is True
    f.valuation.extended_pe_history[CLOSE] = 12.01
    assert matched() is False
    f.valuation.extended_pe_history[CLOSE] = 0
    assert matched() is None
    f.valuation.extended_pe_history = {DAY: 10, CLOSE - timedelta(days=1): 10}
    assert matched() is None
    f.valuation.pb_as_of = CLOSE
    assert not valuation_replay(f, windows(h)[24])[0]


def test_sec_extract_keeps_each_accession_and_does_not_change_latest():
    base = {
        "form": "10-Q",
        "start": "2024-01-01",
        "end": "2024-09-30",
        "filed": "2024-10-20",
        "accn": "a",
        "fy": 2024,
        "fp": "Q3",
        "val": 100,
    }
    amendment = {
        **base,
        "form": "10-Q/A",
        "filed": "2024-11-05",
        "accn": "b",
        "val": 75,
    }
    quarter = {**base, "start": "2024-07-01", "val": 20}
    tag = {"units": {"USD": [base, quarter, amendment]}}
    payload = {"cik": 1, "facts": {"us-gaap": {"Revenues": tag, "NetIncomeLoss": tag}}}
    r = Releases(symbol="MSFT", issuer="CIK 1")
    latest = sec_periods(payload, 1, DAY, releases=r)
    assert latest == sec_periods(payload, 1, DAY) and latest[0].profit == 75
    assert [p.profit for p in r.periods] == [100, 75]
    assert r.periods[0].quarter and r.periods[0].quarter.profit == 20


def test_cn_release_must_match_notice_header_scale_and_amounts():
    p = period(2024)
    p.currency = "CNY"
    p.basis = "银行 · 营业收入"
    p.revised = date(2025, 10, 30)
    p.revenue = Decimal(200000000)
    p.profit = Decimal(30000000)
    entry = {
        "art_code": "AN2024102500001",
        "codes": [{"stock_code": "600036"}],
        "title": "2024年第三季度报告",
        "notice_date": str(p.filed),
    }
    doc = {
        "art_code": entry["art_code"],
        "notice_title": entry["title"],
        "notice_date": entry["notice_date"],
        "security": [{"stock": "600036"}],
        "is_ai_summary": 0,
        "notice_content": "A股代码：600036 二○二四年第三季度报告 2024年7-9月 2024年1-9月 人民币百万元 营业收入 99 1 200 3 归属于本行股东的净利润 8 4 30 5 扣除非经常性",
    }

    def fetch():
        web = Mock()
        web.fetch.side_effect = [
            json.dumps({"data": {"list": [entry], "total_hits": 1}}).encode(),
            json.dumps({"data": doc}).encode(),
        ]
        return mainland(web, "600036", p).value

    original = fetch()
    assert original and original.profit == 30000000 and original.revised is None
    assert p.revised is not None and original.cash is None
    for key, value in (
        ("is_ai_summary", 1),
        ("art_code", "OTHER"),
        ("notice_date", "2024-10-26"),
        ("security", []),
    ):
        old = doc[key]
        doc[key] = value
        with pytest.raises(ValueError):
            fetch()
        doc[key] = old
    p.profit = Decimal(8)
    with pytest.raises(ValueError, match="金额不同"):
        fetch()


def test_failed_history_saved_separately(tmp_path, monkeypatch):
    from stock_robot.report import latest_research

    f, _, r = sample()
    monkeypatch.setattr(latest_research, "_collect_facts", lambda *args: f)

    def generate():
        return latest_research.generate(
            "MSFT", tmp_path, tmp_path / "state", facts_only=True
        )

    path = generate()
    original = path.read_bytes()
    r.periods.clear()
    r.excluded[CLOSE] = "TimeoutError"
    other = generate()
    assert other.name.endswith("-facts-partial.md")
    assert "未回填" in other.read_text(encoding="utf8")
    assert path.read_bytes() == original
