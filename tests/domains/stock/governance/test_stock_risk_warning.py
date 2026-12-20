"""风险警示列表仅作为采集时点研究线索。"""
import hashlib
import json
from datetime import date


def snapshot(tmp_path, *, rows=None, as_of='2026-11-03'):
    root = tmp_path / 'stock-risk-warning'
    root.mkdir()
    rows = rows if rows is not None else [{'f12': '600000', 'f13': 1, 'f14': 'ST样本'}]
    raw = json.dumps({'rc': 0, 'data': {'total': len(rows), 'diff': rows}}).encode()
    (root / 'page.json').write_bytes(raw)
    manifest = {'version': 'risk-warning-v2', 'as_of': as_of,
                'source_url': 'https://40.push2.eastmoney.com/api/qt/clist/get',
                'fetched_at': '2026-11-03T16:00:00+08:00',
                'pages': [{'path': 'page.json', 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}]}
    (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    return root


def test_risk_warning_is_a_clue_not_a_governance_decision(tmp_path):
    from stock_robot.domains.stock.governance.risk_warning import (
        load_risk_warning_source,
    )

    snapshot(tmp_path)
    match = load_risk_warning_source(tmp_path, '600000', date(2026, 11, 3))
    absent = load_risk_warning_source(tmp_path, '600001', date(2026, 11, 3))
    assert match['status'] == 'current' and match['observation'] == 'observed'
    assert absent['status'] == 'current' and absent['observation'] == 'not_observed'
    assert match['reviewed'] is False and match['formal_screening_enabled'] is False


def test_risk_warning_rejects_tampering(tmp_path):
    from stock_robot.domains.stock.governance.risk_warning import (
        load_risk_warning_source,
    )

    root = snapshot(tmp_path)
    (root / 'page.json').write_bytes(b'{}')
    assert load_risk_warning_source(tmp_path, '600000', date(2026, 11, 3))['status'] == 'unavailable'


def test_collect_saves_raw_pages_and_failure_disables_old_snapshot(tmp_path):
    from datetime import datetime

    from stock_robot.domains.stock.archive.admission import _BJ
    from stock_robot.domains.stock.governance.risk_warning import (
        collect_risk_warning,
        load_risk_warning_source,
    )

    today = datetime.now(_BJ).date()
    raw = json.dumps({'rc': 0, 'data': {'total': 1, 'diff': [{'f12': '600000', 'f13': 1, 'f14': 'ST样本'}]}}).encode()
    result = collect_risk_warning(tmp_path, fetch=lambda page: (200, raw), sleep=lambda _: None)
    assert result['status'] == 'complete'
    assert load_risk_warning_source(tmp_path, '600000', today)['observation'] == 'observed'
    failed = collect_risk_warning(tmp_path, fetch=lambda page: (429, b''), sleep=lambda _: None)
    assert failed['status'] == 'failed'
    assert load_risk_warning_source(tmp_path, '600000', today)['status'] == 'unavailable'


def test_process_termination_releases_collection_lock(tmp_path):
    import subprocess
    import sys

    from filelock import FileLock

    from stock_robot.domains.stock.governance.risk_warning import collect_risk_warning

    root = tmp_path / 'stock-risk-warning'
    root.mkdir()
    code = ('from filelock import FileLock; import sys,time; '
            'lock=FileLock(sys.argv[1]); lock.acquire(); print("ready",flush=True); time.sleep(30)')
    process = subprocess.Popen([sys.executable, '-c', code, str(root / '.collect.lock')],
                               stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == 'ready'
    finally:
        process.kill()
        process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()
    # Windows 结束进程后文件句柄释放可能滞后，等锁真正可获取再验证采集。
    with FileLock(str(root / '.collect.lock'), timeout=5):
        pass
    raw = json.dumps({'rc': 0, 'data': {'total': 1, 'diff': [
        {'f12': '600000', 'f13': 1, 'f14': 'ST样本'}]}}).encode()
    assert collect_risk_warning(tmp_path, fetch=lambda page: (200, raw), sleep=lambda _: None)['status'] == 'complete'
