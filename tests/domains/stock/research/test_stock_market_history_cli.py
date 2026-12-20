"""股票原始日线命令的输入保护与研究输出，使用合成请求。"""
import json
from datetime import date, timedelta

import pytest
from click.testing import CliRunner

from stock_robot.cli import main
from stock_robot.domains.stock.research import stock_market_history

AS_OF = date(2026, 10, 15)


def inputs(tmp_path):
    source = tmp_path / 'companies.json'
    source.write_text('[{"symbol":"600900","name":"合成公司"}]', encoding='utf-8')
    window = tmp_path / 'window.json'
    window.write_text(json.dumps([(AS_OF-timedelta(days=59-i)).isoformat() for i in range(60)]), encoding='utf-8')
    return source, window


def args(source, window, cache, output):
    return ['--input', str(source), '--market-window', str(window), '--as-of', AS_OF.isoformat(),
            '--cache-dir', str(cache), '--output', str(output)]


def test_command_exports_research_trace_without_touching_database(tmp_path, monkeypatch):
    source, window = inputs(tmp_path)
    cache, output = tmp_path/'cache', tmp_path/'result.json'
    database = tmp_path/'research.db'
    database.write_bytes(b'untouched synthetic database sentinel')
    seen = []
    def collect(companies, days, root, **kwargs):
        seen.append((companies, days, root, kwargs))
        return {'status':'partial', 'items':[{'symbol':'600900', 'status':'source_error'}],
                'research_only':True, 'formal_screening_enabled':False, 'financial_verified':False}
    monkeypatch.setattr(stock_market_history, 'collect_stock_history', collect)
    result = CliRunner().invoke(main, ['radar', 'stock-market-history', *args(source, window, cache, output), '--refresh'])
    assert result.exit_code == 0, result.output
    assert len(seen) == 1 and len(seen[0][1]) == 60
    assert seen[0][3]['as_of'] == AS_OF and seen[0][3]['refresh'] is True
    exported = json.loads(output.read_text(encoding='utf-8'))
    assert exported['status'] == 'partial'
    assert exported['input_source']['sha256'] and exported['market_window_source']['sha256']
    assert exported['formal_screening_enabled'] is False
    assert database.read_bytes() == b'untouched synthetic database sentinel'


def test_rejects_overwriting_market_window_before_collection(tmp_path, monkeypatch):
    source, window = inputs(tmp_path)
    before = window.read_bytes()
    cache = tmp_path / 'cache'
    monkeypatch.setattr(stock_market_history, 'collect_stock_history', lambda *a, **k: pytest.fail('不得采集'))

    result = CliRunner().invoke(main, ['radar', 'stock-market-history', *args(source, window, cache, window)])

    assert result.exit_code != 0
    assert window.read_bytes() == before
    assert not cache.exists()
