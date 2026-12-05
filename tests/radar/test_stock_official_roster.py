"""官方沪深候选名录的来源范围、表格预算和只读采集回归。"""
import io
import json
from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from radar.stocks import official_roster as module

ROOT=Path(__file__).parents[1]/'resources/radar'
NOW=datetime.fromisoformat('2026-10-15T16:00:00+08:00')


def sse(board='sse_main',complete=True):
    name='sse-600900-601318-listing.json' if board=='sse_main' else 'sse-688001-listing.json'
    value=json.loads((ROOT/name).read_text(encoding='utf-8'))
    if complete:
        value['pageHelp']['total']=len(value['result'])
    return value


def body(value):
    return json.dumps(value,ensure_ascii=False).encode()


def xlsx(rows=None,headers=None):
    workbook=Workbook()
    sheet=workbook.active
    assert sheet is not None
    sheet.title='A股列表'
    sheet.append(headers or ['A股代码','A股简称','A股上市日期','所属行业','A股总股本'])
    for row in rows or [['000001','平安银行','1991-04-03','J 金融业','19,405,918,198']]:
        sheet.append(row)
    stream=io.BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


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


def test_real_sse_cropped_sample_preserves_total_and_is_partial():
    parsed=module.parse_sse_roster(body(sse(complete=False)))
    assert parsed['declared_total']==1702
    assert parsed['row_count']==2
    assert parsed['complete'] is False
    assert parsed['rows'][0]['symbol']=='600900'
    assert parsed['rows'][0]['a_listed_on']=='2003-11-18'
    assert parsed['rows'][1]['industry_source_code']=='J'
    assert 'issuer_type' not in parsed['rows'][1]
    assert parsed['rows'][0]['source_fields']['LIST_DATE']=='20031118'


def test_real_szse_dimension_a1_sample_recovers_both_rows_and_raw_shares():
    result=module.parse_szse_roster((ROOT/'szse-000001-000333-listing.xlsx').read_bytes())
    assert result['complete'] is True
    assert result['declared_total'] is None
    assert [row['symbol'] for row in result['rows']]==['000001','000333']
    assert result['rows'][0]['a_listed_on']=='1991-04-03'
    assert result['rows'][0]['industry_source_code']=='J'
    assert result['rows'][0]['source_fields']['A股总股本']=='19,405,918,198'
    assert 'company_total_shares' not in result['rows'][0]


def download(tmp_path,monkeypatch,responses,**kwargs):
    calls,waits=[],[]
    def get(url,**options):
        calls.append((url,options))
        item=responses.pop(0)
        if isinstance(item,Exception):
            raise item
        return item
    result=module.collect_stock_roster(tmp_path/'cache',as_of=NOW.date(),http_get=get,sleep=waits.append,**kwargs)
    return result,calls,waits


def responses():
    return [Response(body(sse())),Response(body(sse('sse_star'))),Response(xlsx())]


def test_all_sources_cache_and_candidate_hints_without_approval(tmp_path,monkeypatch):
    source=responses()
    refs=list(source)
    result,calls,waits=download(tmp_path,monkeypatch,source)
    assert result['universe_complete'] is True
    assert len(result['companies'])==4
    assert result['members_published']==0
    assert result['formal_screening_enabled'] is False
    assert all(item.closed for item in refs)
    assert waits==[1,1]
    assert all(call[1]['allow_redirects'] is False and call[1]['timeout']==15 and call[1]['stream'] for call in calls)
    company=next(item for item in result['companies'] if item['symbol']=='601318')
    assert company['admission_status']=='pending_verification'
    assert company['security_proposal']['payload']['issuer_type'] is None
    assert company['security_proposal']['disclosed_on']=='2026-10-15'
    assert company['research_hints'][0]['industry_source_code']=='J'
    cached,calls,_=download(tmp_path,monkeypatch,[])
    assert calls==[]
    assert all(item['status']=='cached' for item in cached['items'])
    assert cached['companies']==result['companies']


def test_429_shared_sse_host_stops_star_but_szse_continues(tmp_path,monkeypatch):
    result,calls,_=download(tmp_path,monkeypatch,[Response(status=429),Response(xlsx())])
    assert len(calls)==2
    assert [item['status'] for item in result['items']]==['source_error','source_stopped','downloaded']
    assert result['universe_complete'] is False
    assert [item['symbol'] for item in result['companies']]==['000001']


def test_historical_asof_without_that_day_cache_never_requests_current_roster(tmp_path,monkeypatch):
    result=module.collect_stock_roster(tmp_path/'cache',as_of=date(2026,10,14),http_get=lambda *a,**k:pytest.fail('不得伪造历史名录'))
    assert result['universe_complete'] is False
    assert result['companies']==[]
    assert all(item['status']=='source_error' for item in result['items'])


def test_refresh_failure_does_not_reuse_old_success_and_preserves_original_blob(tmp_path,monkeypatch):
    source=responses()
    raw=source[0].raw
    download(tmp_path,monkeypatch,source)
    result,calls,_=download(tmp_path,monkeypatch,[Response(status=400),Response(status=400),Response(status=400)],refresh=True)
    assert len(calls)==3
    assert result['companies']==[]
    assert result['universe_complete'] is False
    assert any(path.read_bytes()==raw for path in (tmp_path/'cache').glob('*.bin'))


@pytest.mark.parametrize('change',['name','formula'])
def test_szse_good_row_and_bad_row_same_code_not_selected(change):
    rows=[['000001','平安银行','1991-04-03','J 金融业','100']]
    duplicate=list(rows[0])
    if change=='name':
        duplicate[1]=''
    else:
        duplicate[4]='=1+1'
    rows.append(duplicate)
    result=module.parse_szse_roster(xlsx(rows))
    assert result['complete'] is False
    assert result['rows']==[]


def test_production_sources_use_their_own_request_contract(monkeypatch):
    seen={}
    def get(url,**kwargs):
        seen[url]=kwargs
        return Response()
    monkeypatch.setattr(module.requests,'get',get)
    for source in ('sse_main','szse_a'):
        module._download_once(module._url(source))
    assert seen[module._url('sse_main')]['headers']['Referer']=='https://www.sse.com.cn/assortment/stock/list/share/'
    assert seen[module._url('szse_a')]['headers']=={}
    assert all(value['timeout']==15 and value['allow_redirects'] is False for value in seen.values())
