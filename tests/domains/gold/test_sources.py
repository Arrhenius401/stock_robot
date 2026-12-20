"""黄金来源的真实裁切样本与语义校验回归。"""
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from stock_robot.domains.gold.models import SourceKey
from stock_robot.domains.gold.sources import (
    SourceParseError,
    parse_h10,
    parse_safe,
    parse_sge,
    parse_sina,
    parse_spdr,
    parse_treasury,
)

RESOURCES = Path(__file__).parents[2] / 'resources' / 'gold'


@pytest.fixture(autouse=True)
def isolate_source_fixtures(monkeypatch):
    # 主源裁切样本刻意短于完整请求，不能因此触发真实备源。
    for path in ("domestic_backup.fetch_domestic", "international_backup.fetch_international"):
        monkeypatch.setattr("stock_robot.domains.gold." + path, lambda *a, **kw: [])


def test_real_samples():
    assert parse_sge((RESOURCES/'sge-au9999-history.json').read_bytes())
    assert parse_sina((RESOURCES/'sina-xau-history.js').read_bytes())
    assert parse_treasury((RESOURCES/'treasury-us10y-real.xml').read_bytes())
    assert parse_h10((RESOURCES/'fed-broad-dollar.html').read_bytes())
    assert parse_h10((RESOURCES/'fed-cny-usd.html').read_bytes())
    assert parse_safe((RESOURCES/'safe-china-reserves.html').read_bytes(),2026)


def test_spdr_semantic_error_cannot_use_backup(monkeypatch):
    from stock_robot.domains.gold import sources
    monkeypatch.setattr(sources, '_xlsx_rows', lambda _: [[['Date','Tonnes of Gold (oz)'],['2026-10-23',100]]])
    monkeypatch.setattr(sources, '_openpyxl_rows', lambda _: pytest.fail('语义失败不得绕过'))
    with pytest.raises(SourceParseError):
        parse_spdr(b'bad')


def test_fetch_source_real_sample_adapters(monkeypatch, tmp_path):
    import re
    from datetime import UTC, datetime

    from stock_robot.domains.gold import sources
    now = datetime(2026, 10, 26, 12, tzinfo=UTC)
    safe = (RESOURCES/'safe-china-reserves.html').read_bytes()
    payloads = {
        'domestic': (RESOURCES/'sge-au9999-history.json').read_bytes(),
        'international': (RESOURCES/'sina-xau-history.js').read_bytes(),
        'dollar': (RESOURCES/'fed-broad-dollar.html').read_bytes(),
        'fx': (RESOURCES/'fed-cny-usd.html').read_bytes(),
        'holdings': (RESOURCES/'spdr-gld-holdings.xlsx').read_bytes(),
    }
    def fetch(url, **kwargs):
        if 'Dailyhq' in url:
            return payloads['domestic']
        if 'getGlobalFuturesDailyKLine' in url:
            return payloads['international']
        if 'treasury.gov' in url:
            match = re.search(r'field_tdr_date_value=(\d+)',url)
            assert match is not None
            year = match.group(1)
            return (RESOURCES/'treasury-us10y-real.xml').read_bytes().replace(b'2026-',f'{year}-'.encode())
        if 'jrxwtfb' in url:
            return payloads['dollar']
        if 'dat00_ch' in url:
            return payloads['fx']
        if url.endswith('/gfcbzc/'):
            return b'<a href="/safe/2026/current.html">'+ '官方储备资产（2026）'.encode()+b'</a><a href="/safe/2025/prior.html">'+'官方储备资产（2025）'.encode()+b'</a>'
        if '/safe/2025/' in url:
            return safe.replace(b'2026.',b'2025.')
        if '/safe/2026/' in url:
            return safe
        if 'api.spdrgoldshares.com' in url:
            return payloads['holdings']
        return b'<a href="https://api.spdrgoldshares.com/api/v1/historical-archive?product=gld&amp;exchange=NYSE&amp;lang=en">archive</a>'
    monkeypatch.setattr(sources,'_fetch',fetch)
    for key in payloads.keys() | {'real_yield','china_reserves'}:
        series = sources.fetch_source(cast(SourceKey,key),now.isoformat(),str(tmp_path))
        assert series['status'] == 'ok'
        assert series['bars'] or series['observations']
        assert series['parser']
    assert sources.fetch_source('dollar',now.isoformat())['published_at'].startswith('2026-10-19')
    assert not list(tmp_path.glob('*.xml'))
    assert (tmp_path / 'treasury.sqlite').is_file()
    baseline = sources.fetch_source('real_yield', now.isoformat(), str(tmp_path))['observations']
    import requests
    def offline(*args, **kwargs):
        raise requests.ConnectionError('断网')
    monkeypatch.setattr(sources, '_fetch', offline)
    year = now.year - 1
    legacy = tmp_path / f'treasury-real-{year}.xml'
    legacy.write_bytes((RESOURCES / 'treasury-us10y-real.xml').read_bytes().replace(b'2026-', f'{year}-'.encode()))
    assert sources.fetch_source('real_yield', now.isoformat(), str(tmp_path))['observations'] == baseline
    assert not legacy.exists()


def test_treasury_receipt_failure_rolls_back_and_preserves_original(tmp_path):
    from stock_robot.domains.gold.treasury_store import migrate_legacy_year, read_year

    content = (RESOURCES / 'treasury-us10y-real.xml').read_bytes()
    previous = tmp_path / 'treasury-real-2025.xml'
    previous.write_bytes(content.replace(b'2026-', b'2025-'))
    migrate_legacy_year(tmp_path, 2025, 'https://example.test/2025.xml')
    with closing(sqlite3.connect(tmp_path / 'treasury.sqlite')) as conn, conn:
        conn.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON cleanup
                        BEGIN SELECT RAISE(ABORT, 'receipt rejected'); END""")

    original = tmp_path / 'treasury-real-2026.xml'
    original.write_bytes(content)
    with pytest.raises(sqlite3.IntegrityError, match='receipt rejected'):
        migrate_legacy_year(tmp_path, 2026, 'https://example.test/2026.xml')

    assert original.read_bytes() == content
    assert read_year(tmp_path, 2026) is None
    assert read_year(tmp_path, 2025) is not None


@pytest.mark.parametrize("scenario", ["original", "replacement", "legacy"])
def test_treasury_retries_only_cleanup_after_commit(tmp_path, monkeypatch, scenario):
    from stock_robot.domains.gold import treasury_store

    original = tmp_path / 'treasury-real-2026.xml'
    original.write_bytes((RESOURCES / 'treasury-us10y-real.xml').read_bytes())
    url = 'https://example.test/2026.xml'

    def fail_cleanup(self, *args, **kwargs):
        raise PermissionError('文件被占用')

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', fail_cleanup)
        treasury_store.migrate_legacy_year(tmp_path, 2026, url)
    assert original.exists()
    saved = treasury_store.read_year(tmp_path, 2026)
    assert saved is not None

    def unexpected_publish(*args, **kwargs):
        pytest.fail('提交成功后应只重试清理')

    monkeypatch.setattr(treasury_store, 'store_year', unexpected_publish)
    if scenario == "replacement":
        replacement = tmp_path / "replacement.xml"
        replacement.write_bytes(original.read_bytes())
        replacement.replace(original)
    elif scenario == "legacy":
        with closing(sqlite3.connect(tmp_path / "treasury.sqlite")) as conn, conn:
            conn.execute("ALTER TABLE cleanup DROP COLUMN identity")
    treasury_store.migrate_legacy_year(tmp_path, 2026, url)
    assert original.exists() == (scenario != "original")
    assert treasury_store.read_year(tmp_path, 2026) == saved


def test_daily_technical_input_excludes_potential_intraday_values(monkeypatch):
    from stock_robot.domains.gold import sources
    monkeypatch.setattr(sources, '_fetch', lambda *_, **__: b'var XAU=([{\"date\":\"2026-10-23\",\"open\":100,\"high\":103,\"low\":99,\"close\":102},{\"date\":\"2026-10-26\",\"open\":102,\"high\":105,\"low\":100,\"close\":104}]);')
    result = sources.fetch_source('international', '2026-10-26T20:00:00+08:00')
    assert result['bars'][-1]['trade_date'] == '2026-10-23'
    assert any('闭合时刻' in note for note in result['notes'])
    midnight = sources.fetch_source('international', '2026-10-27T00:01:00+08:00')
    assert midnight['bars'][-1]['trade_date'] == '2026-10-23'
    monkeypatch.setattr(sources, '_fetch', lambda *_, **__: b'{"time":[["2026-10-23",100,102,99,103],["2026-10-26",102,104,100,105]]}')
    before = sources.fetch_source('domestic', '2026-10-26T14:59:00+08:00')
    after = sources.fetch_source('domestic', '2026-10-26T15:30:00+08:00')
    assert before['bars'][-1]['trade_date'] == '2026-10-23'
    assert after['bars'][-1]['trade_date'] == '2026-10-26'


@pytest.mark.parametrize('repeated', [False, True])
def test_safe_missing_middle_month_is_never_shifted(repeated):
    header = '<tr><td>项目</td>' + ''.join(f'<td>2026.{month:02d}</td>' for month in range(1,10)) + '</tr>'
    values = []
    for month in range(1,10):
        value = '' if month == 3 else str(100 + month) + ('万盎司' if repeated else '')
        values.extend([value, value] if repeated else [value])
    label = '' if repeated else '黄金（万盎司）'
    html = '<table>'+header+'<tr><td>'+label+'</td>'+''.join(f'<td>{value}</td>' for value in values)+'</tr></table>'
    points = parse_safe(html.encode(),2026)
    assert [point.observation_date.month for point in points] == [1,2,4,5,6,7,8,9]
    assert points[-1].value == 109


def test_new_treasury_year_empty_feed_keeps_prior_recent_values(monkeypatch):
    from stock_robot.domains.gold import sources
    def fetch(url, **kwargs):
        year = int(url.rsplit('=',1)[-1])
        return b'<feed />' if year == 2026 else (f'<feed><entry><NEW_DATE>{year}-12-31T00:00:00</NEW_DATE><TC_10YEAR>2.0</TC_10YEAR></entry></feed>').encode()
    monkeypatch.setattr(sources, '_fetch', fetch)
    result = sources.fetch_source('real_yield', '2026-01-01T10:00:00+08:00')
    assert result['observations'][-1]['observation_date'] == '2025-12-31'
    assert any('当前年度尚无' in note for note in result['notes'])
