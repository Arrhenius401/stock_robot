"""股本研究命令验证输入保护、日期边界与无数据库副作用。"""
import json
from datetime import date

import pytest
from click.testing import CliRunner

from stock_robot.cli import main
from stock_robot.domains.stock.financial import stock_capital_history

AS_OF = date(2026, 10, 15)


def arguments(tmp_path):
    source = tmp_path/'companies.json'
    source.write_text('[{"symbol":"600900"},{"symbol":"601318"}]', encoding='utf-8')
    cache, output = tmp_path/'cache', tmp_path/'output.json'
    return source, cache, output


def invoke(source, cache, output, *extra):
    return CliRunner().invoke(main, ['radar', 'stock-capital-history', '--input', str(source), '--as-of', AS_OF.isoformat(),
        '--cache-dir', str(cache), '--output', str(output), *extra])


def test_export_passes_explicit_range_and_retains_trace_without_database_changes(tmp_path, monkeypatch):
    source, cache, output = arguments(tmp_path)
    sentinel = tmp_path/'research.db'
    sentinel.write_bytes(b'no database operation')
    seen = []
    def collect(companies, directory, **kwargs):
        seen.append((companies, directory, kwargs))
        return {'status':'partial', 'items':[], 'unit_verified':False,
                'all_share_classes_verified':False, 'formal_screening_enabled':False, 'members_published':0}
    monkeypatch.setattr(stock_capital_history, 'collect_capital_history', collect)
    result = invoke(source, cache, output, '--start-date', '2000-01-01', '--refresh')
    assert result.exit_code == 0, result.output
    assert seen == [([{'symbol':'600900'}, {'symbol':'601318'}], cache,
        {'as_of':AS_OF, 'start_date':date(2000,1,1), 'refresh':True})]
    value = json.loads(output.read_text(encoding='utf-8'))
    assert value['input_source']['sha256']
    assert value['unit_verified'] is False and value['members_published'] == 0
    assert sentinel.read_bytes() == b'no database operation'


def test_rejects_overwriting_input_before_collection(tmp_path, monkeypatch):
    source, cache, _ = arguments(tmp_path)
    before = source.read_bytes()
    monkeypatch.setattr(stock_capital_history, 'collect_capital_history', lambda *a, **k: pytest.fail('不得采集'))

    result = invoke(source, cache, source)

    assert result.exit_code != 0
    assert source.read_bytes() == before
    assert not cache.exists()
