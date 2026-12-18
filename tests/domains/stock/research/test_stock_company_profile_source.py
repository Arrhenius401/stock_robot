"""上市名录来源的日期与完整三周年回归。"""
import hashlib
import json
from datetime import date

import pytest

from stock_robot.domains.stock.archive.official_roster import _url
from stock_robot.domains.stock.research.company_profile_source import (
    load_company_profile_source,
)
from tests.domains.stock.archive.test_stock_official_roster import body, sse
from tests.domains.stock.research.test_stock_market_value_source import inputs

DAY = date(2026, 10, 18)


def setup_source(tmp_path, listed='20031118'):
    root = tmp_path / 'stock-company-profile'
    root.mkdir()
    args = inputs(root)
    payload = sse()
    payload['result'][0]['LIST_DATE'] = listed
    raw = body(payload)
    (root / 'roster.json').write_bytes(raw)
    manifest = {'version': 'stock-company-profile-v1', 'as_of': DAY.isoformat(),
                'scope': {'path': 'scope.json', 'sha256': args['scope_sha256'], 'bytes': args['scope_path'].stat().st_size},
                'rosters': [{'path': 'roster.json', 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                             'source': 'sse_main', 'source_url': _url('sse_main'), 'fetched_at': '2026-10-18T16:00:00+08:00'}]}
    (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    return root, manifest


@pytest.mark.parametrize(('listed','outcome'), [('20231018','passed'),('20231019','failed'),('20000229','passed')])
def test_age_boundary(tmp_path, listed, outcome):
    setup_source(tmp_path, listed)
    result = load_company_profile_source(tmp_path, '600900', DAY)
    assert result['status'] == 'current'
    assert result['checks'][0]['outcome'] == outcome
    assert result['name_match'] is True
    if listed == '20000229':
        assert result['checks'][0]['values']['third_anniversary'] == '2003-02-28'
    assert str(tmp_path) not in json.dumps(result)


def test_history_and_corruption(tmp_path):
    root, _ = setup_source(tmp_path)
    assert load_company_profile_source(tmp_path, '600900', date(2026,10,19))['status'] == 'historical'
    (root / 'roster.json').write_text('{}')
    assert load_company_profile_source(tmp_path, '600900', DAY)['status'] == 'unavailable'


def test_profile_exposes_market_identity_and_issuer_classification(tmp_path):
    setup_source(tmp_path)
    result = load_company_profile_source(tmp_path, '600900', DAY)
    identity = result['security_market']
    assert identity['status'] == 'verified'
    assert identity['exchange'] == 'SSE' and identity['security_type'] == 'ordinary_a'
    assert identity['issuer_type'] == 'ordinary' and identity['issuer_type_status'] == 'verified'
    assert identity['symbol'] == '600900'
    assert identity['source_sha256'] == result['source']['rosters'][0]['sha256']


@pytest.mark.parametrize('fetched', ['2026-10-17T08:00:00+08:00', '2026-10-19T08:00:00+08:00'])
def test_profile_fetched_outside_cutoff_cannot_be_current(tmp_path, fetched):
    root, manifest = setup_source(tmp_path)
    manifest['rosters'][0]['fetched_at'] = fetched
    (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    result = load_company_profile_source(tmp_path, '600900', DAY)
    assert result['status'] == 'historical'
    assert result['security_market']['status'] == 'historical'
