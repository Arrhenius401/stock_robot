"""原始新浪日线适配器：合成HTTP与裁切真实样本回归。"""
import hashlib
import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from stock_robot.domains.stock.research import market_history as module

NOW=datetime.fromisoformat('2026-10-15T16:00:00+08:00')
WINDOW=[date(2026,8,17)+timedelta(days=i) for i in range(60)]
BODY=b'var KLC_K2_sh600900="synthetic-payload";'


def decoded():
    return [{'date':day.isoformat()+'T00:00:00.000Z','open':10,'high':12,'low':9,'close':11,
             'volume':100,'amount':1000,'postVol':2,'postAmt':22} for day in WINDOW]


class Response:
    def __init__(self,status=200,body=BODY):
        self.status_code=status
        self.body=body
        self.closed=False
    def iter_content(self,chunk_size):
        yield self.body
    def close(self):
        self.closed=True


@pytest.fixture(autouse=True)
def stable_clock(monkeypatch):
    monkeypatch.setattr(module,'_now',lambda:NOW)


def test_full_window_preserves_raw_post_fields_and_decimal_amounts():
    data=decoded()
    original=deepcopy(data)
    result=module.parse_sina_history(BODY,'600900',WINDOW,decoder=lambda *args:data)
    assert result['window_complete'] is True
    assert result['missing_dates']==[]
    assert len(result['rows'])==60
    assert result['rows'][0]['amount_yuan']=='1000'
    assert result['rows'][0]['postVol']==2
    assert result['rows'][0]['postAmt']==22
    assert result['rows'][0]['raw']==data[0]
    assert result['price_basis']=='unadjusted'
    assert result['amount_basis']=='source_raw_turnover'
    assert result['financial_verified'] is False
    assert data==original


def test_real_sample_only_covers_last_three_without_backfill():
    sample=json.loads((Path(__file__).parents[3]/'resources/radar/sina-600900-2026-daily-sample.json').read_text(encoding='utf-8'))
    result=module.parse_sina_history(BODY,'600900',WINDOW,decoder=lambda *args:sample)
    assert len(result['rows'])==3
    assert len(result['missing_dates'])==57
    assert result['rows'][-1]['amount_yuan']=='4072104696'


def collect(tmp_path,monkeypatch,responses,**kwargs):
    seen=[]
    waits=[]
    monkeypatch.setattr(module,'decode_sina_body',lambda *a:decoded())
    def get(url,**options):
        seen.append((url,options))
        value=responses.pop(0)
        if isinstance(value,Exception):
            raise value
        return value
    result=module.collect_stock_history([{'symbol':'600900'}],WINDOW,tmp_path/'cache',as_of=NOW.date(),http_get=get,sleep=waits.append,**kwargs)
    return result,seen,waits


def test_download_cache_reparse_and_refresh_preserves_old_blob(tmp_path,monkeypatch):
    response = Response()
    replacement = Response(body=b'var KLC_K2_sh600900="new";')
    pending = iter((response, replacement))
    calls = []
    downloads = []

    def get(url, **options):
        calls.append((url, options))
        return next(pending)

    def bounded(module_name, function, *, args, timeout):
        assert module_name == module.__name__ and function == '_download_once'
        assert timeout == 15
        downloads.append(args)
        return module._download_once(*args)

    monkeypatch.setattr(module.requests, 'get', get)
    monkeypatch.setattr(module, 'bounded_provider_call', bounded)
    monkeypatch.setattr(module, 'decode_sina_body', lambda *args: decoded())
    companies = [{'symbol': '600900'}]
    cache = tmp_path / 'cache'
    result = module.collect_stock_history(companies, WINDOW, cache, as_of=NOW.date())
    item=result['items'][0]
    assert item['status']=='downloaded'
    assert item['liquidity_fact']['payload']['scope']=='a_share_raw_turnover'
    assert item['liquidity_fact']['disclosed_on']=='2026-10-15'
    assert calls == [(module.sina_url('600900'), {'timeout': 15, 'stream': True, 'allow_redirects': False})]
    assert response.closed
    assert downloads == [(module.sina_url('600900'),)]
    calls.clear()
    cached = module.collect_stock_history(companies, WINDOW, cache, as_of=NOW.date())
    assert cached['items'][0]['status']=='cached'
    assert calls == [] and len(downloads) == 1
    refreshed = module.collect_stock_history(companies, WINDOW, cache, as_of=NOW.date(), refresh=True)
    assert refreshed['items'][0]['status']=='downloaded'
    assert len(downloads) == 2 and replacement.closed
    assert (tmp_path/'cache'/f'{hashlib.sha256(BODY).hexdigest()}.js').is_file()
    assert (tmp_path/'cache'/f'{hashlib.sha256(replacement.body).hexdigest()}.js').is_file()


def test_source_429_stops_following_companies_and_does_not_retry(tmp_path,monkeypatch):
    monkeypatch.setattr(module,'decode_sina_body',lambda *a:decoded())
    calls=[]
    response=Response(429)
    def get(*args,**kwargs):
        calls.append(1)
        return response
    result=module.collect_stock_history([{'symbol':'600900'},{'symbol':'000333'}],WINDOW,tmp_path/'cache',as_of=NOW.date(),http_get=get,sleep=lambda _:None)
    assert len(calls)==1
    assert response.closed
    assert [item['status'] for item in result['items']]==['source_error','source_stopped']
    assert result['status']=='partial'


@pytest.mark.parametrize('failure', ['http', 'incomplete'])
def test_refresh_failure_preserves_success_index_and_original_capture(tmp_path, monkeypatch, failure):
    first, _, _ = collect(tmp_path, monkeypatch, [Response()])
    manifest = next((tmp_path / 'cache').glob('*.json'))
    before = manifest.read_bytes()
    if failure == 'http':
        response = Response(status=400)
    else:
        response = Response(body=b'var KLC_K2_sh600900="partial";')
        monkeypatch.setattr(module, 'decode_sina_body', lambda *args: decoded()[:-1])
    failed = module.collect_stock_history([{'symbol': '600900'}], WINDOW, tmp_path / 'cache', as_of=NOW.date(),
                                         http_get=lambda *args, **kwargs: response, sleep=lambda _: None, refresh=True)
    assert 'liquidity_fact' not in failed['items'][0]
    assert manifest.read_bytes() == before
    attempt = json.loads(manifest.with_suffix('.attempt').read_bytes())
    assert attempt['status'] in {'source_error', 'partial'}
    monkeypatch.setattr(module, 'decode_sina_body', lambda *args: decoded())
    cached, calls, _ = collect(tmp_path, monkeypatch, [])
    assert calls == [] and cached['items'][0]['status'] == 'cached'
    assert cached['items'][0]['fetched_at'] == first['items'][0]['fetched_at']


def test_decoder_data_string_cannot_be_executed_as_server_code(monkeypatch):
    payload='"; globalThis.compromised=true; //'
    raw=('var KLC_K2_sh600900='+json.dumps(payload)+';').encode()
    calls=[]
    monkeypatch.setattr(module,'bounded_provider_call',lambda *a,**k:calls.append(k['args']) or [])
    assert module.decode_sina_body(raw,'600900')==[]
    assert calls==[(payload,)]


@pytest.mark.parametrize('suffix',[
    b'/* unfinished',
    b'/* one */ alert(1)',
    b'/* one /* nested */',
])
def test_malformed_or_executable_tail_after_comment_rejected(suffix,monkeypatch):
    monkeypatch.setattr(module,'bounded_provider_call',lambda *a,**k:pytest.fail('不可执行错误尾注释'))
    with pytest.raises(ValueError):
        module.decode_sina_body(BODY+suffix,'600900')


def test_cache_reads_use_explicit_maximum_lengths(tmp_path,monkeypatch):
    collect(tmp_path,monkeypatch,[Response()])
    original=Path.open
    budgets=[]
    class Reader:
        def __init__(self,handle,suffix):
            self.handle,self.suffix=handle,suffix
        def __enter__(self):
            return self
        def __exit__(self,*args):
            self.handle.close()
        def read(self,size=-1):
            budgets.append((self.suffix,size))
            assert size>0
            return self.handle.read(size)
    def open_cache(path,*args,**kwargs):
        handle=original(path,*args,**kwargs)
        return Reader(handle,path.suffix) if args and args[0]=='rb' else handle
    monkeypatch.setattr(Path,'open',open_cache)
    result,calls,_=collect(tmp_path,monkeypatch,[])
    assert calls==[]
    assert result['items'][0]['status']=='cached'
    assert ('.json',65537) in budgets
    assert ('.js',4*1024*1024+1) in budgets
