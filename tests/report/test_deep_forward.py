"""阶段 10 只用内存库和合成样本，不向真实候选表写入数据。"""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from stock_robot.data.providers.research_sources import CHINA
from stock_robot.data.storage.deep_archive import archive
from stock_robot.data.storage.research_store import Store
from stock_robot.data.storage.source_files import json_digest
from stock_robot.report import deep_forward as forward
from stock_robot.report.deep_research import Report
from tests.report.test_deep_research import sample

NOW = datetime(2025, 5, 30, 16, tzinfo=CHINA)


@pytest.fixture()
def store(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr("stock_robot.data.storage.research_store.datetime", Clock)
    with closing(sqlite3.connect(":memory:")) as con:
        yield Store(con)


def save(store, *, symbol="600000", day=NOW, change=False, partial=False, invalid=""):
    d = str(day.date())
    store.save("calendar", d, {d: "1"}, {})
    data = sample(code=symbol, day=day.date())
    members = {symbol: "样本", **{p.snapshot.symbol: "同行" for p in data.peers}}
    if invalid == "members":
        members.pop(symbol)
    store.save("members:", d, members, {})
    store.save("industry:", d, {"groups": dict.fromkeys(members, "机械")}, {})
    store.save("daily:sh." + symbol, d, {d: [10.0, 9.0, 1.0]}, {})
    store.save("daily:sh.000300", d, {d: [100.0]}, {})
    if change:
        data = replace(data, actions={})
    store.save("dividend:" + symbol, d, data.actions, {})
    for company in [data.stock, *data.peers]:
        code = company.snapshot.symbol
        if code != symbol:
            store.save("peer:" + code, d, {d: [company.close, 18, 1]}, {})
        if invalid != "finance" or code != symbol:
            store.save("finance:" + code, d, ["test"], {})

    def tagged(company):
        return replace(
            company,
            snapshot=replace(company.snapshot, dataset_id=json_digest(store.hashes)),
        )

    assert data.scope
    data = replace(
        data,
        stock=tagged(data.stock),
        peers=[tagged(p) for p in data.peers],
        version="latest-v1" if invalid != "version" else "test",
        scope=replace(data.scope, membership_digest=store.hashes["members:"]),
        quotes={**data.quotes, d: (10.0, 9.0, 1.0)},
        issues=("缺少资料",) if partial else (),
    )
    return archive(store, data, Report(data).build(), day)


@pytest.mark.parametrize("invalid", ["finance", "members", "version"])
def test_unverified_inputs_rejected(store, invalid):
    forward.start(store, NOW)
    save(store, invalid=invalid)
    assert forward.review(store, NOW)["cases"] == []


def test_freeze_excludes_old_revisions_and_facts(store):
    with pytest.raises(ValueError, match="启用"):
        forward.review(store, NOW)
    save(store, symbol="600010")
    start = NOW + timedelta(minutes=1)
    key = forward.start(store, start)
    assert forward.start(store, start + timedelta(days=1)) == key
    store.con.execute("CREATE TABLE deep_facts (id TEXT)")
    store.con.execute("INSERT INTO deep_facts VALUES ('past')")
    moment = start + timedelta(minutes=1)
    save(store, day=moment, partial=True)
    first = save(store, day=moment)
    save(store, day=moment, change=True)
    r = forward.review(store, moment)
    assert r["excluded"] == 3 and len(r["cases"]) == 1
    assert r["cases"][0]["id"] == first
    assert len(r["cases"][0]["matches"]) == 5
    assert r["cases"][0]["primary"] is None
    assert all(v["status"] == "未到期" for v in r["cases"][0]["results"].values())
    assert forward.review(store, moment) == r
    store.con.execute("UPDATE deep_observations SET payload=x'00' WHERE id=?", (first,))
    with pytest.raises(ValueError, match="校验"):
        forward.review(store, moment)


def test_unknowns_never_become_zero_and_overlap_is_by_term(store):
    forward.start(store, NOW)
    save(store)
    save(store, day=NOW.replace(year=2027, month=1, day=4))
    r = forward.review(store, NOW.replace(year=2031))
    a, b = r["cases"]
    assert all(
        v["status"] == "缺资料" and "net" not in v for v in a["results"].values()
    )
    assert b["included"] == []
    assert b["ineligible"] == ["op1", "op2"]
    assert "未到期" in forward.markdown(r)
    assert "0.00%" not in forward.markdown(r)


def test_empty_and_tampered_protocol(store):
    forward.start(store, NOW)
    assert forward.review(store, NOW)["cases"] == []
    store.con.execute("UPDATE deep_protocols SET created='2000-01-01'")
    with pytest.raises(ValueError, match="校验"):
        forward.review(store, NOW)


def test_edited_timestamp_cannot_hide_candidate(store):
    forward.start(store, NOW)
    save(store)
    store.con.execute(
        "UPDATE deep_observations SET created='2000-01-01T00:00:00+08:00'"
    )
    with pytest.raises(ValueError, match="校验"):
        forward.review(store, NOW)


def test_first_outcome_preserved_revisions_logged_and_rollback(store, monkeypatch):
    from types import SimpleNamespace

    forward.start(store, NOW)
    save(store)
    end = NOW.replace(year=2031)

    def batch(name) -> Any:
        return SimpleNamespace(digest=name), SimpleNamespace(
            batch={"source_sha256": name, "dataset_id": "finance"}
        )

    def fake(data, release, history, as_of):
        z = forward.scheduled(data, as_of)
        z["op1"].update(status="已到期", improved=True)
        z["ret2"].update(status="未成交", reason="停牌")
        z["ret4"].update(
            status="已到期",
            cagr=10 if release.digest == "first" else -20,
            actual_cagr=7.9,
            net=3,
            drawdown=21,
        )
        return z

    monkeypatch.setattr(forward, "outcomes", fake)
    with pytest.raises(ValueError, match="提前"):
        forward.review(store, NOW, batch("early"))
    assert store.con.execute("SELECT count(*) FROM deep_evaluations").fetchone() == (0,)
    a = forward.review(store, end, batch("first"))
    assert a == forward.review(store, end, batch("first"))
    b = forward.review(store, end, batch("revision"))
    assert b["cases"][0]["results"]["ret4"]["cagr"] == 10
    assert "固定期限达标 1/1" in forward.markdown(b)
    assert "实际年化达标 0/1" in forward.markdown(b)
    assert store.con.execute("SELECT count(*) FROM deep_evaluations").fetchone() == (8,)
    assert b == forward.review(store, end)
    store.con.execute("UPDATE deep_evaluations SET result='{}' WHERE term='ret4'")
    with pytest.raises(ValueError, match="校验"):
        forward.review(store, end)


def test_different_code_cannot_reuse_protocol(store, monkeypatch):
    first = forward.start(store, NOW)
    save(store)
    monkeypatch.setattr(forward, "source_bundle", lambda: {"other": "version"})
    with pytest.raises(ValueError, match="未启用"):
        forward.review(store, NOW)
    assert forward.start(store, NOW) != first
    assert forward.review(store, NOW)["cases"] == []


def test_new_build_does_not_reenter_the_same_observation(store, monkeypatch):
    from stock_robot.data.storage import deep_archive

    # 用两份源码指纹模拟升级。同日同一套买卖规则，旧观察不能在新版重新入样。
    with monkeypatch.context() as patch:
        for module in (deep_archive, forward):
            patch.setattr(module, "source_bundle", lambda: {"old": "source"})
            patch.setattr(module, "BUILD", "prior")
        old = forward.start(store, NOW)
        first = save(store)
        assert forward.review(store, NOW)["cases"][0]["id"] == first
    later = NOW + timedelta(minutes=1)
    assert forward.start(store, later) != old
    assert save(store, day=later) != first
    assert not forward.review(store, later)["cases"]
    fresh = save(store, day=later, symbol="600010")
    assert [r["id"] for r in forward.review(store, later)["cases"]] == [fresh]
    assert (
        store.con.execute(
            "SELECT candidate FROM deep_observations WHERE id=?", (first,)
        ).fetchone()[0]
        == 1
    )
