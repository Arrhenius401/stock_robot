"""离线报告的关键分支与资金口径。合成财报均按自然年累计。"""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date
from decimal import Decimal
from math import isnan

import pytest

from stock_robot.analysis.deep_research import assess, dividends
from stock_robot.analysis.deep_returns import path, windows
from stock_robot.data.processing.financial_snapshot import snapshot_from_reports
from stock_robot.data.providers.deep_research import (
    Company,
    EvidenceScope,
    NotCovered,
    ResearchData,
    Security,
    liquidity,
)
from stock_robot.data.storage.financial_history import QUARTERS, Report
from stock_robot.report.deep_research import Report as DeepReport


def company(
    code="600000",
    *,
    profits=(40, 20, 32),
    sales=110,
    base_sales=100,
    cashflow=80,
    close=10,
    assets=500,
    pe=9,
    kind="通用",
    day=date(2025, 12, 31),
):
    rows = []
    for year in range(2018, 2025):
        for q, end in enumerate(QUARTERS, 1):
            period = date.fromisoformat(f"{year}-{end}")
            earnings = profits[year - 2022] if year >= 2022 else 20
            values: dict[str, Decimal | None] = {
                k: Decimal(v) * q / 4
                for k, v in {
                    "adjusted": earnings,
                    "profit": earnings,
                    "revenue": sales
                    if year == 2024
                    else base_sales
                    if year == 2022
                    else 100,
                    "cashflow": cashflow,
                    "total_revenue": 120,
                }.items()
            }
            values.update(
                {
                    "assets": Decimal(assets),
                    "equity": Decimal(200),
                    "shares": Decimal(20),
                }
            )
            rows.append(
                Report(
                    code, "A", kind, period, date(year + 1, 1, 2), None, values, "test"
                )
            )
    snap = snapshot_from_reports(tuple(rows), code, day, dataset="batch", periods=21)
    return Company(snap, close, pe, 1)


def sample(**kwargs):
    stock = company(**kwargs)
    peers = [
        company(str(600001 + i), assets=800, close=24, pe=18, day=stock.snapshot.as_of)
        for i in range(5)
    ]
    actions = {f"{y}-06-01": (0.4, 0.0) for y in range(2022, 2025)}
    return ResearchData(
        stock,
        "样本",
        "机械",
        True,
        peers,
        {},
        {"2020-01-01": (10.0, 8.0, 1.0)},
        actions,
        "test",
        scope=EvidenceScope(stock.identity, stock.snapshot.as_of, "机械", "test"),
    )


def test_overlapping_conditions_and_entry_math():
    a = assess(sample())
    assert [t.name for t in a.matched] == [
        "周期修复",
        "困境反转",
        "稳定分红",
        "优质成长",
        "低估价值",
    ]
    assert a.valuation.price() == pytest.approx((24 + 4 * 0.4) / 1.08**4)
    assert a.decision == "基准假设下满足买入条件"
    assert all(t.buy == "满足买入条件" for t in a.theses)
    expensive = assess(sample(close=25))
    assert expensive.decision == "等待更好价格"
    assert all(t.buy == "等待更好价格" for t in expensive.matched)
    assert expensive.theses[2].buy == "暂不支持买入"
    # 企业自身的经营恢复和行业同步修复不能互相替代。
    independent = assess(sample(profits=(20, 24, 32)))
    assert (
        independent.matched[0].name == "周期修复"
        and independent.theses[1].status == "不符合"
    )
    small = assess(replace(sample(), peers=[]))
    assert small.matched[0].name == "困境反转" and small.decision == "无法判断"
    assert isnan(small.valuation.price())


def test_warning_and_loss_override_low_price():
    risk = assess(sample(profits=(40, 30, 25), sales=90, close=2))
    assert risk.facts.warning and not risk.matched and risk.decision == "暂不支持买入"
    loss = assess(sample(profits=(40, -20, -10)))
    assert (
        not loss.matched
        and loss.theses[1].status == "条件未齐"
        and isnan(loss.valuation.price())
    )
    assert all(t.buy == "暂不支持买入" for t in risk.theses + loss.theses)
    assert assess(sample(kind="银行")).decision == "模型不适用"


def test_unmet_conditions_are_distinct_from_missing_evidence_and_price():
    # 行业和个股均未经历下滑，五类所需资料齐全，即使价格低也不能单独触发买入。
    base = sample(profits=(30, 31, 32), sales=105, pe=23)
    peers = [
        company(str(600001 + i), profits=(30, 31, 32), close=24, pe=18)
        for i in range(5)
    ]
    data = replace(base, peers=peers, actions={})
    none = assess(data)
    assert none.valuation.price() > data.stock.close
    assert not none.matched and none.decision == "暂不支持买入"
    assert {t.buy for t in none.theses} == {"暂不支持买入"}
    unknown = assess(replace(data, actions=None))
    assert unknown.decision == "无法判断" and unknown.theses[2].buy == "无法判断"
    # 股息率达标，但现金流不能覆盖利润。降价不能消除经营方面的缺口。
    weak = replace(
        data,
        stock=company(profits=(90, 91, 92), sales=105, pe=23),
        actions=base.actions,
    )
    partial = assess(weak)
    assert partial.decision == partial.theses[2].buy == "等待经营改善"


def test_quality_requires_three_years_and_cannot_authorize_a_purchase():
    # 近三年累计现金覆盖恰为 80%，没有周期修复、反转、分红、成长或双低信号。
    args = {"profits": (95, 100, 105), "base_sales": 95, "sales": 105, "pe": 23}
    peers = [
        company(str(600001 + i), profits=(30, 31, 32), close=24, pe=18)
        for i in range(5)
    ]
    data = replace(sample(**args), peers=peers, actions={})
    low = assess(data)
    assert low.quality_review.qualifies and not low.matched
    assert low.valuation.price() > data.stock.close and low.decision == "暂不支持买入"
    pricey = replace(data, stock=replace(data.stock, close=100))
    result = DeepReport(pricey).build()
    assert result["quality_review"]["qualifies"] is True
    assert result["decision"] == "等待更好价格" and result["primary"] is None
    assert result["holding_risk"]["result"] == "关注现金流覆盖"
    assert result["quality_review"]["evidence"] in result["markdown"]
    assert assess(replace(data, peers=peers[:4])).quality_review.qualifies is None
    assert (
        assess(
            replace(data, stock=company(**args, cashflow=79))
        ).quality_review.qualifies
        is False
    )
    assert (
        assess(
            replace(data, stock=company(**args, assets=5000))
        ).quality_review.qualifies
        is False
    )


def test_holding_risk_distinguishes_coverage_from_a_joint_warning():
    weak = assess(sample(cashflow=0))
    assert not weak.facts.warning and weak.holding_risk.result == "关注现金流覆盖"
    warning = assess(sample(profits=(40, 30, 25), sales=90, cashflow=0))
    assert (
        warning.facts.warning
        and warning.holding_risk.result == "经营预警，重点复查现金流"
    )
    assert warning.quality_review.qualifies is False
    assert assess(sample(kind="银行")).quality_review.qualifies is None


def test_missing_history_never_implies_zero_dividend_or_usable_reference():
    data = sample()
    missing = replace(data, actions=None)
    assert isnan(assess(missing).valuation.price())
    assert assess(replace(data, actions={})).valuation.dividend == 0
    assert assess(replace(data, peers=data.peers[:4])).theses[4].status == "资料不足"
    no_quote = replace(data, stock=replace(data.stock, close=float("nan")))
    assert assess(no_quote).decision == "无法判断"
    assert "nan" not in DeepReport(missing).build()["markdown"].lower()


def test_liquidity_uses_same_raw_statement_and_reconciles_cumulative_cash():
    data = sample()
    q, *rest = data.stock.snapshot.quarters
    report = q.report
    assert report
    # 总资产 500，流动资产 250，流动负债 100，全年经营现金 80。
    row = {
        "LD": 2.5,
        "SD": 1.25,
        "LIABILITY": 200,
        "CL_TL": 50,
        "CA_TA": 50,
        "XJLLB": 0.8,
    }

    def load(values):
        text = json.dumps(values)
        digest = hashlib.sha256(text.encode()).hexdigest()
        bound = replace(q, report=replace(report, digest=digest))
        snap = replace(data.stock.snapshot, quarters=(bound, *rest))
        return snap, liquidity(snap, ["{}", text])

    snap, verified = load(row)
    assert verified and verified.current_liabilities == 100
    assert liquidity(snap, ["{}"]) is None
    base = replace(data, stock=replace(data.stock, snapshot=snap))
    full = DeepReport(replace(base, liquidity=verified)).build()
    item = full["chapters"][2]["items"][4]
    assert "2.50 倍" in item["evidence"] and "0.80" in item["evidence"]
    assert (
        item["data_status"] == "缺资料"
        and full["decision"] == DeepReport(data).build()["decision"]
    )
    with pytest.raises(NotCovered, match="流动性"):
        DeepReport(replace(data, liquidity=verified))
    for change in ({"SD": None}, {"CL_TL": 0}, {"LD": float("inf")}, {"XJLLB": 0.08}):
        assert load(row | change)[1] is None


def test_required_earnings_uses_current_not_smoothed_profit():
    # 当前每股 2 元，三年中位数每股 1 元。价格条件和反推增速的分母不同。
    data = sample(profits=(10, 20, 40), close=24)
    report = DeepReport(data).build()
    rows = {int(r["number"]): r for c in report["chapters"] for r in c["items"]}
    assert "现金流" in rows[21]["evidence"] and "现金流" not in rows[29]["evidence"]
    assert "1.00 元" in rows[43]["evidence"]
    expected = (24 * 1.08**4 - 4 * 0.4) / 15
    # 反推年增速必须使用实际每股盈利，不能套用估价平滑后的分母。
    requirements = report["metrics"]["requirements"]
    assert requirements["cases"][1][2] == pytest.approx(
        100 * ((expected / 2) ** 0.25 - 1)
    )
    assert f"{expected:.3f} 元" in rows[45]["evidence"]
    assert f"{100 * (expected / 2 - 1):+.1f}%" in rows[45]["evidence"]
    assert rows[47]["result"] == rows[49]["result"] == report["decision"]
    # 期末以后 10 转 10，除权价不能和原每股数直接相除。
    assert data.actions
    changed = replace(data, actions={**data.actions, "2025-01-03": (0.0, 1.0)})
    after = DeepReport(changed).build()
    assert "requirements" not in after["metrics"]
    item = after["chapters"][-1]["items"][3]
    assert "送转" in item["evidence"] and "累计变化" not in item["evidence"]
    assert "增长" not in item["result"] and after["decision"] == report["decision"]


def test_path_handles_intermediate_ex_dates_and_bonus_before_next_cash():
    days = ["2024-12-31", "2025-01-31", "2025-02-28"]
    quotes = {d: (v, 10.0, 1.0) for d, v in zip(days, [10.0, 4.0, 5.0], strict=True)}
    events = {
        "2024-12-31": (1.0, 0.0),
        "2025-01-10": (0.2, 1.0),
        "2025-02-10": (0.3, 0.0),
    }
    data = replace(sample(), quotes=quotes, actions=events)
    w = path(data, days, "上涨")
    assert (
        w
        and w.net == pytest.approx(8)
        and w.drawdown == pytest.approx(18)
        and w.recovered == 2
    )
    assert path(replace(data, actions=None), days, "上涨") is None
    assert (
        dividends(
            replace(data, actions={**events}, quotes={**sample().quotes, **quotes})
        )[-1]
        == 0.5
    )


def test_report_keeps_evidence_and_excludes_immature_cohort():
    data = sample()
    current = DeepReport(data).build()
    assert current["matches"] == [t.name for t in assess(data).matched]
    assert current["primary"] is None
    single = DeepReport(replace(data, peers=[], actions={})).build()
    assert single["matches"] == [single["primary"]] == ["困境反转"]
    assert current["decision"] == current["chapters"][-1]["items"][-1]["result"]
    assert current["decision"] in current["markdown"]
    assert all(
        row["evidence"] in current["markdown"]
        for ch in current["chapters"]
        for row in ch["items"]
    )
    prior = DeepReport(sample(day=date(2025, 12, 30))).build()
    assert "hs300-20251231" not in prior["markdown"]
    assert prior["chapters"][-1]["items"][4]["evidence_scope"] == "未验证"


@pytest.mark.asyncio
async def test_offline_deep_research_isolated_from_standard_report(
    monkeypatch, tmp_path
):
    from httpx import ASGITransport, AsyncClient

    from stock_robot.data.providers import deep_research
    from stock_robot.interfaces.api.app import create_app

    transport = ASGITransport(app=create_app())
    monkeypatch.setenv("STOCK_ROBOT_CATALOG", str(tmp_path / "absent.json"))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for symbol, status in [("sh000001", 422), ("600519", 503)]:
            response = await client.get(
                "/api/v1/deep-research", params={"symbol": symbol}
            )
            assert response.status_code == status
        monkeypatch.setattr(deep_research, "read_research", lambda code: sample())
        response = await client.get(
            "/api/v1/deep-research", params={"symbol": "sh600000"}
        )
    assert response.status_code == 200
    data = response.json()
    assert data["symbol"] == "600000" and data["primary"] is None
    assert len(data["matches"]) == 5
    assert data["decision"] in data["markdown"]


def test_wrong_market_or_misaligned_peer_cannot_enter_domestic_model():
    data = sample()
    for market in ("HK", "US"):
        foreign = replace(
            data.stock, snapshot=replace(data.stock.snapshot, market=market)
        )
        with pytest.raises(NotCovered):
            DeepReport(replace(data, stock=foreign))
    for peer in (
        company(day=date(2025, 12, 30), code="600008"),
        replace(data.peers[0], security=Security("CN", "XSHG", "600001", "B", "USD")),
    ):
        with pytest.raises(NotCovered):
            assess(replace(data, peers=[peer]))
    assert len({Security(m, "X", "001", "A", "USD") for m in ("CN", "HK", "US")}) == 3


def test_history_requires_exact_scope_and_separates_joint_matches():
    data = sample()
    scope = data.scope
    assert scope
    report = DeepReport(data).build()
    assert len(report["matches"]) == 5
    evidence = report["chapters"][-1]["items"][4]["evidence"]
    assert all(n in evidence for n in report["matches"])
    for mismatch in (
        replace(data, member=False),
        replace(data, scope=None),
        replace(data, industry="其他"),
        *(
            replace(data, scope=other)
            for other in (
                replace(scope, sample="old"),
                replace(scope, accounting="USD"),
                replace(scope, day=date(2026, 1, 1)),
                replace(scope, universe="other"),
            )
        ),
    ):
        result = DeepReport(mismatch).build()
        assert (
            "hs300-20251231" not in result["markdown"]
            and "73/217" not in result["markdown"]
        )
        items = [i for ch in result["chapters"] for i in ch["items"]]
        assert all(
            items[n - 1]["evidence_scope"] == "未验证" for n in [10, 17, 24, 40, 46]
        )


def test_cash_to_profit_is_not_dividend_coverage():
    # 经营现金 16 只有扣非利润 32 的一半，却是按 20 股、每股 0.4 估算派息的两倍。
    for data in (sample(cashflow=16), replace(sample(), actions=None)):
        item = DeepReport(data).build()["chapters"][5]["items"][1]
        assert item["data_status"] == "缺资料"
        assert "派息" in item["result"] and "不足" not in item["result"]
        assert "扣非利润" in item["evidence"] and "派息总额" in item["evidence"]
        assert ("0.50" if data.actions else "2.50") in item["evidence"]


@pytest.mark.parametrize(
    "period,notice,comparable",
    [
        (date(2024, 12, 31), date(2025, 2, 1), False),
        (date(2023, 3, 31), date(2025, 1, 31), False),
        (date(2022, 12, 31), date(2025, 2, 1), True),
    ],
)
def test_price_comparison_requires_disclosed_profit_inputs(period, notice, comparable):
    from calendar import monthrange

    # 价格截至 1 月末。两年扣非同比从 2023 年一季度开始，无需再取 2022 年报。
    data = sample(day=date(2025, 2, 7))
    snap = data.stock.snapshot
    reports = tuple(
        replace(r, notice=notice) if r.period == period else r for r in snap.inputs
    )
    changed = snapshot_from_reports(
        reports, snap.symbol, snap.as_of, dataset="batch", periods=21
    )
    days = [str(date(2024, m, monthrange(2024, m)[1])) for m in range(1, 13)] + [
        "2025-01-31"
    ]
    aligned = replace(
        data,
        stock=replace(data.stock, snapshot=changed),
        benchmark=dict.fromkeys(days, 1.0),
        quotes={d: (11.0 if d == days[0] else 10.0, 9.0, 1.0) for d in days},
    )
    report = DeepReport(aligned).build()
    item = report["chapters"][3]["items"][5]
    assert "2025-01-31" in item["evidence"] and "扣非利润总额" in item["evidence"]
    if comparable:
        assert item["data_status"] == "可用" and "反向" in item["result"]
        assert "60.00%" in item["evidence"]
        assert "按期末股数" in item["evidence"]
        bonus = DeepReport(replace(aligned, actions={days[4]: (0.0, 0.5)})).build()
        assert "未核实可比每股" in bonus["chapters"][3]["items"][5]["evidence"]
    else:
        assert item["data_status"] == "不可比" and "反向" not in item["result"]
        assert str(notice) in item["evidence"] and "60.00%" not in item["evidence"]
    # 利润不可比时仍保留独立的近一年收益拆解。
    income = next(i for i in report["chapters"][5]["items"] if i["number"] == "33")
    title, result, evidence = income["item"], income["result"], income["evidence"]
    # 价格贡献 (10 - 11) / 11，含息总回报 (10 + 0.4 - 11) / 11。
    assert "一年" in title and "-9.09 个百分点" in evidence and "-5.45%" in result


def test_complete_calendar_windows_dividend_endpoints_and_gaps():
    from calendar import monthrange
    from collections import Counter

    days = [
        str(date(y, m, monthrange(y, m)[1]))
        for y in range(2022, 2026)
        for m in range(1, 13)
    ]
    days[-1] = "2025-12-17"
    data = replace(
        sample(day=date(2025, 12, 17)),
        benchmark=dict.fromkeys(days, 1.0),
        quotes={d: (10.0 if d != days[-1] else 40.0, 1.0, 1.0) for d in days},
        actions={
            "2023-01-03": (0.3, 0.0),
            "2024-01-03": (0.4, 0.0),
            "2025-12-01": (0.0, 1.0),
        },
    )
    series, last = windows(data)
    assert (
        last
        and last.start == "2024-11-30"
        and last.end == "2025-11-30"
        and last.net == 0
    )
    assert len(series[24]) == 23
    text = DeepReport(data).build()["chapters"][5]["items"][2]["evidence"]
    assert "3.00%" in text and "4.00%" in text
    for problem in (
        replace(data, suspended=(days[-2],)),
        replace(data, quotes={k: v for k, v in data.quotes.items() if k != days[-2]}),
        replace(
            data, benchmark={k: v for k, v in data.benchmark.items() if k != days[-4]}
        ),
    ):
        excluded = Counter()
        filtered, last = windows(problem, excluded)
        assert not last and excluded and len(filtered[24]) < len(series[24])


def test_peer_absence_financial_company_and_rule_failure_are_distinct():
    data = sample(assets=200)
    items = [i for ch in DeepReport(data).build()["chapters"] for i in ch["items"]]
    assert (
        len(items) == 49
        and items[18]["rule"] == items[19]["rule"] == "成立"
        and items[20]["data_status"] == items[28]["data_status"] == "不可比"
    )
    assert items[11]["rule"] == "不成立" and items[11]["data_status"] == "可用"
    partial = DeepReport(replace(data, peers=[])).build()
    assert partial["chapters"][0]["items"][2]["data_status"] == "可用"
    assert partial["chapters"][3]["items"][2]["data_status"] == "缺资料"
    bank = DeepReport(sample(kind="银行")).build()
    assert bank["chapters"][-1]["items"][-1]["data_status"] == "模型不适用"
    assert bank["chapters"][5]["items"][0]["data_status"] == "可用"


def test_early_close_and_cross_zone_disclosures():
    from datetime import datetime, timedelta, timezone

    from stock_robot.data.providers.deep_research import TradingSession

    local = timezone(timedelta(hours=-5))
    close = datetime(2025, 11, 28, 13, tzinfo=local)
    opening = datetime(2025, 12, 1, 9, 30, tzinfo=local)
    session = TradingSession(close, opening)
    before = datetime(2025, 11, 28, 17, 59, tzinfo=UTC)
    after = before + timedelta(minutes=2)
    assert session.visible(before) and not session.visible(before, after)
    assert not session.visible(close.date())
    assert session.prospective(after) and not session.prospective(opening)


def test_first_decidable_report_is_frozen_even_after_corrections(monkeypatch):
    import sqlite3
    from contextlib import closing
    from datetime import datetime

    from stock_robot.data.providers.research_sources import CHINA
    from stock_robot.data.storage.deep_archive import archive, restore
    from stock_robot.data.storage.research_store import Store

    now = datetime(2025, 12, 31, 16, tzinfo=CHINA)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("stock_robot.data.storage.research_store.datetime", Clock)
    with closing(sqlite3.connect(":memory:")) as con:
        store = Store(con)
        day = "2025-12-31"
        store.save("calendar", day, {day: "1"}, {})
        store.save("members:", day, {"600000": "样本"}, {})
        data = sample()
        assert data.scope
        data = replace(
            data,
            scope=replace(data.scope, membership_digest=store.hashes["members:"]),
            quotes={**data.quotes, day: (10.0, 9.0, 1.0)},
        )

        def save(d):
            return archive(store, d, DeepReport(d).build(), now)

        save(replace(data, peers=[]))
        first = save(data)
        save(replace(data, actions={}))
        assert con.execute(
            "SELECT id FROM deep_observations WHERE candidate=1"
        ).fetchall() == [(first,)]
        assert restore(store, first)[1]["decision"] == "符合测算条件"
