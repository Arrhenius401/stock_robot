"""前瞻结果只读冻结起点，经营与交易分别到期。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from stock_robot.analysis.deep_outcomes import outcomes, scheduled
from stock_robot.data.processing.financial_snapshot import offset, snapshot_from_reports
from stock_robot.data.providers.deep_research import (
    Company,
    EvidenceScope,
    ResearchData,
)
from stock_robot.data.storage.financial_history import (
    FIELDS,
    FinancialHistory,
    Release,
    Report,
)

DAY = date(2026, 12, 17)
PERIOD = date(2026, 9, 30)
CODE = "600000"


def report(index, amount):
    period = offset(PERIOD, index)
    notice = period + timedelta(days=20)
    values: dict[str, Decimal | None] = {
        key: Decimal(amount * (period.month // 3)) for key in FIELDS
    }
    return Report(CODE, "甲", "通用", period, notice, notice, values, str(index))


def frozen(amount=10):
    rows = tuple(report(i, amount) for i in range(-5, 1))
    snap = snapshot_from_reports(rows, CODE, DAY, dataset="起点", periods=1)
    stock = Company(snap, 10, 12, 2)
    return ResearchData(
        stock,
        "甲",
        "机械",
        True,
        [],
        {},
        {str(DAY): (10, 12, 2)},
        {},
        "初版",
        scope=EvidenceScope(stock.identity, DAY, "机械", "已核实"),
    )


class History(FinancialHistory):
    def __init__(self, release):
        self.batch = {"source_sha256": release.digest, "dataset_id": "后续"}
        # 后续库故意包含更正后的旧起点。比较基准必须保留收到的 40 元。
        self.rows = [
            report(i, 99 if i <= 0 else 20 if i >= 6 else 12) for i in range(-5, 9)
        ]
        self.rows[6] = report(1, Decimal("10.5"))

    def reports(self, symbol, *, market="CN"):
        return tuple(self.rows)


def release(tmp_path, *, opening=10, gap=False, late=False):
    db = tmp_path / "release.sqlite"
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript("""
            CREATE TABLE daily_samples(code,day,can_open_position);
            CREATE TABLE observation_facts(code,day,sw_name);
            INSERT INTO daily_samples VALUES ('600000','2026-12-17',1);
        """)
    days = [str(DAY), "2026-12-18", "2026-12-31"]
    for i in range(1, 49):
        days.append(
            str(offset(PERIOD, 1 + i // 3))
            if i % 3 == 0
            else f"{2027 + (i - 1) // 12}-{(i - 1) % 12 + 1:02d}-25"
        )
    if late:
        days[-1] = "2030-12-30"
    fields = [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "tradestatus",
        "peTTM",
        "pbMRQ",
    ]
    rows = [
        [d, opening if i == 1 else 10, 12, 5, 5 if i == 2 else 10, 500, "1", 12, 2]
        for i, d in enumerate(days)
        if not (i == 3 and gap)
    ]
    files = {
        "daily/sh.000300.json": {"rows": [[d] for d in days]},
        "daily/sh.600000.json": {"fields": fields, "rows": rows},
        "dividends-by-issuer/600000.json": [
            {
                "除权除息日": days[2],
                "方案进度": "实施分配",
                "现金分红-现金分红比例": 10,
                "送转股份-送转总比例": 2,
            }
        ],
    }
    digests = {}
    for name, value in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        raw = json.dumps(value).encode()
        path.write_bytes(raw)
        digests[name] = hashlib.sha256(raw).hexdigest()
    return Release(db, "后续", hashlib.sha256(db.read_bytes()).hexdigest(), digests)


def test_no_future_result_or_replacement_of_frozen_base(tmp_path):
    rel = release(tmp_path)
    history = History(rel)
    data = frozen()
    assert all(
        x["status"] == "未到期" for x in outcomes(data, rel, history, DAY).values()
    )
    assert scheduled(data, date(2028, 12, 30))["ret2"]["status"] == "未到期"
    assert scheduled(data, date(2028, 12, 31))["ret2"]["status"] == "缺资料"
    result = outcomes(data, rel, history, date(2028, 11, 1))
    first, second = result["op1"], result["op2"]
    assert first["status"] == second["status"] == "已到期"
    assert first["adjusted0"] == 40 and first["adjusted"] == 48
    assert first["growth"] == first["yoy"] == 20
    assert second["revenue"] == second["cashflow"] == second["adjusted"] == 72
    assert second["growth"] == 80 and second["yoy"] == 50
    assert first["notice"] == "2027-10-20" and first["improved"]


@pytest.mark.parametrize(
    "change",
    [
        {"issuer": "乙"},
        {"scope": "母公司"},
        {"currency": "USD"},
        {"industry_type": "银行"},
        {"updated": date(2027, 11, 1)},
        {"updated": None},
    ],
)
def test_reject_incomparable_and_invisible_quarter(tmp_path, change):
    rel = release(tmp_path)
    history = History(rel)
    history.rows[7] = replace(history.rows[7], **change)
    item = outcomes(frozen(), rel, history, date(2027, 11, 1))["op1"]
    assert item["status"] == "缺资料" and item["reason"]


def test_negative_base_and_notice_day(tmp_path):
    rel = release(tmp_path)
    history = History(rel)
    data = frozen(-1)
    assert outcomes(data, rel, history, date(2027, 10, 20))["op1"]["status"] == "缺资料"
    item = outcomes(data, rel, history, date(2027, 10, 21))["op1"]
    assert item["growth"] is None and item["state"] == "扭亏"


def test_retains_exit_from_index_and_compares_stock_against_cost(tmp_path):
    rel = release(tmp_path)
    result = outcomes(frozen(), rel, History(rel), date(2031, 1, 2))
    cost = 2900 * 10.01 * 1.00031
    for h in (2, 4):
        item = result[f"ret{h}"]
        assert item["status"] == "已到期" and item["left_pool"]
        assert item["entry"] == "2026-12-18" and item["end"] == f"{2026 + h}-12-31"
        assert item["cagr"] == pytest.approx(100 * ((2900 * 13 / cost) ** (1 / h) - 1))
        span = (date.fromisoformat(item["end"]) - date(2026, 12, 18)).days
        assert item["days"] == span
        assert item["actual_cagr"] == pytest.approx(
            100 * ((2900 * 13 / cost) ** (365 / span) - 1)
        )
        assert item["net"] == pytest.approx((2900 * 13 - cost) / 1000)
        assert item["drawdown"] == pytest.approx(100 * (1 - 2900 * 7 / cost))


@pytest.mark.parametrize(
    "opening,gap,expected", [(11, True, "未成交"), (10, True, "缺资料")]
)
def test_order_is_not_retried_or_lost_after_market_gap(
    tmp_path, opening, gap, expected
):
    rel = release(tmp_path, opening=opening, gap=gap)
    item = outcomes(frozen(), rel, History(rel), date(2031, 1, 2))["ret2"]
    assert item["status"] == expected and item["reason"] and "cagr" not in item
    assert item["attempt"] == "2026-12-18"
    assert bool(item.get("entry")) == (opening == 10)


def test_incomplete_last_month_and_unrelated_release(tmp_path):
    rel = release(tmp_path, late=True)
    history = History(rel)
    result = outcomes(frozen(), rel, history, date(2031, 1, 2))
    assert result["ret4"]["status"] == "缺资料"
    assert result["ret2"]["status"] == "已到期"
    history.batch["source_sha256"] = "其他批次"
    with pytest.raises(ValueError, match="批次"):
        outcomes(frozen(), rel, history, date(2031, 1, 2))


def test_missing_cash_does_not_erase_profit_or_become_zero(tmp_path):
    rel = release(tmp_path)
    history = History(rel)
    history.rows[9].values["cashflow"] = None
    result = outcomes(frozen(), rel, history, date(2028, 12, 31))
    assert result["op1"]["adjusted"] == 48
    assert result["op1"]["cashflow"] is None
    assert result["ret2"]["status"] == "已到期"


def test_observation_and_release_identity_do_not_mix(tmp_path):
    rel = release(tmp_path)
    data = frozen()
    assert data.scope
    with pytest.raises(ValueError, match="口径"):
        scheduled(replace(data, scope=replace(data.scope, accounting="其他")), DAY)
    with pytest.raises(ValueError, match="早于"):
        scheduled(data, DAY - timedelta(days=1))
    changed = replace(data, stock=replace(data.stock, close=8))
    result = outcomes(changed, rel, History(rel), date(2028, 12, 31))
    assert result["ret2"]["status"] == "缺资料"
    assert result["op1"]["status"] == "已到期"


def test_stale_start_cannot_claim_existing_reports_as_future(tmp_path):
    rel = release(tmp_path)
    data = frozen()
    assert data.scope
    for day in (date(2027, 9, 30), date(2027, 1, 20)):
        snap = replace(data.stock.snapshot, as_of=day)
        old = replace(
            data,
            stock=replace(data.stock, snapshot=snap),
            scope=replace(data.scope, day=day),
        )
        result = outcomes(old, rel, History(rel), date(2028, 11, 1))
        assert result["op1"]["status"] == "缺资料"
        assert "growth" not in result["op1"]


def test_reused_symbol_stops_affected_market_window(tmp_path):
    rel = release(tmp_path)
    history = History(rel)
    history.rows.append(replace(report(10, 20), issuer="乙"))
    result = outcomes(frozen(), rel, history, date(2031, 1, 2))
    assert result["ret2"]["status"] == "已到期"
    assert result["ret4"]["status"] == "缺资料"
    assert "发行人" in result["ret4"]["reason"]


def test_exit_without_later_financial_reports_keeps_market_results(tmp_path):
    rel = release(tmp_path)
    history = History(rel)
    history.rows = [r for r in history.rows if r.period <= PERIOD]
    result = outcomes(frozen(), rel, history, date(2031, 1, 2))
    assert result["op1"]["status"] == "缺资料"
    assert result["ret4"]["status"] == "已到期"
    history.rows.clear()
    result = outcomes(frozen(), rel, history, date(2031, 1, 2))
    assert result["ret4"]["status"] == "缺资料"
