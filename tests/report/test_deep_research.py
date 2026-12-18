"""离线报告的关键分支与资金口径。合成财报均按自然年累计。"""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from math import isnan

import pytest

from stock_robot.analysis.deep_research import assess, dividends
from stock_robot.analysis.deep_returns import path
from stock_robot.data.processing.financial_snapshot import snapshot_from_reports
from stock_robot.data.providers.deep_research import Company, ResearchData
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
    peers = [company(str(600001 + i), assets=800, close=24, pe=18) for i in range(5)]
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
    assert current["primary"] == "周期修复"
    assert current["decision"] == current["chapters"][-1]["items"][-1]["result"]
    assert current["decision"] in current["markdown"]
    assert all(
        row["evidence"] in current["markdown"]
        for ch in current["chapters"]
        for row in ch["items"]
    )
    prior = DeepReport(sample(day=date(2025, 12, 30))).build()
    assert "hs300-20251231" not in prior["markdown"]
    assert prior["chapters"][-1]["items"][4]["result"] == "资料不足"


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
    assert data["symbol"] == "600000" and data["primary"] == "周期修复"
    assert data["decision"] in data["markdown"]
