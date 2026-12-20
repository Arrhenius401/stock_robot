"""A股结构化分红规则：未知不能冒充零，来源与日期严格约束。"""
from datetime import date

import pytest

from stock_robot.domains.stock.dividend.dividend_structured import (
    evaluate_dividend_records,
)

DAY = date(2026, 10, 18)


def records():
    return [{'F001V': f'{y}年报', 'F006D': f'{y+1}-07-01', 'F012N': '8',
             'F023D': f'{y+1}-07-10'} for y in (2023, 2024, 2025)]


def secondary_records():
    return [{'SECURITY_CODE': '600900', 'REPORT_DATE': f'{y}-12-31',
             'NOTICE_DATE': f'{y+1}-07-01', 'EX_DIVIDEND_DATE': f'{y+1}-07-09',
             'PRETAX_BONUS_RMB': '8', 'ASSIGN_PROGRESS': '实施分配'} for y in (2023, 2024, 2025)]


def test_three_years_cash_dividend_uses_fiscal_year_and_actual_payment():
    result = evaluate_dividend_records('600900', DAY, records(), secondary_records())
    assert result['outcome'] == 'passed'
    assert [v['year'] for v in result['annual']] == [2023, 2024, 2025]
    assert result['financial_verified'] is False


def test_planned_but_unimplemented_dividend_stays_pending():
    from stock_robot.domains.stock.dividend.dividend_structured import (
        evaluate_dividend_absence,
    )

    cninfo = [row for row in records() if not str(row['F001V']).startswith('2025')]
    eastmoney = [{'SECURITY_CODE': '600900', 'REPORT_DATE': '2025-12-31 00:00:00',
                  'ASSIGN_PROGRESS': '董事会决议通过', 'PRETAX_BONUS_RMB': '5',
                  'NOTICE_DATE': '2026-04-01 00:00:00'}]
    result = evaluate_dividend_absence('600900', DAY, cninfo, eastmoney)
    assert result['outcome'] == 'pending_verification'
    assert next(row for row in result['annual'] if row['year'] == 2025)['outcome'] == 'pending_verification'


def test_real_cninfo_has_no_company_code_and_has_cross_source_period_conflict():
    import json
    from pathlib import Path

    from stock_robot.domains.stock.dividend.dividend_structured import (
        evaluate_cninfo_records,
    )

    root = Path(__file__).parents[3] / 'resources/radar'
    primary = json.loads((root/'cninfo-600900-dividend-history.json').read_text(encoding='utf-8'))
    secondary = json.loads((root/'eastmoney-600900-dividend-history.json').read_text(encoding='utf-8'))
    assert all('SECURITY_CODE' not in row for row in primary['records'])
    assert evaluate_cninfo_records('600900', date(2026, 11, 2), primary['records'])['outcome'] == 'passed'
    assert any(row['F001V'] == '2024三季报' and row['F006D'] == '2025-01-16' for row in primary['records'])
    assert any(row['REPORT_DATE'].startswith('2024-06-30') and row['NOTICE_DATE'].startswith('2025-01-16')
               for row in secondary['result']['data'])


@pytest.mark.parametrize('symbol', ['600900', '600036'])
def test_real_eastmoney_without_actual_payment_date_cannot_pass(symbol):
    import json
    from pathlib import Path

    path = Path(__file__).parents[3] / 'resources/radar' / f'eastmoney-{symbol}-dividend-history.json'
    sample = json.loads(path.read_text(encoding='utf-8'))
    assert evaluate_dividend_records(symbol, date(2026, 11, 2), [], sample['result']['data'])['outcome'] == 'pending_verification'


def test_dividend_task_and_source_bind_raw_artifact(tmp_path):
    import base64
    import hashlib
    import json
    from datetime import UTC, datetime

    from stock_robot.domains.radar.stocks.update_runner import StockUpdateRunner
    from stock_robot.domains.stock.dividend.dividend_collect import (
        URLS,
        VERSION,
        request_identity,
    )
    from stock_robot.domains.stock.dividend.dividend_source import load_dividend_source
    from tests.domains.stock.financial.test_stock_financial_source import environment

    research, archive, tasks, _ = environment(tmp_path)
    snapshot={'kind':'dividend_review','pool_ids':['dividend_value'],'scope_complete':True,
              'scope_as_of':DAY.isoformat(),'scope_sha256':'b'*64,'source_run_id':'scope',
              'companies':[{'symbol':'600900','name':'合成公司'}]}
    task=tasks.enqueue(kind='dividend_review',pool_ids=['dividend_value'],target_date=DAY,
                       rule_version=VERSION,snapshot=snapshot)
    source={}
    for name, payload in [('cninfo', {'resultcode': 200, 'count': 3, 'total': 3, 'records': records()})]:
        raw=json.dumps(payload).encode()
        source[name]={'version':VERSION,'source':name,'symbol':'600900','as_of':DAY.isoformat(),'url':URLS[name],
                      'status':'complete','fetched_at':datetime(2026, 10, 18, tzinfo=UTC).isoformat(),
                      'request':request_identity(name, '600900'), 'sha256':hashlib.sha256(raw).hexdigest(),
                      'raw':base64.b64encode(raw).decode('ascii')}
    collection={'version':VERSION,'symbol':'600900','as_of':DAY.isoformat(),'sources':source,'status':'complete', 'selected_provider':'cninfo'}
    runner=StockUpdateRunner(tasks,tmp_path/'cache',tmp_path/'stock-updates/artifacts',
                             dividend_collector=lambda *a,**kw:collection)
    result=runner.execute_one('isolated')
    assert result is not None
    assert result['run_id']==task['run_id'] and result['status']=='completed'
    loaded=load_dividend_source(research.db_path,'600900',DAY)
    assert loaded['status']=='current' and loaded['result']['outcome']=='passed'
    from stock_robot.domains.stock.archive.stock_admission import evaluate_store
    inputs=archive.capture_inputs(symbol='600900')
    inputs['companies'][0].update(dividend_source=loaded, dividend_as_of=DAY.isoformat())
    report=evaluate_store(research, DAY, symbol='600900', include_styles=True, dividend_sources={'600900': loaded})
    saved=archive.save_evaluation(report, inputs)
    assert saved is not None
    artifact=next(item for item in result['results'] if item['scope']=='dividend:600900')['artifact']
    from pathlib import Path
    Path(artifact['path']).write_bytes(b'corrupt')
    assert load_dividend_source(research.db_path,'600900',DAY)['status']=='invalid'
    reloaded = archive.get(saved['evaluation_id'])
    assert reloaded is not None
    assert reloaded['freshness']['current'] is False


def test_newer_unfinished_task_blocks_old_source_and_can_resume(tmp_path):
    from stock_robot.domains.radar.stocks.update_runner import StockUpdateRunner
    from stock_robot.domains.stock.dividend.dividend_collect import VERSION
    from stock_robot.domains.stock.dividend.dividend_source import load_dividend_source
    from tests.domains.stock.financial.test_stock_financial_source import environment

    research, _, tasks, clock = environment(tmp_path)
    snapshot = {'kind': 'dividend_review', 'pool_ids': ['dividend_value'], 'scope_complete': True,
                'scope_as_of': DAY.isoformat(), 'scope_sha256': 'b'*64, 'source_run_id': 'scope',
                'companies': [{'symbol': '600900', 'name': '合成公司'}]}
    old = tasks.enqueue(kind='dividend_review', pool_ids=['dividend_value'], target_date=DAY,
                        rule_version=VERSION, snapshot=snapshot)
    runner = StockUpdateRunner(tasks, tmp_path/'cache', tmp_path/'stock-updates/artifacts',
                               dividend_collector=lambda *args, **kwargs: None)
    partial = runner.execute_one('isolated')
    assert partial is not None and partial['status'] == 'partial'
    assert load_dividend_source(research.db_path, '600900', DAY)['run_id'] == old['run_id']
    resumed = tasks.resume_dividend(old['run_id'], 'dividend_value')
    assert resumed['status'] == 'queued' and resumed['input_snapshot'] == old['input_snapshot']
    partial = runner.execute_one('isolated')
    assert partial is not None and len(partial['results']) == 2
    from datetime import timedelta
    clock[0] += timedelta(seconds=1)
    snapshot['pool_ids'] = ['growth_trend']
    newer = tasks.enqueue(kind='dividend_review', pool_ids=['growth_trend'], target_date=DAY,
                          rule_version=VERSION, snapshot=snapshot)
    selected = load_dividend_source(research.db_path, '600900', DAY)
    assert selected['run_id'] == newer['run_id'] and selected['status'] == 'not_attempted'


def test_dividend_source_reaches_red_branch_without_fake_review():
    from stock_robot.domains.stock.archive.admission import evaluate_common_admission
    from stock_robot.domains.stock.screening.style import evaluate_stock_styles
    from tests.domains.stock.screening.test_stock_style import (
        AS_OF,
        WINDOW,
        check,
        facts,
    )

    evidence = [row for row in facts() if row['kind'] != 'style_dividend_history']
    common = evaluate_common_admission('600900', evidence, AS_OF, market_window=WINDOW)
    source = {'symbol': '600900', 'evaluation_as_of': AS_OF.isoformat(), 'as_of': AS_OF.isoformat(),
              'status': 'current', 'result': {'outcome': 'passed', 'annual': []}}
    common['dividend_source'] = source
    result = evaluate_stock_styles('600900', evidence, AS_OF, market_window=WINDOW, common_result=common)
    assert check(result['pools']['dividend_value'], 'dividend_history')['outcome'] == 'passed'
    assert result['formal_screening_enabled'] is False
    source['status'] = 'historical'
    assert check(evaluate_stock_styles('600900', evidence, AS_OF, market_window=WINDOW,
                                      common_result=common)['pools']['dividend_value'],
                 'dividend_history')['outcome'] == 'pending_verification'


def test_incomplete_eastmoney_falls_back_to_cninfo(tmp_path):
    import json

    from stock_robot.domains.stock.dividend.dividend_collect import (
        collect_dividend,
        verify_collection,
    )

    calls = []
    def fetch(source, symbol):
        calls.append(source)
        if source == 'eastmoney_page':
            return 200, json.dumps({'fhyx': []}).encode()
        if source == 'eastmoney':
            return 200, json.dumps({'success': True, 'result': {'pages': 1, 'count': 0, 'data': []}}).encode()
        rows = records()
        return 200, json.dumps({'resultcode': 200, 'count': len(rows), 'total': len(rows), 'records': rows}).encode()
    result = collect_dividend('600900', DAY, tmp_path, fetch=fetch, sleep=lambda _: None)
    assert calls == ['eastmoney_page', 'eastmoney', 'cninfo']
    assert result['selected_provider'] == 'cninfo'
    assert verify_collection(result, '600900', DAY)['identity_basis'] == 'request_code'
