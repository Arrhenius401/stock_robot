"""深度事实报告只比较相同交易日和报告期内的可用样本。"""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic
from unittest.mock import Mock

import pytest

from stock_robot.data.providers import deep_peers as provider
from stock_robot.data.providers.deep_facts import Facts, Period, identify
from stock_robot.data.providers.deep_peers import SCOPES, Peer, Pool, collect_pool
from stock_robot.data.schemas import IndustryData, ValuationData
from stock_robot.report.deep_facts import build_facts
from stock_robot.report.deep_valuation import comparisons, history_position

DAY = date(2025, 12, 19)
END = date(2025, 9, 30)
START = date(2025, 1, 1)
SYMBOL = "600000"


def sample() -> Facts:
    return Facts(
        security=identify(SYMBOL),
        day=DAY,
        cutoff=DAY,
        fetched=datetime(2025, 12, 20, tzinfo=UTC),
        periods=[
            Period(start=START, end=END, kind="累计", currency="CNY", basis="普通")
        ],
        peers=Pool(
            market="CN",
            scope=SCOPES["CN"],
            symbol=SYMBOL,
            industry="软件",
            day=DAY,
            start=START,
            end=END,
            basis="累计",
            classification=str(DAY),
            source="示例",
            members={
                str(600000 + i): Peer(
                    pe_ttm=10 + i,
                    pb=1 + i,
                    net_margin=10 + i,
                    revenue_growth_yoy=5 - i,
                    previous_growth=3 + i,
                )
                for i in range(6)
            },
        ),
    )


def test_history_uses_exact_trade_dates_and_same_curve():
    facts = sample()
    days = [d for i in range(1, 120) if (d := DAY - timedelta(days=i)).weekday() < 5][
        :60
    ]
    facts.traded = [DAY, *days, *days]
    curve = {d: float(n // 20 + 1) for n, d in enumerate(days)}
    # 曲线终值不同于快照，另含周日、未来和过期的点。
    curve.update(
        {
            DAY: 2,
            DAY - timedelta(days=5): 99,
            DAY + timedelta(days=1): 99,
            DAY - timedelta(days=366): 99,
        }
    )
    facts.traded.extend([DAY + timedelta(days=1), DAY - timedelta(days=366)])
    facts.valuation = ValuationData(
        symbol=SYMBOL,
        date=DAY,
        pe_as_of=DAY,
        pe_ttm=3,
        pe_history=curve,
        pb=-1,
        pb_as_of=DAY,
        pb_history=curve,
    )
    result, evidence = history_position(facts) or ("", "")
    assert (
        result == "PE 第 50.0 分位"
        and "曲线当日 2.00" in evidence
        and "60 个" in evidence
    )
    assert "非正倍数" in evidence
    facts.valuation.pe_history[days[0]] = 0
    assert "59 个" in str(history_position(facts))
    facts.valuation.pe_as_of = DAY - timedelta(days=1)
    assert "未对齐" in str(history_position(facts))
    facts.valuation.pe_as_of = DAY + timedelta(days=1)
    assert "市盈率" not in str(history_position(facts))


def test_facts_separate_cash_quality_from_valuation_and_bank_constraints():
    f = sample()
    assert f.peers
    f.periods[0].profit = Decimal(10)
    f.periods[0].cash = Decimal(-5)
    f.periods[0].revenue = Decimal(100)

    def line(n):
        return next(s for s in build_facts(f).splitlines() if s.startswith(f"| {n} |"))

    assert "-0.50 倍" in line(21) and "现金流" not in line(29)
    assert "经营净现金" in line(45) and "低估值陷阱" in line(22)
    f.peers.industry = "银行"
    assert "资本约束" in line(21) and "经营净现金" not in line(45)


def test_peer_ties_matching_and_paired_growth():
    f = sample()
    assert f.peers
    f.peers.members["600001"].net_margin = 10
    rows = {}
    gaps, note = comparisons(f, rows)
    assert not gaps and "申万三级" in note
    assert "5 家中位数 13.00" in rows[19][1] and "均不高于" in rows[20][0]
    assert "1 家" in rows[21][1] and "0 家" in rows[29][0]
    assert "第 5/6 名" in rows[25][0] and "第 1/6 名" in rows[26][0]
    assert "+3.00" in rows[27][1] and "-3.00" in rows[28][1]
    assert build_facts(f) == build_facts(Facts.model_validate_json(f.model_dump_json()))
    f.peers.members["600001"].previous_growth = None
    f.peers.members["600002"].pe_ttm = -1
    rows = {}
    gaps, _ = comparisons(f, rows)
    assert "PB 第" in rows[19][0] and "PE 第" not in rows[19][0]
    assert all("4 家" in gaps[i][1] for i in (20, 21, 28, 29))
    assert 25 in rows and 26 in rows


def test_no_similar_profitability_is_not_zero_cheaper_peers():
    f = sample()
    assert f.peers
    f.peers.members[SYMBOL].net_margin = 5
    rows = {}
    gaps, _ = comparisons(f, rows)
    # 五家都有有效倍数，只有盈利率筛选后为空。不能据此给出更便宜的家数。
    assert 20 in rows and 25 in rows
    assert set(gaps) == {21, 29} and not rows.keys() & gaps.keys()
    assert all("5 家" in detail and "0 家" in detail for _, detail in gaps.values())


@pytest.mark.parametrize(
    "field,value",
    [("day", END), ("symbol", "600001"), ("scope", "宽行业"), ("market", "HK")],
)
def test_mismatched_pool_is_not_evidence(field, value):
    f = sample()
    assert f.peers
    setattr(f.peers, field, value)
    rows = {}
    gaps, note = comparisons(f, rows)
    assert not rows and not note and 19 in gaps and 25 in gaps


def test_mismatched_period_does_not_affect_prices():
    f = sample()
    assert f.peers
    f.peers.start = START + timedelta(days=1)
    rows = {}
    gaps, _ = comparisons(f, rows)
    assert set(rows) == {19, 20} and "期间" in gaps[25][0]
    f.peers.members["AAPL"] = Peer()
    rows = {}
    comparisons(f, rows)
    assert not rows


def test_hk_mixed_days_conflict_and_financial_outage(monkeypatch):
    symbol = "00700.HK"
    target = {"symbol": symbol, "as_of": str(DAY), "pe_ttm": 12, "pb": 2}
    peers: list[dict[str, str | int]] = [
        {**target, "symbol": f"{n:05d}.HK"} for n in range(1, 7)
    ]
    peers[0]["as_of"] = str(END)
    peers.append({**peers[1], "pb": 4})
    industry = IndustryData(
        symbol=symbol,
        industry="软件",
        sector="",
        comparison_ready=True,
        peers=[str(r["symbol"]) for r in peers] + [symbol, "AAPL"],
        peer_scope=SCOPES["HK"],
        peer_industry="软件",
        comparison_snapshot={"as_of": str(DAY), "target": target, "peers": peers},
    )
    monkeypatch.setattr(
        provider, "fetch_financial_rows", Mock(side_effect=TimeoutError())
    )
    pool = collect_pool(
        industry, "HK", symbol, DAY, START, END, None, Mock(), monotonic() + 5
    )
    assert (
        len(pool.members) == 7 and pool.members[symbol].pb == 2 and pool.start is None
    )
    assert not pool.members["00001.HK"].pe_ttm and not pool.members["00002.HK"].pb
    assert pool.members["00003.HK"].pe_ttm == 12
    industry.peer_scope = "未核实"
    with pytest.raises(ValueError):
        collect_pool(
            industry, "HK", symbol, DAY, START, END, None, Mock(), monotonic() + 5
        )


def test_cn_filter_versions_and_bank_template():
    raw = [
        {
            "SECUCODE": f"{i}.SH",
            "SECURITY_CODE": str(i),
            "ORG_TYPE": "银行",
            "REPORT_DATE": str(END),
            "REPORT_TYPE": "三季报",
            "NOTICE_DATE": "2025-10-30",
            "XSJLL": 13,
            "ROEJQ": 7,
            "TOTALOPERATEREVETZ": 12,
        }
        for i in range(600000, 600005)
    ]
    raw[1]["UPDATE_DATE"] = str(DAY)
    raw[2]["ORG_TYPE"] = "普通"
    raw[3]["NOTICE_DATE"] = str(DAY)
    web = Mock()
    web.fetch.return_value = json.dumps(
        {"success": True, "result": {"count": len(raw), "data": raw}}
    )
    industry = IndustryData(
        symbol=SYMBOL,
        industry="银行",
        sector="银行",
        comparison_ready=True,
        peers=[str(r["SECURITY_CODE"]) for r in raw],
        peer_scope=SCOPES["CN"],
        peer_industry="银行",
    )
    pool = collect_pool(
        industry, "CN", SYMBOL, DAY, START, END, None, web, monotonic() + 5
    )
    assert pool.members[SYMBOL].roe == 7 and pool.members[SYMBOL].net_margin is None
    assert [s for s, p in pool.members.items() if p.roe] == [SYMBOL, "600004"]


def test_us_collection_day_is_not_a_trading_day(monkeypatch):
    target = {
        "symbol": "MSFT",
        "source": "东财",
        "currency": "USD",
        "basis": "TTM",
        "start": "2024-10-01",
        "end": str(END),
        "revenue_verified": True,
        "net_margin": 20,
        "notice_dates": ["2025-01-31", "2025-04-30", "2025-07-31", "2025-10-31"],
    }
    operating = {
        "MSFT": target,
        "AAA": dict(target, symbol="AAA", start="2024-10-02"),
        "BBB": dict(target, symbol="BBB", notice_dates=[str(DAY)] * 4),
        "CCC": dict(target, symbol="CCC"),
    }
    industry = IndustryData(
        symbol="MSFT",
        industry="软件",
        sector="",
        comparison_ready=True,
        peers=["AAA", "BBB", "CCC", "ZZZ"],
        peer_scope=SCOPES["US"],
        peer_industry="软件",
        comparison_snapshot={
            "operating": operating,
            "target": {"symbol": "MSFT", "pe": 999, "as_of": str(DAY)},
        },
    )
    monkeypatch.setattr(
        provider,
        "_baidu_metric",
        lambda code, metric: {END: 88, DAY: 11} if code == "AAA" else {END: 88},
    )
    valuation = ValuationData(
        symbol="MSFT", date=DAY, pe_history={DAY: 22}, history_source="百度美股估值"
    )
    pool = collect_pool(
        industry, "US", "MSFT", DAY, START, END, valuation, Mock(), monotonic() + 5
    )
    assert pool.members["MSFT"].pe_ttm == 22 and pool.members["AAA"].pe_ttm == 11
    assert pool.members["CCC"].pe_ttm is None and "ZZZ" not in pool.members
    assert [s for s, p in pool.members.items() if p.net_margin] == ["MSFT", "CCC"]
