"""财务初筛从固定清单的已保存产物读取，不再请求数据或改成员。"""

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from stock_robot.domains.stock.financial.stock_structured_financial import (
    run_structured_batch,
    screen_saved_batch,
    structured_screen_command,
)


def _saved(tmp_path):
    resource = Path(__file__).parents[3] / 'resources/radar/eastmoney-structured-financial-samples.json'
    sample = json.loads(resource.read_text(encoding='utf-8'))[0]

    def collect(_symbol, _cache_dir, **_kwargs):
        return sample

    root = tmp_path / 'collection'
    report = run_structured_batch([{'symbol': '000100', 'name': 'TCL科技'}], root, date(2026, 10, 17), collector=collect)
    return root, report


def test_reads_verified_artifact_without_network_and_reports_unattempted(tmp_path, monkeypatch):
    root, report = _saved(tmp_path)
    monkeypatch.setattr('stock_robot.domains.stock.financial.structured_collect._fetch', lambda *_: pytest.fail('离线初筛禁止网络'))
    result = screen_saved_batch(root/'summary.json')
    assert result['summary']['total'] == 1
    assert result['summary']['numeric_passed'] == 1
    assert result['members_published'] == 0
    assert result['items'][0]['symbol'] == report['items'][0]['symbol']


def test_recomputes_from_collection_not_supplied_normalized_verdict(tmp_path):
    root, report = _saved(tmp_path)
    ref = report['items'][0]['artifact']
    payload = json.loads(Path(ref['path']).read_bytes())
    payload['normalized']['financial_numeric_status'] = 'failed'
    raw = json.dumps(payload, ensure_ascii=False).encode()
    sha = hashlib.sha256(raw).hexdigest()
    path = root/'artifacts'/f'{sha}.json'
    path.write_bytes(raw)
    ref.update(path=str(path.resolve()), sha256=sha, bytes=len(raw))
    (root/'summary.json').write_text(json.dumps(report), encoding='utf-8')
    result = screen_saved_batch(root/'summary.json')
    assert result['summary']['numeric_passed'] == 1


def test_cli_output_cannot_overwrite_running_collection(tmp_path):
    root, _ = _saved(tmp_path)
    original = (root/'summary.json').read_bytes()
    result = CliRunner().invoke(structured_screen_command, ['--input', str(root/'summary.json'), '--output', str(root/'summary.json')])
    assert result.exit_code != 0
    assert (root/'summary.json').read_bytes() == original
