"""官方股本变动双日期、未知单位及有预算原文采集回归。"""
import json
from datetime import date, datetime
from pathlib import Path

import pytest

from stock_robot.domains.stock.financial import capital_history as module

ROOT=Path(__file__).parents[3]/'resources/radar'
NOW=datetime.fromisoformat('2026-10-15T16:00:00+08:00')
START=date(1990,1,1)
AS_OF=NOW.date()


def sample(symbol='600900',complete=True):
    value=json.loads((ROOT/f'cninfo-{symbol}-capital-history.json').read_text(encoding='utf-8'))
    if complete:
        value['count']=value['total']=len(value['records'])
    return value


def body(value):
    return json.dumps(value,ensure_ascii=False).encode()


def parse(value=None,symbol='600900',as_of=AS_OF,start=START):
    return module.parse_capital_history(body(sample(symbol) if value is None else value),symbol,as_of=as_of,start_date=start)


class Response:
    def __init__(self,raw=b'',status=200):
        self.raw,self.status_code,self.closed=raw,status,False
    def iter_content(self,chunk_size):
        yield self.raw
    def close(self):
        self.closed=True


@pytest.fixture(autouse=True)
def stable_clock(monkeypatch):
    monkeypatch.setattr(module,'_now',lambda:NOW)


@pytest.mark.parametrize('symbol,total',[('600900',69),('601318',52)])
def test_cropped_real_sample_keeps_unknown_units_and_real_total(symbol,total):
    result=parse(sample(symbol,False),symbol)
    assert result['complete'] is False
    assert result['declared_total']==total
    assert result['row_count']==3
    assert result['unit'] is None
    assert result['unit_verified'] is False
    assert result['all_share_classes_verified'] is False
    assert 'capitalization_fact' not in result
    assert all('source_fields' in row and 'announced_on' in row and 'effective_on' in row for row in result['rows'])
    assert result['rows'][0]['source_fields']['F003N']==sample(symbol)['records'][0]['F003N']
    assert result['rows'][0]['source_numeric_tokens']['F003N']


@pytest.mark.parametrize('change',['late_announcement','late_effective','before_start','bad_date','identity'])
def test_both_dates_and_identity_enforced_without_future_leak(change):
    value=sample()
    first=value['records'][0]
    if change=='late_announcement':
        first['DECLAREDATE']='2026-10-16'
    elif change=='late_effective':
        first['VARYDATE']='2026-10-16'
    elif change=='before_start':
        first['VARYDATE']='1989-12-31'
    elif change=='bad_date':
        first['DECLAREDATE']='2026-02-30'
    else:
        first['SECCODE']='000333'
    result=parse(value)
    assert len(result['rows'])==2
    assert len(result['excluded_rows'])==1
    assert result['excluded_rows'][0]['reasons']
    if change in ('bad_date','identity'):
        assert result['complete'] is False


def collect(tmp_path,monkeypatch,responses,**kwargs):
    calls,waits=[],[]
    def post(url,**options):
        calls.append((url,options))
        response=responses.pop(0)
        if isinstance(response,Exception):
            raise response
        return response
    result=module.collect_capital_history([{'symbol':'600900'},{'symbol':'601318'}],tmp_path/'cache',as_of=NOW.date(),http_post=post,sleep=waits.append,**kwargs)
    return result,calls,waits


def responses():
    return [Response(body(sample())),Response(body(sample('601318')))]


def test_download_cache_and_double_date_research_only(tmp_path,monkeypatch):
    refs = responses()
    pending = iter(refs)
    calls, waits, operations = [], [], []

    def post(url, **options):
        calls.append(options)
        return next(pending)

    def bounded(module_name, function, *, args, kwargs=None, timeout):
        assert module_name == module.__name__
        assert timeout == 15
        operations.append(function)
        if function == '_post_once':
            return module._post_once(*args)
        assert function == 'parse_capital_history'
        return module.parse_capital_history(*args, **(kwargs or {}))

    monkeypatch.setattr(module.requests, 'post', post)
    monkeypatch.setattr(module, 'bounded_provider_call', bounded)
    companies = [{'symbol': '600900'}, {'symbol': '601318'}]
    cache = tmp_path / 'cache'
    result = module.collect_capital_history(companies, cache, as_of=AS_OF, sleep=waits.append)
    assert [item['status'] for item in result['items']]==['downloaded','downloaded']
    assert result['status']=='complete'
    assert result['unit_verified'] is False
    assert result['members_published']==0
    assert result['formal_screening_enabled'] is False
    assert result['point_in_time_verified'] is False
    assert all(response.closed for response in refs)
    assert waits==[1]
    assert all(options['timeout'] == 15 and options['allow_redirects'] is False and options['stream']
               for options in calls)
    assert calls[0]['params'] == {'scode': '600900', 'sdate': '1990-01-01', 'edate': '2026-10-15'}
    assert operations == ['_post_once', 'parse_capital_history'] * 2
    assert 'Accept-Enckey' not in json.dumps(result, allow_nan=False)
    calls.clear()
    cached = module.collect_capital_history(companies, cache, as_of=AS_OF, sleep=lambda _: None)
    assert calls == []
    assert all(item['status']=='cached' for item in cached['items'])
    assert cached['items'][0]['rows']==result['items'][0]['rows']


@pytest.mark.parametrize('status',[401, 429])
def test_permissions_and_rate_limit_stop_source_no_retries(tmp_path,monkeypatch,status):
    response=Response(status=status)
    result,calls,_=collect(tmp_path,monkeypatch,[response])
    assert len(calls)==1
    assert response.closed
    assert [item['status'] for item in result['items']]==['source_error','source_stopped']


@pytest.mark.parametrize('failure', ['http', 'incomplete'])
def test_refresh_failure_preserves_success_index_and_capture(tmp_path, monkeypatch, failure):
    first, _, _ = collect(tmp_path, monkeypatch, responses())
    manifests = {path: path.read_bytes() for path in (tmp_path / 'cache').glob('*.json')}
    bad = [Response(status=400), Response(status=400)] if failure == 'http' else [
        Response(body(sample('600900', complete=False))), Response(body(sample('601318', complete=False)))]
    failed, _, _ = collect(tmp_path, monkeypatch, bad, refresh=True)
    assert all(item['complete'] is False for item in failed['items'])
    for path, before in manifests.items():
        assert path.read_bytes() == before
        assert json.loads(path.with_suffix('.attempt').read_bytes())['status'] in {'source_error', 'partial'}
    cached, calls, _ = collect(tmp_path, monkeypatch, [])
    assert calls == [] and all(item['status'] == 'cached' for item in cached['items'])
    assert [item['fetched_at'] for item in cached['items']] == [item['fetched_at'] for item in first['items']]


def test_declared_count_mismatch_is_partial_even_when_transport_succeeds(tmp_path, monkeypatch):
    raw = sample('600900')
    raw['count'] = raw['count'] + 1
    result, calls, _ = collect(tmp_path, monkeypatch, [Response(body(raw)), Response(body(sample('601318')))])
    assert len(calls) == 2
    assert result['items'][0]['status'] == 'downloaded'
    assert result['items'][0]['complete'] is False
    assert result['status'] == 'partial'
