"""深度分析的原币财报核验。报表均为虚构金额，不联网。"""

from datetime import UTC, date, datetime
from time import monotonic

import pytest

from stock_robot.data.providers import deep_facts, deep_hk
from stock_robot.report.deep_facts import build_facts

END = date(2025, 9, 30)
HALF = date(2025, 6, 30)
HEADER = "For the six months ended 30 June 2025 30 June 2024"
INCOME = f"""Consolidated Statement of Profit or Loss
{HEADER}
Note HK$’000 HK$’000
Revenue 3 10,000 7,000
Profit for the period 600 400
Attributable to:
Shareholders of the Company 550 370
Non-controlling interests 50 30"""
CASH = f"""Condensed Consolidated Cash Flow Statement
{HEADER}
HK$’000 HK$’000
Net cash used in operating activities (1,200) (900)"""
BANK = """綜合收益表摘要
未扣除預期信貸損失及其他信貸減值準備變動之營業收益淨額 4 100 91 38 35 32
除稅後利潤 33 30 14 10 12
應佔:
– 母公司普通股股東 28 26 11 9 10
– 其他權益持有人 3 2 2 1 1
– 非控股股東權益 2 2 1 0 1
美元 美元 美元 美元 美元
截至下列日期止九個月 截至下列日期止季度
2025年9月30日 2024年9月30日 2025年9月30日 2025年6月30日 2024年9月30日
百萬美元 百萬美元 百萬美元 百萬美元 百萬美元"""
EXCHANGE = """簡明綜合收益表
截至2025年9月30日止九個月百萬元 截至2024年9月30日止九個月百萬元
截至2025年9月30日止三個月百萬元 截至2024年9月30日止三個月百萬元
收入 1,200 1,100 300 250
收入及其他收益 1,500 1,450 350 300
期內溢利 130 100 40 25
應佔溢利:
- 交易所股東 120 95 37 24
- 非控股權益 10 5 3 1"""


def test_verified_statement_uses_current_cumulative_column_and_owner_profit():
    half = deep_hk.read_tables([(4, INCOME), (8, CASH)], "", HALF)
    assert (half.revenue, half.profit, half.cash) == (10000000, 550000, -1200000)
    assert half.pages == [4, 8] and half.currency == "HKD"
    assert half.comparison and half.comparison.cash == -900000
    bank = deep_hk.read_tables([(6, BANK)], "", END)
    assert bank.currency == "USD" and bank.revenue == 100000000
    assert bank.profit == 31000000 and bank.cash is None
    assert bank.comparison and (bank.comparison.revenue, bank.comparison.profit) == (
        91000000,
        28000000,
    )
    # 只改变上年比较列的少数股东权益，不能污染本期已核实金额。
    conflict = deep_hk.read_tables(
        [(6, BANK.replace("2 2 1 0 1", "2 3 1 0 1"))], "", END
    )
    assert conflict.profit == bank.profit and conflict.comparison is None
    split_header = BANK.replace("年9月", "年\n9月")
    assert deep_hk.read_tables([(6, split_header)], "", END) == bank
    exchange = deep_hk.read_tables(
        [(10, EXCHANGE)], "本公告中的財務數字均以港元為單位", END
    )
    assert exchange.currency == "HKD" and exchange.revenue == 1200000000
    assert exchange.profit == 120000000 and exchange.cash is None


@pytest.mark.parametrize(
    ("period", "text"),
    [
        (HALF, INCOME.replace("30 June 2025", "30 June 2024")),
        (HALF, INCOME.replace("550", "555")),
        (HALF, INCOME.replace("10,000", "10,00")),
        (HALF, INCOME.replace("550", "—")),
        (HALF, INCOME + "\nRevenue 3 10,000 7,000"),
        (date(2025, 12, 31), BANK),
        (END, BANK.replace("百萬美元", "百萬港元")),
        (END, BANK.replace("九個月", "三個月")),
        (END, EXCHANGE),  # 没有验证封面币种，不能把百万元直接读成港元。
    ],
)
def test_ambiguous_figures_fail_closed(period, text):
    with pytest.raises(ValueError):
        deep_hk.read_tables([(3, text)], "", period)


def test_hk_original_requires_prior_publication_and_a_single_matching_security(
    monkeypatch,
):
    from types import SimpleNamespace

    url = "https://www1.hkexnews.hk/listedco/listconews/sehk/2025/0818/123.pdf"
    published = datetime(2025, 8, 18, 10, tzinfo=UTC)
    docs = [{"url": url, "published_at": published}]
    monkeypatch.setattr(deep_hk, "filing_candidates", lambda *a, **k: docs)
    monkeypatch.setattr(deep_hk, "download_pdf", lambda url: b"sample")
    reader = SimpleNamespace(
        pages=[
            SimpleNamespace(extract_text=lambda: INCOME),
            SimpleNamespace(extract_text=lambda: CASH),
        ]
    )
    monkeypatch.setattr(deep_hk, "validated_pdf", lambda *a: (reader, ""))
    symbol = "00071.HK"
    day = date(2025, 8, 19)
    with pytest.raises(ValueError):
        deep_hk.original(symbol, HALF, published.date())
    p = deep_facts.Period(
        start=date(2025, 1, 1), end=HALF, kind="累计", currency="HKD", basis="目录"
    )
    f = deep_facts.Facts(
        security=deep_facts.identify(symbol),
        periods=[p],
        fetched=published.replace(day=19),
        day=day,
    )
    deep_facts._supplement_hk(f, monotonic() + 90)
    restored = deep_facts.Facts.model_validate_json(f.model_dump_json())
    assert restored.periods[0].has_original(symbol)
    assert not restored.periods[0].has_original("00005.HK")
    assert "收入同比 +42.86%" in build_facts(restored)
    assert "报告期经营现金流减少" in build_facts(restored)
    assert url in build_facts(restored) and "55.00 万港元" in build_facts(restored)
    docs.append({"url": url.replace("123", "456"), "published_at": published})
    with pytest.raises(ValueError):
        deep_hk.original(symbol, HALF, day)


def test_failed_original_does_not_discard_market_data(monkeypatch):
    from decimal import Decimal

    p = deep_facts.Period(
        start=date(2025, 1, 1), end=HALF, kind="累计", currency="未核实", basis="目录"
    )
    f = deep_facts.Facts(
        security=deep_facts.identify("00071.HK"),
        periods=[p],
        fetched=datetime(2025, 10, 10, tzinfo=UTC),
        day=END,
        close=Decimal(20),
    )
    before = f.model_dump()

    def fail(*args):
        raise TimeoutError

    monkeypatch.setattr(deep_facts, "original", fail)
    deep_facts._supplement_hk(f, monotonic() + 90)
    assert f.model_dump() == before
