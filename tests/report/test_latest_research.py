"""最近收盘模式的时点、来源故障和恢复。全部使用构造的输入。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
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
