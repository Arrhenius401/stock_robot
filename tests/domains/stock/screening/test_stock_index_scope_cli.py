"""指数初筛命令的可复用入口与文件写入边界。"""

import json
from datetime import date

import pytest
from click.testing import CliRunner

from stock_robot.cli import main
from stock_robot.domains.stock.screening import stock_index_scope


def test_command_exports_scope_without_research_or_member_database(tmp_path, monkeypatch):
    seen = []

    def collect(root, **kwargs):
        seen.append((root, kwargs))
        return {'as_of': '2026-10-16', 'status': 'partial', 'pools': {},
                'formal_screening_enabled': False, 'members_published': 0}

    monkeypatch.setattr(stock_index_scope, 'collect_index_scope', collect)
    output = tmp_path/'scope.json'
    result = CliRunner().invoke(main, ['radar', 'stock-index-discover', '--as-of', '2026-10-16',
        '--cache-dir', str(tmp_path/'cache'), '--output', str(output), '--refresh'])
    assert result.exit_code == 0, result.output
    assert seen[0][1] == {'as_of': date(2026, 10, 16), 'refresh': True}
    assert json.loads(output.read_text(encoding='utf-8'))['status'] == 'partial'
    assert not list(tmp_path.rglob('*.db'))


def test_rejects_output_inside_cache_before_collection(tmp_path, monkeypatch):
    cache = tmp_path / 'cache'
    monkeypatch.setattr(stock_index_scope, 'collect_index_scope', lambda *a, **k: pytest.fail('不得采集'))

    result = CliRunner().invoke(main, ['radar', 'stock-index-discover', '--as-of', '2026-10-16',
        '--cache-dir', str(cache), '--output', str(cache / 'scope.json')])

    assert result.exit_code != 0
    assert not cache.exists()
