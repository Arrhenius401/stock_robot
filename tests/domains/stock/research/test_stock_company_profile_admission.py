"""上市年限接线的冲突及历史边界。"""
from datetime import date

from stock_robot.domains.stock.archive.admission import evaluate_common_admission
from stock_robot.domains.stock.research.company_profile_admission import (
    merge_common_profile,
)


def test_profile_and_industry_archive_binding(tmp_path, monkeypatch):
    import pytest

    from stock_robot.domains.stock.archive.stock_admission import evaluate_store
    from stock_robot.domains.stock.research.research_store import (
        StockResearchStore,
        StockRevisionConflict,
    )
    from stock_robot.domains.stock.screening.evaluation_store import (
        StockEvaluationStore,
    )

    day = date(2026, 10, 18)
    store = StockResearchStore(tmp_path / 'radar.db')
    store.import_companies([{'symbol': '600900', 'name': '长江电力'}], source_sha256='a' * 64,
                           source_label='合成', data_as_of=day)
    archive = StockEvaluationStore(store)
    source = {'symbol': '600900', 'evaluation_as_of': day.isoformat(), 'as_of': day.isoformat(),
              'status': 'current', 'checks': [{'code': 'listing_age', 'outcome': 'passed'}]}
    industry = {'symbol': '600900', 'evaluation_as_of': day.isoformat(), 'as_of': day.isoformat(),
                'status': 'current', 'industry': {'level1': '公用事业', 'level2': '电力'}}
    live = [industry]
    monkeypatch.setattr('stock_robot.domains.stock.screening.evaluation_store.load_company_profile_source', lambda *_, **__: source)
    monkeypatch.setattr('stock_robot.domains.stock.screening.evaluation_store.load_industry_source', lambda *_, **__: live[0])
    before = evaluate_store(store, day, symbol='600900', include_styles=True)
    report = evaluate_store(store, day, symbol='600900', include_styles=True,
                            profile_sources={'600900': source}, industry_sources={'600900': industry})
    assert report['items'][0]['industry_source'] == industry
    assert report['items'][0]['common_status'] == before['items'][0]['common_status']
    inputs = archive.capture_inputs(symbol='600900')
    inputs['companies'][0].update(company_profile_source=source, profile_as_of=day.isoformat(),
                                   industry_source=industry, industry_as_of=day.isoformat())
    saved = archive.save_evaluation(report, inputs)
    live[0] = {**industry, 'manifest_sha256': 'b' * 64}
    with pytest.raises(StockRevisionConflict):
        archive.assert_current(saved['evaluation_id'])


def test_market_identity_conflict_preserves_manual_failure():
    day = date(2026, 10, 18)
    manual = evaluate_common_admission('600900', [], day)
    manual['common_status'] = 'failed'
    next(row for row in manual['checks'] if row['code'] == 'security')['outcome'] = 'failed'
    source = {'symbol': '600900', 'evaluation_as_of': day.isoformat(), 'status': 'current', 'as_of': day.isoformat(),
              'checks': [], 'security_market': {'symbol': '600900', 'status': 'verified', 'exchange': 'SSE',
                                               'security_type': 'ordinary_a', 'issuer_type': None}}
    merged = merge_common_profile(manual, source, day)
    check = next(row for row in merged['checks'] if row['code'] == 'security')
    assert check['outcome'] == 'pending_verification'
    assert check['manual_check']['outcome'] == 'failed'
    assert merged['common_status'] == 'pending_verification'
    next(row for row in manual['checks'] if row['code'] == 'audit')['outcome'] = 'failed'
    assert merge_common_profile(manual, source, day)['common_status'] == 'failed'
    audit = next(row for row in manual['checks'] if row['code'] == 'audit')
    audit.update(outcome='pending_verification', manual_check={'outcome': 'failed'})
    assert merge_common_profile(manual, source, day)['common_status'] == 'failed'
