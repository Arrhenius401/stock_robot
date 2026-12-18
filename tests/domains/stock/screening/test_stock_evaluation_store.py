"""研究评估档案的不可变性、来源版本与自然失效测试。"""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest

from stock_robot.domains.stock.archive.stock_admission import evaluate_store
from stock_robot.domains.stock.research.research_store import (
    StockResearchError,
    StockResearchStore,
    StockRevisionConflict,
)
from stock_robot.domains.stock.screening.evaluation_store import StockEvaluationStore

NOW = datetime(2026, 10, 15, 3, tzinfo=UTC)
AS_OF = date(2026, 10, 15)


def setup(tmp_path):
    clock = [NOW]
    research = StockResearchStore(tmp_path / 'records.db', clock=lambda: clock[0])
    research.import_companies([{'symbol': '600900', 'name': '合成公司'}], source_sha256='a'*64,
                              source_label='合成', data_as_of=AS_OF)
    return research, StockEvaluationStore(research), clock


def capture(store, research):
    inputs = store.capture_inputs()
    report = evaluate_store(research, AS_OF, include_styles=True)
    return inputs, report


def test_snapshot_full_source_and_idempotency_excludes_capture_time(tmp_path):
    research, store, clock = setup(tmp_path)
    inputs, report = capture(store, research)
    saved = store.save_evaluation(report, inputs)
    assert saved['status'] == 'complete'
    assert saved['inputs']['companies'][0]['evidence'][0]['payload']['name'] == '合成公司'
    assert saved['freshness']['current']
    clock[0] += timedelta(minutes=1)
    again = store.save_evaluation(report, store.capture_inputs())
    assert saved['evaluation_id'] == again['evaluation_id']
    assert again['created_at'] == saved['created_at']
    assert store.list_evaluations()['total'] == 1


def test_source_change_blocks_save_without_partial_write(tmp_path):
    research, store, _clock = setup(tmp_path)
    inputs, report = capture(store, research)
    research.add_evidence('600900', kind='manual', payload={'value': None}, source_url='https://static.cninfo.com.cn/a.pdf',
                          disclosed_on=AS_OF, content_sha256='b'*64, expected_revision=1)
    with pytest.raises(StockRevisionConflict):
        store.save_evaluation(report, inputs)
    assert store.list_evaluations()['total'] == 0


def test_all_roster_change_blocks_but_single_scope_not_invalidated(tmp_path):
    research, store, _clock = setup(tmp_path)
    all_inputs, all_report = capture(store, research)
    single_inputs = store.capture_inputs(symbol='600900')
    single_report = evaluate_store(research, AS_OF, symbol='600900', include_styles=True)
    research.import_companies([{'symbol': '000333'}], source_sha256='b'*64, source_label='另股', data_as_of=AS_OF)
    with pytest.raises(StockRevisionConflict):
        store.save_evaluation(all_report, all_inputs)
    assert store.save_evaluation(single_report, single_inputs)['freshness']['current']


def test_partial_never_replaces_complete(tmp_path):
    research, store, _clock = setup(tmp_path)
    inputs, report = capture(store, research)
    complete = store.save_evaluation(report, inputs)
    report['errors'] = [{'symbol': '600900', 'reason': '合成执行失败'}]
    report['items'][0]['evaluation_valid'] = False
    partial = store.save_evaluation(report, inputs)
    assert partial['status'] == 'partial'
    loaded = store.get(complete['evaluation_id'])
    assert loaded is not None and loaded['status'] == 'complete'
    with pytest.raises(StockResearchError):
        store.assert_current(partial['evaluation_id'])


def test_archive_preserves_original_review_after_new_decision(tmp_path):
    research, store, _clock = setup(tmp_path)
    added = research.add_evidence('600900', kind='admission_governance', payload={'verdict': 'clear', 'basis': '合成'},
                                 source_url='https://static.cninfo.com.cn/a.pdf', disclosed_on=AS_OF,
                                 content_sha256='b'*64, expected_revision=1)
    research.save_review('600900', added['evidence_id'], expected_revision=2, decision='confirmed', reviewer='合成审核', reason='仅用于测试')
    inputs, report = capture(store, research)
    saved = store.save_evaluation(report, inputs)
    research.save_review('600900', added['evidence_id'], expected_revision=3, decision='rejected', reviewer='合成审核', reason='后续新判断')
    loaded = store.get(saved['evaluation_id'])
    assert loaded is not None
    row = next(row for row in loaded['inputs']['companies'][0]['evidence'] if row['evidence_id'] == added['evidence_id'])
    assert row['latest_review']['decision'] == 'confirmed'
    assert not loaded['freshness']['current']


def test_tampered_manifest_and_report_evidence_are_not_source_authority(tmp_path):
    research, store, _clock = setup(tmp_path)
    inputs, report = capture(store, research)
    inputs['companies'][0]['evidence'][0]['payload']['name'] = '伪造原文'
    with pytest.raises(StockRevisionConflict):
        store.save_evaluation(report, inputs)
    assert store.list_evaluations()['total'] == 0


def test_capture_rejects_concurrent_revision_change(tmp_path, monkeypatch):
    research, store, _clock = setup(tmp_path)
    original = research.list_evidence
    def changed(symbol):
        rows = original(symbol)
        research.add_evidence('600900', kind='manual', payload={'value': 1}, source_url='https://static.cninfo.com.cn/a.pdf',
                              disclosed_on=AS_OF, content_sha256='b'*64, expected_revision=1)
        return rows
    monkeypatch.setattr(research, 'list_evidence', changed)
    with pytest.raises(StockRevisionConflict):
        store.capture_inputs()


def test_nested_invalid_result_is_partial_even_if_top_is_valid(tmp_path):
    research, store, _clock = setup(tmp_path)
    inputs, report = capture(store, research)
    report['items'][0]['pools']['growth_trend']['evaluation_valid'] = False
    assert store.save_evaluation(report, inputs)['status'] == 'partial'


def test_governance_source_change_invalidates_archive(tmp_path, monkeypatch):
    research, store, _clock = setup(tmp_path)
    inputs, _report = capture(store, research)
    symbol = '600900'
    inputs['companies'][0].update(
        governance_source={'symbol': symbol, 'as_of': AS_OF.isoformat(), 'status': 'current', 'records': []},
        governance_as_of=AS_OF.isoformat())
    monkeypatch.setattr('stock_robot.domains.stock.screening.evaluation_store.load_exchange_governance_source',
                        lambda *args, **kwargs: {'symbol': symbol, 'as_of': AS_OF.isoformat(),
                                                 'status': 'unavailable', 'records': []})
    with closing(research._connect()) as connection, pytest.raises(StockRevisionConflict):
        store._assert_sources(inputs, connection)
