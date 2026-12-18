"""结构化来源的离线对账、公告日及风险判断。"""

import json
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal

import pytest

from stock_robot.analysis.operating_risk import operating_risk
from stock_robot.data.processing.financial_snapshot import compare, get_financials
from stock_robot.data.storage.financial_history import (
    QUARTERS,
    FinancialHistory,
    Release,
    publish_history,
)

CODE = "600900"


def row(year, q, value, *, industry="通用", **changes):
    day = f"{year}-{QUARTERS[q - 1]}"
    notice = f"{year + 1}-03-23" if q == 4 else f"{year}-{q * 3 + 1:02d}-22"
    payload = {
        "SECURITY_CODE": CODE,
        "ORG_CODE": "A",
        "ORG_TYPE": industry,
        "REPORT_DATE": day,
        "NOTICE_DATE": notice,
        "UPDATE_DATE": "2026-03-24",
        "CURRENCY": "CNY",
        "KCFJCXSYJLR": value,
        "PARENTNETPROFIT": value,
        "TOTALOPERATEREVE": "100.123456789123",
        "TOTAL_EQUITY_PK": 333,
        "TOTAL_SHARE": 123,
        **changes,
    }
    return CODE, day, notice, payload["UPDATE_DATE"], json.dumps(payload)


def build(tmp_path, rows):
    path = tmp_path / "test.sqlite"
    publish_history(path, rows, version="test", source_sha="a" * 64)
    return FinancialHistory(path)


def test_publish_idempotent_rollback_and_tamper(tmp_path):
    rows = [row(2023, 4, 10), row(2024, 1, 12, CURRENCY="USD"), row(2024, 2, 0)]
    h = build(tmp_path, rows)
    assert len(h.exclusions) == 1 and h.batch["accepted"] == 2
    last = build(tmp_path, rows[::-1])
    assert h.batch["dataset_id"] == last.batch["dataset_id"]
    r = h.reports(CODE)[-1]
    assert r.values["total_revenue"] == Decimal("100.123456789123")
    assert (
        r.values["adjusted"] == 0
        and r.values["revenue"] is None
        and r.values["parent_equity"] is None
    )
    with pytest.raises(ValueError, match="重复季度"):
        build(tmp_path, rows + rows)
    path = tmp_path / "test.sqlite"
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON history_batch BEGIN SELECT RAISE(ABORT,'stop'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        build(tmp_path, [row(2023, 4, 77)])
    assert FinancialHistory(path).batch == last.batch
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("DELETE FROM history_reports")
    with pytest.raises(ValueError, match="摘要"):
        FinancialHistory(path)


def test_cutoff_differences_ttm_issuer_and_explicit_gaps(tmp_path):
    rows = [row(2024, i, x) for i, x in enumerate((10, 25, 33, 50), 1)]
    h = build(tmp_path, rows + [row(2025, 1, 999)])
    assert not get_financials(h, CODE, date(2024, 4, 22)).quarters
    assert len(get_financials(h, CODE, date(2025, 3, 23)).inputs) == 3
    d = date(2025, 3, 24)
    view = get_financials(h, CODE, d)
    assert [q.metrics["adjusted"].quarter for q in view.quarters] == [17, 8, 15, 10]
    metric = view.quarters[0].metrics["adjusted"]
    assert metric.ttm == 50 and metric.qoq.ratio == Decimal("1.125")
    assert (
        view.age_days == 83
        and len(view.inputs) == 4
        and any("之后更新" in s for s in view.warnings)
    )
    assert get_financials(build(tmp_path, rows), CODE, d).quarters == view.quarters
    for middle in [[], [row(2024, 2, 20, ORG_CODE="B")]]:
        v = get_financials(build(tmp_path, rows[:1] + middle + rows[2:]), CODE, d)
        assert (
            v.quarters[0].metrics["adjusted"].ttm is None
            and v.quarters[1].metrics["adjusted"].quarter is None
        )
        assert date(2024, 6, 30) in v.quarters[0].metrics["adjusted"].missing
    with pytest.raises(ValueError, match="A 股"):
        get_financials(h, CODE, d, market="HK")


def test_risk_streak_divergence_and_unknowns(tmp_path):
    rows = [
        row(2023, 1, 20),
        row(2023, 2, 40),
        row(2024, 1, 12, PARENTNETPROFIT=21),
        row(2024, 2, 27, PARENTNETPROFIT=45),
    ]
    h = build(tmp_path, rows)
    risk = operating_risk(get_financials(h, CODE, date(2024, 8, 30)))
    assert any(
        e.label == "归母增长与扣非下降背离"
        and e.quarter == 15
        and e.prior_year == 20
        and e.evidence
        for e in risk.events
    )
    assert any(
        e.declining_quarters == 2 and e.since == date(2024, 3, 31) for e in risk.events
    )
    assert all(e.field != "cashflow" for e in risk.events)
    assert (
        operating_risk(get_financials(h, CODE, date(2024, 9, 20))).events == risk.events
    )
    h = build(
        tmp_path,
        [
            rows[0],
            rows[1],
            rows[2],
            row(2024, 2, 27, industry="银行", NETCASH_OPERATE_PK=100),
        ],
    )
    assert any(
        "不适用" in w
        for w in operating_risk(get_financials(h, CODE, date(2024, 9, 20))).warnings
    )
    assert compare(Decimal(1), Decimal(-1)).state == "扭亏"
    assert compare(Decimal(-1), Decimal(-3)).state == "减亏"
    assert compare(Decimal(100), Decimal(0)).ratio is None


def test_republished_quarter_changes_evidence_without_rewriting_open_view(tmp_path):
    day = date(2024, 8, 30)
    base = [row(2023, 1, 20), row(2023, 2, 40), row(2024, 1, 12)]
    first = build(tmp_path, base + [row(2024, 2, 27, PARENTNETPROFIT=45)])
    before = operating_risk(get_financials(first, CODE, day))
    assert any(e.label == "归母增长与扣非下降背离" for e in before.events)

    revised = build(tmp_path, base + [row(2024, 2, 37, PARENTNETPROFIT=45)])
    after = operating_risk(get_financials(revised, CODE, day))
    assert len(revised.reports(CODE)) == 4
    assert before.dataset_id != after.dataset_id
    assert operating_risk(get_financials(first, CODE, day)) == before
    events = [e for e in after.events if e.field == "adjusted"]
    assert [e.label for e in events] == ["增长"]
    assert events[0].quarter == 25 and events[0].declining_quarters == 0
    assert revised.reports(CODE)[-1].digest in events[0].evidence
    assert first.reports(CODE)[-1].digest not in events[0].evidence


def test_release_rejects_database_changed_after_open(tmp_path):
    import hashlib

    path = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(
            "CREATE TABLE financial_reports(code, period, notice, updated, payload)"
        )
        release = Release(
            path, "demo", hashlib.sha256(path.read_bytes()).hexdigest(), {}
        )
        con.execute(
            "INSERT INTO financial_reports VALUES (?,?,?,?,?)", row(2024, 1, 10)
        )
    with pytest.raises(ValueError, match="摘要"):
        list(release.reports())


@pytest.mark.parametrize("copy_to_private_path", [False, True])
def test_pinned_release_never_reads_a_replacement(
    tmp_path, monkeypatch, copy_to_private_path
):
    import hashlib
    import os
    from types import SimpleNamespace

    from stock_robot.data.storage import financial_history

    if copy_to_private_path:
        monkeypatch.setattr(
            financial_history, "os", SimpleNamespace(name="posix", fstat=os.fstat)
        )
    path = tmp_path / "published.sqlite"
    other = tmp_path / "other.sqlite"
    for db, code in [(path, "original"), (other, "replacement")]:
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE names(code)")
            con.execute("INSERT INTO names VALUES(?)", (code,))
    release = Release(path, "demo", hashlib.sha256(path.read_bytes()).hexdigest(), {})
    read = financial_history.read_only

    def replace_on_open(selected):
        if copy_to_private_path:
            assert selected != path
        saved = tmp_path / "saved.sqlite"
        try:
            path.rename(saved)
        except PermissionError:
            return read(selected)
        try:
            other.rename(path)
            return read(selected)
        finally:
            path.rename(other)
            saved.rename(path)

    monkeypatch.setattr(financial_history, "read_only", replace_on_open)
    with release.verified_connection() as con:
        assert con.execute("SELECT code FROM names").fetchone() == ("original",)


def test_incompatible_columns_and_qoq_without_prior_year(tmp_path):
    prior = row(2024, 1, -4, REPORT_SCOPE="合并")
    for changed in (
        {"REPORT_SCOPE": "母公司"},
        {"industry": "证券", "REPORT_SCOPE": "合并"},
    ):
        h = build(tmp_path, [prior, row(2024, 2, 5, **changed)])
        view = get_financials(h, CODE, date(2024, 9, 30))
        assert view.quarters[0].metrics["adjusted"].quarter is None
    h = build(tmp_path, [prior, row(2024, 2, 5, REPORT_SCOPE="合并")])
    risk = operating_risk(get_financials(h, CODE, date(2024, 9, 30)))
    event = next(e for e in risk.events if e.field == "adjusted")
    assert (event.quarter, event.prior_quarter, event.qoq_state) == (9, -4, "扭亏")
    assert event.yoy is None and event.declining_quarters == 0
