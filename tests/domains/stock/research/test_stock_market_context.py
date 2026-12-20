"""统一股票市场日期窗口的只读和收盘边界回归，使用合成日历。"""
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta

import pytest
from click.testing import CliRunner

from stock_robot.domains.radar.calendar import TradingCalendar
from stock_robot.domains.stock.research.market_context import prepare_market_window
from stock_robot.domains.stock.research.stock_market_context import (
    market_window_command,
)

NOW = datetime.fromisoformat('2026-10-15T16:00:00+08:00')
AS_OF = NOW.date()


def seed(tmp_path, *, count=120, end='2026-12-31'):
    path = tmp_path/'calendar.db'
    # 合成源明确列出交易日，长假留空，业务代码不可自行补工作日。
    days = [date(2026, 5, 1)+timedelta(days=index) for index in range(168)]
    days = [day.isoformat() for day in days if day.weekday() < 5 and not date(2026,10,1) <= day <= date(2026,10,7)]
    days = [day for day in days if day <= end][-count:]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute('CREATE TABLE radar_calendar_cache (market TEXT PRIMARY KEY, days TEXT, coverage_start TEXT, coverage_end TEXT, fetched_at TEXT, source TEXT)')
        connection.execute('INSERT INTO radar_calendar_cache VALUES (?,?,?,?,?,?)',
            ('XSHG',json.dumps(days),'2026-05-01',end,'2026-10-14T10:00:00+08:00','synthetic:explicit:XSHG'))
    return TradingCalendar(path, refresh_enabled=False)


def test_exact_sixty_days_and_canonical_snapshot_without_writes_or_network(tmp_path, monkeypatch):
    calendar = seed(tmp_path)
    before = calendar.db_path.read_bytes()
    monkeypatch.setattr(calendar, 'fetcher', lambda: pytest.fail('不得联网'))
    monkeypatch.setattr(calendar, 'refresh', lambda: pytest.fail('不得刷新'))
    original = calendar.cached_data
    calls = []
    def read_once():
        calls.append(1)
        return original()
    monkeypatch.setattr(calendar, 'cached_data', read_once)
    result = prepare_market_window(calendar, AS_OF, now=NOW)
    assert len(calls) == 1
    assert len(result['days']) == len(set(result['days'])) == 60
    assert result['days'] == sorted(result['days'])
    assert result['days'][-1] == result['latest_completed'] == '2026-10-15'
    assert result['market'] == 'XSHG'
    assert result['version'] == 'stock-market-window-v1'
    assert result['formal_screening_enabled'] is False
    assert result['research_only'] is True
    data = original()
    assert data is not None
    snapshot = {'days':[day.isoformat() for day in data.days], 'coverage_start':data.coverage_start.isoformat(),
                'coverage_end':data.coverage_end.isoformat(),'fetched_at':data.fetched_at.isoformat(),'source':data.source}
    digest = hashlib.sha256(json.dumps(snapshot,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    assert result['calendar']['snapshot_sha256'] == digest
    assert calendar.db_path.read_bytes() == before
    assert not list(tmp_path.glob('calendar.db-*'))


def test_historical_cutoff_is_day_end_even_when_now_intraday(tmp_path):
    result = prepare_market_window(seed(tmp_path),date(2026,10,14),now=datetime.fromisoformat('2026-10-15T09:00:00+08:00'))
    assert result['latest_completed'] == '2026-10-14'
    assert result['effective_at'] == '2026-10-14T23:59:59.999999+08:00'


def test_cli_reads_real_sqlite_and_writes_envelope(tmp_path):
    calendar=seed(tmp_path)
    before=calendar.db_path.read_bytes()
    output=tmp_path/'window.json'
    response=CliRunner().invoke(market_window_command,['--calendar-db',str(calendar.db_path),'--as-of','2026-10-14','--output',str(output)])
    assert response.exit_code==0,response.output
    packet=json.loads(output.read_text(encoding='utf-8'))
    assert packet['days'][-1]=='2026-10-14'
    assert packet['research_only'] is True
    assert calendar.db_path.read_bytes()==before


def test_active_wal_commits_are_visible_without_business_writes(tmp_path, monkeypatch):
    calendar = seed(tmp_path)
    monkeypatch.setattr(calendar, 'fetcher', lambda: pytest.fail('不得联网'))
    monkeypatch.setattr(calendar, 'refresh', lambda: pytest.fail('不得刷新'))
    with closing(sqlite3.connect(calendar.db_path)) as writer:
        assert writer.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        writer.execute('PRAGMA wal_autocheckpoint=0')
        original_days = writer.execute('SELECT days FROM radar_calendar_cache').fetchone()[0]
        old_days = [day for day in json.loads(original_days) if day != '2026-10-15']
        writer.execute('UPDATE radar_calendar_cache SET days=?', (json.dumps(old_days),))
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        old = prepare_market_window(calendar, AS_OF, now=NOW)
        before_main = calendar.db_path.read_bytes()
        writer.execute("UPDATE radar_calendar_cache SET days=?, source='synthetic:new-wal:XSHG'", (original_days,))
        writer.commit()
        assert calendar.db_path.read_bytes() == before_main
        before_row = writer.execute('SELECT * FROM radar_calendar_cache').fetchone()
        result = prepare_market_window(calendar, AS_OF, now=NOW)
        assert result['latest_completed'] == '2026-10-15'
        assert old['latest_completed'] == '2026-10-14'
        assert result['calendar']['source'] == 'synthetic:new-wal:XSHG'
        assert result['calendar']['snapshot_sha256'] != old['calendar']['snapshot_sha256']
        assert writer.execute('SELECT * FROM radar_calendar_cache').fetchone() == before_row
        assert calendar.db_path.read_bytes() == before_main
