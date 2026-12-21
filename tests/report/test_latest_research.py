"""最近收盘模式的时点、来源故障和恢复。全部使用构造的输入。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic

import pytest

from stock_robot.data.collection_runtime import CollectionRuntime
from stock_robot.data.providers import latest_research as latest
from stock_robot.data.providers.research_sources import (
    CHINA,
    INDEX,
    Sources,
    payouts,
    prices,
    reports,
    trade_day,
)
from stock_robot.data.storage.research_store import Store
from stock_robot.report.deep_research import Report
from stock_robot.report.latest_research import generate

DAY = "2026-12-17"
CODE = "600519"
NOW = datetime(2026, 12, 17, 17, tzinfo=CHINA)


def test_trade_day_must_have_calendar_evidence():
    cal = {DAY: "1", "2026-12-18": "1", "2026-12-19": "0", "2026-12-20": "0"}
    assert trade_day(cal, NOW.replace(day=18, hour=14)) == DAY
    assert trade_day(cal, NOW.replace(day=18, hour=15)) == "2026-12-18"
    assert trade_day(cal, NOW.replace(day=20)) == "2026-12-18"
    del cal["2026-12-19"]
    with pytest.raises(ValueError):
        trade_day(cal, NOW.replace(day=20))


def financial_row(code, period, notice):
    return {
        "REPORT_DATE": period,
        "NOTICE_DATE": notice,
        "SECURITY_CODE": code,
        "SECUCODE": code + ".SH",
        "CURRENCY": "CNY",
        "ORG_TYPE": "通用",
        "ORG_CODE": code,
        "KCFJCXSYJLR": 300,
        "TOTAL_ASSETS_PK": 1000,
        "TOTAL_SHARE": 100,
        "OPERATE_INCOME_PK": 500,
        "NETCASH_OPERATE_PK": 400,
        "LD": 2.5,
        "SD": 1.25,
        "LIABILITY": 400,
        "CL_TL": 50,
        "CA_TA": 50,
        "XJLLB": 2,
    }


def test_announcements_actions_and_wrong_security():
    old = financial_row(CODE, "2026-06-30", "2026-08-01")
    new = financial_row(CODE, "2026-09-30", DAY)
    payload = {"result": {"data": [new, old]}}
    assert [json.loads(x) for x in reports(CODE, DAY, payload)] == [old]
    new["CURRENCY"] = "USD"
    with pytest.raises(ValueError):
        reports(CODE, "2026-12-18", payload)
    action = {
        "EX_DIVIDEND_DATE": DAY,
        "ASSIGN_PROGRESS": "实施分配",
        "SECURITY_CODE": CODE,
        "PRETAX_BONUS_RMB": 8,
        "BONUS_IT_RATIO": 2,
        "REPORT_DATE": "2026-06-30",
    }
    rows = [
        action,
        {**action, "EX_DIVIDEND_DATE": "2026-12-18"},
        {**action, "ASSIGN_PROGRESS": "预披露"},
    ]
    assert payouts(
        CODE, DAY, {"success": True, "result": {"pages": 1, "count": 3, "data": rows}}
    ) == {DAY: [0.8, 0.2]}
    with pytest.raises(ValueError):
        prices("sh." + CODE, [[DAY, "sh.600000", "10", "50", "1", "1", "1"]], DAY, DAY)


@pytest.fixture
def sources(monkeypatch, tmp_path):
    monkeypatch.setenv("STOCK_ROBOT_CATALOG", str(tmp_path / "absent"))
    problems = set()
    members = {CODE: "示例", **{str(600000 + i): "同行" for i in range(7)}}

    def bao(start, end, symbols):
        assert "offline" not in problems
        if not symbols:
            return {end: "1"}
        if "timeout" in problems:
            raise TimeoutError("超时")
        output = {}
        for symbol in symbols:
            stopped = symbol == "sh.600006" or (
                "stop" in problems and symbol == "sh." + CODE
            )
            row = [end, symbol, "10", "0" if stopped else "200"]
            if symbol != INDEX:
                row.extend(["0" if stopped else "1", "10", "2"])
            output[symbol] = [row] if end >= DAY else []
            if DAY <= start < end:
                output[symbol].insert(0, [start, *row[1:]])
        return output

    def download(self, kind, code, day):
        assert "offline" not in problems
        if kind == "members":
            return members, {}
        if kind == "industry":
            if "industry" in problems:
                raise ValueError("行业获取失败")
            return {"updated": DAY, "groups": dict.fromkeys(members, "食品饮料")}, {}
        if kind == "dividend":
            return {}, {}
        if code in problems:
            raise ValueError("财报请求失败")
        date = "2026-06-30" if code == "600005" else "2026-09-30"
        rows = [financial_row(code, date, "2026-10-30")]
        return reports(code, day, {"result": {"data": rows}}), {}

    monkeypatch.setattr(latest, "bao", bao)
    monkeypatch.setattr(Sources, "download", download)
    return problems


def test_incomplete_peers_then_recovery_and_cache(sources, tmp_path):
    with (
        closing(sqlite3.connect(tmp_path / "test.sqlite")) as con,
        CollectionRuntime(3) as runtime,
    ):

        def read():
            return latest.Batch(Store(con), Sources(runtime, monotonic() + 30)).read(
                CODE, NOW
            )

        sources.add("600002")
        partial = read()
        assert partial.issues and not partial.peers
        assert "600002" in Report(partial).build()["markdown"]
        sources.clear()
        recovered = read()
        assert not recovered.issues and len(recovered.peers) == 5
        sources.add("offline")
        assert read().stock.snapshot.dataset_id == recovered.stock.snapshot.dataset_id
        sources.clear()
        con.execute("UPDATE inputs SET payload='{}' WHERE key='finance:600002'")
        sources.add("600002")
        assert read().issues


def test_previous_report_never_replaces_failed_refresh(sources, tmp_path, monkeypatch):
    class Clock:
        now = staticmethod(lambda tz: NOW)

    monkeypatch.setattr("stock_robot.report.latest_research.datetime", Clock)
    state = tmp_path / "state"
    path = generate(CODE, tmp_path, state)
    original = path.read_bytes()
    assert DAY in path.name and "2026-09-30" in original.decode()
    Clock.now = staticmethod(lambda tz: NOW.replace(day=18))
    sources.add("timeout")
    with pytest.raises(ValueError, match=DAY):
        generate(CODE, tmp_path, state)
    assert path.read_bytes() == original and list(tmp_path.glob("*.md")) == [path]
    sources.clear()
    sources.add("stop")
    with pytest.raises(ValueError, match="停牌"):
        generate(CODE, tmp_path, state)


def test_outdated_industry_and_partial_file(sources, tmp_path, monkeypatch):
    from datetime import timedelta

    from filelock import FileLock

    class Clock:
        now = staticmethod(lambda tz: NOW)

    monkeypatch.setattr("stock_robot.report.latest_research.datetime", Clock)
    state = tmp_path / "state"
    original = generate(CODE, tmp_path, state)
    with FileLock(state / "update.lock"), pytest.raises(ValueError, match="正在更新"):
        generate(CODE, tmp_path, state)
    sources.add("industry")
    Clock.now = staticmethod(lambda tz: NOW + timedelta(days=1))
    path = generate(CODE, tmp_path, state)
    assert DAY in path.read_text("utf8") and "latest" in path.name
    Clock.now = staticmethod(lambda tz: NOW + timedelta(days=33))
    partial = generate(CODE, tmp_path, state)
    assert "partial" in partial.name and "行业获取失败" in partial.read_text("utf8")
    assert original.exists()
    with closing(sqlite3.connect(state / "latest.sqlite")) as con:
        assert Store(con).previous(CODE) == "2026-12-18"


def test_timed_out_history_resumes_without_publishing_segments(
    sources, tmp_path, monkeypatch
):
    calls = []

    def query(start, end, symbols):
        if len(calls) == 1:
            calls.append(start)
            raise TimeoutError("超时")
        calls.append(start)
        return {INDEX: [[end, INDEX, "20", "40"]]}

    monkeypatch.setattr(latest, "bao", query)
    with (
        closing(sqlite3.connect(tmp_path / "store.sqlite")) as con,
        CollectionRuntime(3) as runtime,
    ):

        def batch():
            return latest.Batch(Store(con), Sources(runtime, monotonic() + 30))

        with pytest.raises(TimeoutError):
            batch().daily(INDEX, DAY)
        assert not Store(con).prior("daily:" + INDEX)
        assert batch().daily(INDEX, DAY)[DAY][0] == "20"
        assert calls[1] == calls[2] and calls.count(calls[0]) == 1


def test_optional_calendar_needs_every_day_and_does_not_change_target(
    sources, tmp_path, monkeypatch
):
    from datetime import timedelta

    with closing(sqlite3.connect(":memory:")) as con, CollectionRuntime(3) as runtime:
        batch = latest.Batch(Store(con), Sources(runtime, monotonic() + 90))
        day = batch.calendar(NOW)

        def fail(*args):
            raise TimeoutError("补查失败")

        monkeypatch.setattr(latest, "bao", fail)
        assert batch.month_end(day, NOW) is None
        future = {
            str(NOW.date() + timedelta(days=i)): "0" if i else "1" for i in range(14)
        }
        monkeypatch.setattr(latest, "bao", lambda *args: future)
        assert batch.month_end(day, NOW) is None
        future["2026-12-31"] = "0"
        assert batch.month_end(day, NOW) == day
        assert batch.calendar(NOW) == DAY
        batch.store.save("calendar", DAY, {"2026-11-30": "1", DAY: "1"}, {})
        assert batch.invalid_months(DAY, {"2026-11-27": 1, DAY: 1}) == ("2026-11",)


def test_archive_replays_revisions_and_rejects_damage(sources, monkeypatch):
    from dataclasses import replace

    from stock_robot.data.storage.deep_archive import archive, restore

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr("stock_robot.data.storage.research_store.datetime", Clock)
    with closing(sqlite3.connect(":memory:")) as con, CollectionRuntime(3) as runtime:
        store = Store(con)
        data = latest.Batch(store, Sources(runtime, monotonic() + 30)).read(CODE, NOW)

        def save(d):
            return archive(store, d, Report(d).build(), NOW)

        partial = save(replace(data, issues=("同行缺失",), peers=[]))
        first = save(data)
        store.save("calendar", "2026-12-18", {DAY: "1", "2026-12-18": "0"}, {})

        def next_batch(company):
            return replace(
                company, snapshot=replace(company.snapshot, dataset_id="更新日历")
            )

        assert (
            save(
                replace(
                    data,
                    provenance=("复用",),
                    stock=next_batch(data.stock),
                    peers=list(map(next_batch, data.peers)),
                )
            )
            == first
        )
        revised = save(replace(data, actions={"2024-01-02": (1.0, 0.0)}))
        assert len({partial, first, revised}) == 3
        original, report = restore(store, first)
        assert Report(original).build() == report and original.actions == {}
        assert original.liquidity and original.liquidity.current_liabilities == 200
        assert "速动比率 1.25 倍" in report["markdown"]
        con.execute("UPDATE deep_observations SET payload=x'0000' WHERE id=?", (first,))
        with pytest.raises(ValueError):
            restore(store, first)
        with pytest.raises(ValueError):
            save(data)
        assert restore(store, revised)[0].actions
        con.execute(
            "UPDATE deep_observations SET day='2027-01-01' WHERE id=?", (revised,)
        )
        with pytest.raises(ValueError):
            restore(store, revised)


def test_archive_failure_keeps_report_and_earlier_rows(sources, tmp_path, monkeypatch):
    class Clock:
        now = staticmethod(lambda tz: NOW)

    monkeypatch.setattr("stock_robot.report.latest_research.datetime", Clock)
    sources.add("600002")
    generate(CODE, tmp_path, tmp_path)
    db = tmp_path / "latest.sqlite"
    with closing(sqlite3.connect(db)) as con:
        Store(con).publish(CODE, "2026-12-16", "上次完整报告")
        con.execute("""CREATE TRIGGER stop_insert BEFORE INSERT ON deep_observations
                     BEGIN SELECT RAISE(ABORT,'存档失败'); END""")
    sources.clear()
    output = generate(CODE, tmp_path, tmp_path)
    assert "本次未存档" in output.read_text("utf8")
    with closing(sqlite3.connect(db)) as con:
        assert Store(con).previous(CODE) == "2026-12-16"
        assert con.execute("SELECT complete FROM deep_observations").fetchall() == [
            (0,)
        ]


@pytest.mark.parametrize(
    ("raw", "market", "symbol"),
    [
        ("bj920001", "CN", "920001"),
        ("sh688326", "CN", "688326"),
        ("hk00700", "HK", "00700.HK"),
        ("BRK-B", "US", "BRK.B"),
        ("aapl.us", "US", "AAPL"),
    ],
)
def test_market_identity_and_share_class(raw, market, symbol):
    from stock_robot.data.providers.deep_facts import identify

    key = identify(raw)
    assert (key.market, key.symbol) == (market, symbol)
    assert identify("BRK.A") != identify("BRK-B")
    with pytest.raises(ValueError):
        identify("sh920001")


def test_sec_keeps_real_fiscal_year_and_rejects_mixed_flows():
    from datetime import date

    from stock_robot.data.providers.deep_facts import sec_periods

    annual = {
        "form": "10-K",
        "start": "2024-09-29",
        "end": "2025-09-27",
        "filed": "2025-10-31",
        "accn": "annual",
        "fy": 2025,
        "fp": "FY",
        "val": 100,
    }
    quarter = {**annual, "start": "2025-06-29", "val": 35}

    def tag(*values):
        return {"units": {"USD": list(values)}}

    payload = {
        "cik": 123,
        "facts": {
            "us-gaap": {
                "NetIncomeLoss": tag(quarter, annual),
                "Revenues": tag({**annual, "val": 300}),
                "NetCashProvidedByUsedInOperatingActivities": tag(quarter),
            }
        },
    }
    cutoff = date(2025, 11, 3)
    rows = sec_periods(payload, 123, cutoff)
    assert len(rows) == 1 and rows[0].end == date(2025, 9, 27)
    assert rows[0].profit == 100 and rows[0].revenue == 300
    assert rows[0].cash is None and rows[0].adjusted is None
    assert not sec_periods(payload, 123, date(2025, 10, 31))
    # 银行净收入只取本期同一份申报的合计，不用分部收入或单季金额拼凑。
    concepts = payload["facts"]["us-gaap"]
    del concepts["Revenues"]
    concepts["InvestmentBankingRevenue"] = tag(annual)
    assert sec_periods(payload, 123, cutoff)[0].revenue is None
    concepts["RevenuesNetOfInterestExpense"] = tag(quarter, {**annual, "val": 235})
    bank = sec_periods(payload, 123, cutoff)[0]
    assert bank.revenue == 235 and bank.basis != rows[0].basis
    concepts["RevenuesNetOfInterestExpense"] = tag(annual, {**annual, "val": 235})
    assert sec_periods(payload, 123, cutoff)[0].revenue is None
    with pytest.raises(ValueError):
        sec_periods(payload, 124, cutoff)


def test_hk_interim_keeps_units_and_never_creates_single_quarter():
    from datetime import date

    from stock_robot.data.providers.deep_facts import hk_periods
    from stock_robot.data.schemas import FinancialData

    row = FinancialData(
        symbol="00700.HK",
        period_basis="cumulative",
        period_start=date(2025, 4, 1),
        fiscal_quarter=date(2025, 9, 30),
        amount_currency_verified=True,
        report_currency="CNY",
        disclosure_currency="CNY",
        amount_unit="million_currency",
        revenue=12,
        net_profit=0,
        operating_cash_flow=3,
        cash_flow_basis="reported",
        cash_flow_period_start=date(2025, 1, 1),
    )
    data = hk_periods([row], row.symbol, NOW.date())
    assert len(data) == 1 and data[0].kind == "累计" and data[0].currency == "CNY"
    assert data[0].revenue == 12000000 and data[0].profit == 0 and data[0].cash is None
    (unverified,) = hk_periods(
        [row.model_copy(update={"amount_currency_verified": False})],
        row.symbol,
        NOW.date(),
    )
    assert unverified.end == row.fiscal_quarter
    assert unverified.revenue is unverified.profit is unverified.cash is None
    with pytest.raises(ValueError):
        hk_periods([row], "00005.HK", NOW.date())


def test_facts_markdown_keeps_key_amounts_without_raw_financials():
    from datetime import date

    from stock_robot.data.providers.deep_facts import Facts, Period, identify
    from stock_robot.report.deep_facts import build_facts

    period = Period(
        start=date(2026, 1, 1),
        end=date(2026, 9, 30),
        kind="累计",
        currency="CNY",
        basis="归母",
        revenue=Decimal(123456789),
        profit=Decimal(1200000),
        adjusted=Decimal(0),
        cash=Decimal(-260000),
        reference="a" * 64,
    )
    data = Facts(security=identify("688326"), fetched=NOW, periods=[period])
    markdown = build_facts(data)

    assert markdown.count("| 编号 | 分析项目 | 分析结果 | 分析依据 |") == 8
    assert "1.23 亿元" in markdown and "-26.00 万元" in markdown
    # 零值不能因简写或缺项处理而消失。
    assert "扣非利润 0 元" in markdown
    assert "123,456,789" not in markdown and period.reference not in markdown


def test_facts_route_never_publishes_a_buy_or_leaks_future_yield(
    sources, monkeypatch, tmp_path
):
    import zlib
    from datetime import timedelta

    from stock_robot.data.providers.deep_facts import Facts
    from stock_robot.data.schemas import ValuationData
    from stock_robot.report import latest_research

    def fetch(security, *args):
        # 北京时间 17 点，美股当日尚未收盘。
        day = NOW.date() - timedelta(days=int(security.market == "US"))
        return Facts(
            security=security,
            fetched=NOW,
            day=day,
            close=Decimal(10),
            valuation=ValuationData(
                symbol=security.symbol,
                date=day,
                pe_ttm=-10,
                pe_as_of=day,
                dividend_yield=88,
                dividend_yield_as_of=day + timedelta(days=1),
            ),
        )

    monkeypatch.setattr(latest_research, "_collect_facts", fetch)
    monkeypatch.setattr(
        latest_research,
        "datetime",
        type("Clock", (), {"now": staticmethod(lambda tz: NOW)}),
    )
    for raw in ("688326", "920001", "00700.HK", "BRK.B"):
        path = generate(raw, tmp_path, tmp_path)
        markdown = path.read_text("utf8")
        assert "88.00%" not in markdown and "-10.00 倍" in markdown
        assert "hs300-" not in markdown and "符合测算条件" not in markdown
        assert markdown.count("## ") >= 8 and "| 49 |" in markdown
    generate("688326", tmp_path, tmp_path, facts_only=True)
    # 缺项重跑不覆盖同一证券的完整报告。
    original = path.read_bytes()

    def without_financials(security, *args):
        return fetch(security).model_copy(update={"gaps": ["财报未取得"]})

    monkeypatch.setattr(latest_research, "_collect_facts", without_financials)
    partial = generate("BRK.B", tmp_path, tmp_path)
    assert partial != path and path.read_bytes() == original
    with closing(sqlite3.connect(tmp_path / "latest.sqlite")) as con:
        saved = con.execute("SELECT snapshot FROM deep_facts").fetchall()
        assert (
            len(saved) == 5
            and len(
                {
                    Facts.model_validate_json(zlib.decompress(row[0])).security
                    for row in saved
                }
            )
            == 4
        )
        assert con.execute("SELECT COUNT(*) FROM reports").fetchone() == (0,)


def test_early_us_close_and_unverified_currency_stop_comparison():
    from datetime import date

    from stock_robot.data.providers.deep_facts import Period, closed_through, identify
    from stock_robot.report.deep_facts import comparable

    now = datetime(2025, 11, 28, 18, tzinfo=UTC)
    assert closed_through(identify("AAPL"), now) == date(2025, 11, 28)
    assert closed_through(identify("AAPL"), now.replace(hour=17)) == date(2025, 11, 26)
    a = Period(
        start=date(2025, 1, 1),
        end=date(2025, 6, 30),
        kind="累计",
        currency="HKD",
        basis="测试",
    )
    b = Period(
        start=date(2024, 1, 1),
        end=date(2024, 6, 30),
        kind="累计",
        currency="CNY",
        basis="测试",
    )
    assert not comparable(a, b)
    assert comparable(a, b.model_copy(update={"currency": "HKD"}))


def test_hk_directory_currency_alone_cannot_prove_original_amounts():
    from datetime import date

    from stock_robot.data.providers.deep_facts import Facts, hk_periods, identify
    from stock_robot.data.schemas import FinancialData
    from stock_robot.report.deep_facts import build_facts

    start = date(2026, 1, 1)
    current = FinancialData(
        symbol="00071.HK",
        fiscal_quarter=date(2026, 6, 30),
        period_basis="cumulative",
        period_start=start,
        report_currency="HKD",
        disclosure_currency="HKD",
        amount_currency_verified=True,
        amount_unit="currency",
        revenue=86855,
        net_profit=0,
        operating_cash_flow=-86855,
        cash_flow_basis="reported",
        cash_flow_period_start=start,
    )
    previous = current.model_copy(
        update={
            "period_start": date(2025, 1, 1),
            "fiscal_quarter": date(2025, 6, 30),
            "report_currency": "CNY",
            "disclosure_currency": "CNY",
        }
    )
    for currency in ("HKD", "", "USD"):
        row = current.model_copy(update={"disclosure_currency": currency})
        latest, older = hk_periods([previous, row], row.symbol, NOW.date())
        # 未核实的最新一期仍占原位，不能拿前一年代替。
        assert latest.end == row.fiscal_quarter
        assert latest.revenue is latest.profit is latest.cash is None
        assert older.revenue == 86855 and older.profit == 0 and older.cash is None

    # 旧版快照已带入源金额。重建时同样拦截，且不改写存档输入。
    old = latest.model_copy(
        update={"currency": "HKD", "revenue": Decimal(86855), "profit": Decimal(10)}
    )
    facts = Facts(security=identify(current.symbol), fetched=NOW, periods=[old, older])
    markdown = build_facts(facts)
    assert "原币金额待核实" in markdown and "8.69 万港元" not in markdown
    assert facts.periods[0].revenue == 86855


def test_facts_use_last_traded_day_for_filings_and_valuation(monkeypatch, tmp_path):
    from datetime import date

    from stock_robot.data.providers import deep_facts
    from stock_robot.data.schemas import PriceData, ValuationData
    from stock_robot.report.deep_facts import build_facts

    monkeypatch.chdir(tmp_path)
    security = deep_facts.identify("688326")
    day = date(2026, 12, 15)
    quote = PriceData(
        symbol=security.symbol,
        trade_date=day,
        open=10,
        high=10,
        low=10,
        close=10,
        volume=1,
    )
    rows = {
        "price": [
            quote,
            quote.model_copy(update={"trade_date": NOW.date(), "volume": 0}),
        ],
        "valuation": [
            ValuationData(
                symbol=security.symbol,
                date=d,
                pe_as_of=d,
                pe_ttm=v,
                dividend_yield=88,
                dividend_yield_as_of=NOW.date(),
            )
            for d, v in [(day, 10), (NOW.date(), 99)]
        ],
    }
    cutoffs = []

    def financial(data, web, cutoff):
        cutoffs.append(cutoff)
        data.periods = [
            deep_facts.Period(
                start=date(2026, 1, 1),
                end=date(2026, 9, 30),
                kind="累计",
                currency="CNY",
                basis="测试",
                filed=date(2026, 10, 30),
                revenue=Decimal(10),
                profit=Decimal(2),
                cash=Decimal(1),
            )
        ]

    def fetch(self, symbol, **kwargs):
        from stock_robot.data.base import CollectionResult

        return CollectionResult(rows[kwargs["data_type"]])

    monkeypatch.setattr(deep_facts.AkShareAdapter, "fetch_result", fetch)
    monkeypatch.setattr(deep_facts, "financial", financial)
    data = deep_facts.collect(security, NOW)
    assert cutoffs == [day] and data.day == day
    markdown = build_facts(data)
    assert (
        "10.00 倍" in markdown
        and "99.00 倍" not in markdown
        and "88.00%" not in markdown
    )
    assert any("股息率" in gap for gap in data.gaps)
