"""登记来源只读校验和历史边界。"""
import hashlib
import json
from datetime import date

from stock_robot.domains.stock.research import market_value_registry as registry

DAY = date(2026, 10, 18)


def make_registry(tmp_path, monkeypatch):
    root = tmp_path / 'stock-market-value'
    root.mkdir()
    days = [f'2026-08-{day:02d}' for day in range(1, 31)] + [f'2026-09-{day:02d}' for day in range(1, 31)]
    window = {'days': days, 'calendar': {'snapshot_sha256': 'c' * 64}}
    def write(name, value):
        data = json.dumps(value).encode()
        (root / name).write_bytes(data)
        return {'path': name, 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
    scope = write('scope.json', {})
    market_window = write('window.json', window)
    artifact = write('body.json', {}) | {'fetched_at': None, 'time_basis': 'not_recorded',
                                        'source_url': 'https://datacenter-web.eastmoney.com/api/data/v1/get'}
    manifest = {'version': 'stock-market-value-registry-v1', 'as_of': DAY.isoformat(),
                'scope': scope, 'window': market_window, 'companies': {'600900': [artifact]}}
    path = root / 'manifest.json'
    path.write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setattr(registry, 'prepare_market_window', lambda *a, **kw: window)
    monkeypatch.setattr(registry, 'evaluate_supplier_market_value', lambda **kw: {
        'symbol': kw['symbol'], 'as_of': kw['as_of'].isoformat(), 'status': 'current',
        'checks': [{'code': 'capitalization_current', 'outcome': 'passed'}], 'source': {'basis': 'supplier'}})
    return root, manifest


def test_missing_is_read_only(tmp_path):
    result = registry.load_market_value_source(tmp_path, '600900', DAY)
    assert result['status'] == 'unavailable' and not list(tmp_path.iterdir())


def test_task_snapshot_name_is_rechecked_instead_of_legacy_manifest(tmp_path, monkeypatch):
    root, _ = make_registry(tmp_path, monkeypatch)
    renamed = root / 'market-600900.json'
    (root / 'manifest.json').rename(renamed)
    result = registry._registered_load_market_value_source(tmp_path, '600900', DAY, renamed)
    assert result['status'] == 'current'


def test_current_historical_and_no_path_leak(tmp_path, monkeypatch):
    make_registry(tmp_path, monkeypatch)
    current = registry.load_market_value_source(tmp_path, '600900', DAY)
    assert current['status'] == 'current' and current['evaluation_as_of'] == DAY.isoformat()
    assert str(tmp_path) not in json.dumps(current)
    old = registry.load_market_value_source(tmp_path, '600900', date(2026, 10, 19))
    assert old['status'] == 'historical' and old['as_of'] == DAY.isoformat()
    assert old['checks'][0]['outcome'] == 'passed'
    assert registry.load_market_value_source(tmp_path, '600900', date(2026, 10, 17))['status'] == 'unavailable'


def test_manifest_change_during_evaluation_fails(tmp_path, monkeypatch):
    root, _ = make_registry(tmp_path, monkeypatch)
    def change(**kwargs):
        (root / 'manifest.json').write_text('{}')
        return {'status': 'current', 'checks': [{'outcome': 'passed'}]}
    monkeypatch.setattr(registry, 'evaluate_supplier_market_value', change)
    assert registry.load_market_value_source(tmp_path, '600900', DAY)['status'] == 'unavailable'
