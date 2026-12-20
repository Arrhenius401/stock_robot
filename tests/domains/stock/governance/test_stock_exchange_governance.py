"""交易所监管列表仅作为采集时点研究线索。"""
import hashlib
import json
from datetime import datetime

from stock_robot.domains.stock.archive.admission import _BJ


def today():
    return datetime.now(_BJ).date()


def sse_page(rows, total=None, page=1, pages=1):
    payload = {'pageHelp': {'data': rows, 'total': len(rows) if total is None else total,
                            'pageCount': pages, 'pageNo': page}}
    return ('probe(' + json.dumps(payload, ensure_ascii=False) + ')').encode()


def szse_page(rows, total=None, page=1, pages=1):
    payload = [{'metadata': {'recordcount': len(rows) if total is None else total,
                             'pagecount': pages, 'pageno': page}, 'data': rows}]
    return json.dumps(payload, ensure_ascii=False).encode()


def sample():
    sse = [{'stockcode': '600000', 'docId': '1_28_10010', 'docTitle': '关于A公司的监管工作函',
            'createTime': '2026-11-02 19:07:19', 'extWTFL': '监管工作函', 'extTeacher': '上市公司',
            'docURL': 'www.sse.com.cn/disclosure/a.doc'},
           {'stockcode': '600001', 'docId': '2_28_10010', 'docTitle': '关于对B公司予以监管关注的决定',
            'createTime': '2026-10-30 21:15:08', 'extWTFL': '监管关注', 'extTeacher': '上市公司,董秘',
            'docURL': 'www.sse.com.cn/disclosure/b.doc'}]
    measure = [{'gkxx_gsdm': '000001', 'gkxx_gsjc': '平安银行', 'gkxx_gdrq': '2026-11-06',
                'gkxx_jgcs': '监管工作函', 'gkxx_sjdx': '上市公司<br/>董监高',
                'hjnr': "<a href='javascript:void(0)' encode-open='/UpFiles/a.pdf'>详细</a>"}]
    discipline = [{'xx_gsdm': '000002', 'jc_gsjc': '万科A', 'xx_fwrq': '2026-11-06',
                   'xx_cflb': '通报批评', 'xx_bt': '纪律处分决定', 'ck': "<a encode-open='/UpFiles/b.pdf'>查看</a>"}]
    return sse, measure, discipline


def fake_fetch(sse_rows, measure_rows, discipline_rows, calls=None, sse_pages=None, measure_pages=None):
    def fetch(url, params, referer):
        if calls is not None:
            calls.append((url, dict(params)))
        if 'sse.com.cn' in url:
            if sse_pages is not None:
                page = int(params['pageHelp.pageNo'])
                return 200, sse_page(sse_pages[page], total=sum(len(v) for v in sse_pages.values()),
                                     page=page, pages=len(sse_pages))
            return 200, sse_page(sse_rows, total=len(sse_rows), pages=1)
        if params.get('CATALOGID') == '1800_jgxxgk_snapshot':
            if measure_pages is not None:
                page = int(params['PAGENO'])
                return 200, szse_page(measure_pages[page], total=sum(len(v) for v in measure_pages.values()),
                                      page=page, pages=len(measure_pages))
            return 200, szse_page(measure_rows, total=len(measure_rows), pages=1)
        return 200, szse_page(discipline_rows, total=len(discipline_rows), pages=1)
    return fetch


def save_index(root, index):
    raw = json.dumps(index, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    (root / 'index.json').write_bytes(raw)
    manifest = json.loads((root / 'manifest.json').read_bytes())
    manifest['index'] = {'path': 'index.json', 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    manifest['records'] = index['records']
    manifest['unmatched'] = index['unmatched']
    manifest['invalid'] = index['invalid']
    (root / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding='utf-8')


def legacy_snapshot(root):
    index = json.loads((root / 'index.json').read_bytes())
    index['version'] = 'exchange-governance-v1'
    for rows in index['symbols'].values():
        for row in rows:
            if row.get('measure_type') == '监管关注':
                row['measure_category'] = 'work_letter'
    save_index(root, index)
    manifest = json.loads((root / 'manifest.json').read_bytes())
    manifest['version'] = 'exchange-governance-v1'
    (root / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding='utf-8')


def test_collect_and_load_clues(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
        load_exchange_governance_source,
    )

    calls = []
    day = today()
    result = collect_exchange_governance(tmp_path, fetch=fake_fetch(*sample(), calls=calls), sleep=lambda _: None)
    assert result['status'] == 'complete' and result['records'] == 4
    assert result['sources']['sse'] == {'declared_total': 2, 'received': 2, 'dropped': 0}
    assert len(calls) == 3
    sse = load_exchange_governance_source(tmp_path, '600000', day)
    assert sse['status'] == 'current' and sse['observation'] == 'observed'
    assert sse['records'][0]['measure_type'] == '监管工作函'
    assert sse['records'][0]['measure_category'] == 'work_letter'
    assert sse['records'][0]['url'] == 'https://www.sse.com.cn/disclosure/a.doc'
    assert len(sse['records'][0]['page_sha256']) == 64
    assert sse['manifest_sha256'] and sse['index_sha256']
    assert sse['coverage']['sse']['raw_received'] == 2
    measure = load_exchange_governance_source(tmp_path, '000001', day)
    assert measure['records'][0]['source'] == 'szse_measure'
    assert measure['records'][0]['object'] == '上市公司/董监高'
    assert measure['records'][0]['url'] == 'https://www.szse.cn/UpFiles/a.pdf'
    assert measure['records'][0]['measure_category'] == 'work_letter'
    discipline = load_exchange_governance_source(tmp_path, '000002', day)
    assert discipline['records'][0]['measure_type'] == '通报批评'
    assert discipline['records'][0]['measure_category'] == 'discipline'
    assert load_exchange_governance_source(tmp_path, '600002', day)['observation'] == 'not_observed'


def test_total_mismatch_rejected(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
    )

    sse, measure, discipline = sample()

    def fetch(url, params, referer):
        if 'sse.com.cn' in url:
            return 200, sse_page(sse, total=3, pages=1)
        return 200, szse_page(measure if params.get('CATALOGID') == '1800_jgxxgk_snapshot' else discipline)

    assert collect_exchange_governance(tmp_path, fetch=fetch, sleep=lambda _: None)['status'] == 'failed'


def test_cross_page_duplicate_rejected(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
    )

    sse, measure, discipline = sample()
    result = collect_exchange_governance(tmp_path,
                                         fetch=fake_fetch(sse, measure, discipline, sse_pages={1: [sse[0]], 2: [sse[0]]}),
                                         sleep=lambda _: None)
    assert result['status'] == 'failed'


def test_measure_categories_are_conservative(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
        load_exchange_governance_source,
    )

    sse, measure, discipline = sample()
    sse = [*sse, {'stockcode': '600002', 'docId': '3_28_10010', 'docTitle': '纪律处分决定',
                  'createTime': '2026-11-02 19:07:19', 'extWTFL': '公开谴责', 'extTeacher': '上市公司'}]
    collect_exchange_governance(tmp_path, fetch=fake_fetch(sse, measure, discipline), sleep=lambda _: None)
    day = today()
    assert load_exchange_governance_source(tmp_path, '600000', day)['records'][0]['measure_category'] == 'work_letter'
    assert load_exchange_governance_source(tmp_path, '600001', day)['records'][0]['measure_category'] == 'regulatory_measure'
    assert load_exchange_governance_source(tmp_path, '600002', day)['records'][0]['measure_category'] == 'discipline'


def test_failed_refresh_keeps_old_snapshot(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
        load_exchange_governance_source,
    )

    collect_exchange_governance(tmp_path, fetch=fake_fetch(*sample()), sleep=lambda _: None)
    root = tmp_path / 'stock-exchange-governance'
    before = (root / 'manifest.json').read_bytes()
    failed = collect_exchange_governance(tmp_path, fetch=lambda url, params, referer: (500, b''), sleep=lambda _: None)
    assert failed['status'] == 'failed'
    assert failed['staged']
    assert (root / 'manifest.json').read_bytes() == before
    assert load_exchange_governance_source(tmp_path, '600000', today())['status'] == 'current'


def test_resume_only_fetches_missing_pages(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
    )

    sse, measure, discipline = sample()
    pages = {1: [sse[0]], 2: [sse[1]], 3: [{'stockcode': '600002', 'docId': 'third',
                                           'docTitle': '第三页样本', 'createTime': '2026-11-03 10:00:00',
                                           'extWTFL': '监管工作函', 'extTeacher': '上市公司'}]}
    total = sum(len(value) for value in pages.values())
    state = {'fail': 3}
    first: list[int] = []

    def fetch(url, params, referer):
        if 'sse.com.cn' not in url:
            return 200, szse_page(measure if params.get('CATALOGID') == '1800_jgxxgk_snapshot' else discipline)
        page = int(params['pageHelp.pageNo'])
        if state['fail'] == page:
            return 500, b''
        return 200, sse_page(pages[page], total=total, page=page, pages=3)

    def track(url, params, referer):
        if 'sse.com.cn' in url:
            first.append(int(params['pageHelp.pageNo']))
        return fetch(url, params, referer)

    failed = collect_exchange_governance(tmp_path, fetch=track, sleep=lambda _: None)
    assert failed['status'] == 'failed'
    assert first == [1, 2, 3]

    state['fail'] = 0
    second: list[int] = []

    def retry(url, params, referer):
        if 'sse.com.cn' in url:
            second.append(int(params['pageHelp.pageNo']))
        return fetch(url, params, referer)

    result = collect_exchange_governance(tmp_path, fetch=retry, sleep=lambda _: None)
    assert result['status'] == 'complete'
    assert second == [1, 3]


def test_load_rejects_any_tampered_page(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
        load_exchange_governance_source,
    )

    collect_exchange_governance(tmp_path, fetch=fake_fetch(*sample()), sleep=lambda _: None)
    root = tmp_path / 'stock-exchange-governance'
    (root / 'sse-001.json').write_bytes(b'{}')
    assert load_exchange_governance_source(tmp_path, '600000', today())['status'] == 'unavailable'
    assert load_exchange_governance_source(tmp_path, '000001', today())['status'] == 'unavailable'


def test_legacy_snapshot_rebuild_preserves_capture_time_and_fixes_category(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        VERSION,
        collect_exchange_governance,
        load_exchange_governance_source,
        rebuild_exchange_governance_index,
        verify_exchange_governance,
    )

    collect_exchange_governance(tmp_path, fetch=fake_fetch(*sample()), sleep=lambda _: None)
    root = tmp_path / 'stock-exchange-governance'
    fetched_at = json.loads((root / 'manifest.json').read_bytes())['fetched_at']
    legacy_snapshot(root)
    assert load_exchange_governance_source(tmp_path, '600001', today())['status'] == 'unavailable'
    result = rebuild_exchange_governance_index(tmp_path)
    assert result['status'] == 'rebuilt' and result['from_version'] == 'exchange-governance-v1'
    manifest = json.loads((root / 'manifest.json').read_bytes())
    assert manifest['version'] == VERSION and manifest['fetched_at'] == fetched_at
    assert manifest['as_of'] == result['as_of']
    assert verify_exchange_governance(tmp_path)['status'] == 'current'
    clue = load_exchange_governance_source(tmp_path, '600001', today())
    assert clue['records'][0]['measure_category'] == 'regulatory_measure'
    assert clue['fetched_at'] == fetched_at


def test_page_files_and_manifest_are_hash_bound(tmp_path):
    from stock_robot.domains.stock.governance.exchange_governance import (
        collect_exchange_governance,
    )

    collect_exchange_governance(tmp_path, fetch=fake_fetch(*sample()), sleep=lambda _: None)
    root = tmp_path / 'stock-exchange-governance'
    manifest = json.loads((root / 'manifest.json').read_bytes())
    assert manifest['status'] == 'complete' and manifest['records'] == 4
    for source in manifest['sources'].values():
        for page in source['pages']:
            assert hashlib.sha256((root / page['path']).read_bytes()).hexdigest() == page['sha256']
