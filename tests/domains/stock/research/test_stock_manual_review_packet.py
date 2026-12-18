"""按需审核包只投影已有事实，不自动审核或放行。"""
from copy import deepcopy

import pytest


def detail():
    checks = [{'code': code, 'outcome': 'pending_verification', 'reason': '缺少审核', 'evidence_ids': []}
              for code in ('security', 'audit', 'governance', 'leadership', 'financial_quality')]
    return {'company': {'symbol': '600900', 'name': '合成公司', 'revision': 1},
            'evidence': [{'evidence_id': 'e1', 'kind': 'admission_audit', 'review_status': 'pending',
                          'source_url': 'https://example.org/a', 'content_sha256': 'a'*64,
                          'disclosed_on': '2026-01-01', 'payload': {'basis': '线索'}}],
            'reviews': [], 'evaluation': {'as_of': '2026-11-02', 'items': [{
                'symbol': '600900', 'evaluation_valid': True, 'checks': checks,
                'pools': {'dividend_value': {'checks': [{'code': 'cash_review', 'outcome': 'pending_verification',
                                                        'reason': '待核验', 'evidence_ids': []}]}},
                'financial_source': {'status': 'historical', 'as_of': '2026-10-18', 'financial': {'cash_flow_reference': {'ratio': '0.9'}}},
                'industry_source': {'status': 'local_reference', 'industry': {'level1': '电力'}},
                'company_profile_source': {'status': 'unavailable'}}]}}


def test_packet_is_single_company_and_only_preserves_existing_status():
    from stock_robot.domains.radar.stocks.manual_review_packet import (
        build_manual_review_packet,
    )

    original = detail()
    before = deepcopy(original)
    packet = build_manual_review_packet(original)
    assert original == before
    assert packet['symbol'] == '600900' and len(packet['checks']) == 6
    assert all(row['outcome'] == 'pending_verification' for row in packet['checks'])
    assert packet['sources']['financial']['status'] == 'historical'
    assert packet['sources']['industry']['status'] == 'local_reference'
    assert packet['evidence'][0]['review_status'] == 'pending'
    assert packet['formal_screening_enabled'] is False and packet['members_published'] == 0


@pytest.mark.parametrize('patch', [
    {'symbol': '600036'},
    {'reviewed': True},
    {'formal_screening_enabled': True},
])
def test_packet_rejects_unbound_or_untrusted_audit_clues(patch):
    from stock_robot.domains.radar.stocks.manual_review_packet import (
        build_manual_review_packet,
    )

    source = detail()
    source['audit_clues'] = {'symbol': '600900', 'as_of': '2026-11-02', 'status': 'available',
                             'reviewed': False, 'formal_screening_enabled': False, 'annual': [], **patch}
    assert build_manual_review_packet(source)['audit_clues']['status'] == 'unavailable'


def test_packet_combines_bound_research_sources_without_formal_decision():
    from stock_robot.domains.radar.stocks.manual_review_packet import (
        build_manual_review_packet,
    )

    source = detail()
    item = source['evaluation']['items'][0]
    item['dividend_source'] = {'symbol': '600900', 'evaluation_as_of': '2026-11-02', 'as_of': '2026-11-02',
                               'status': 'current', 'result': {'outcome': 'passed'}, 'fetched_dates': {'cninfo': '2026-11-02'}}
    item['growth_source'] = {'symbol': '600900', 'evaluation_as_of': '2026-11-02', 'as_of': '2026-11-01',
                             'status': 'historical', 'research': {'paths': {'sustained_growth': {'status': 'met_reference'}}},
                             'raw_sha256': 'b'*64}
    item['turnover_source'] = {'symbol': '600900', 'evaluation_as_of': '2026-11-02', 'status': 'unavailable',
                               'reason': '来源缺失', 'window_days': ['2026-11-02'], 'fetched_on': '2026-11-02'}
    item['market_value_source'] = {'symbol': '600900', 'evaluation_as_of': '2026-11-02', 'status': 'invalid',
                                   'checks': [{'code': 'capitalization_current', 'outcome': 'pending_verification'}]}
    packet = build_manual_review_packet(source)
    assert packet['sources']['dividend']['result']['outcome'] == 'passed'
    assert packet['sources']['dividend']['fetched_dates']['cninfo'] == '2026-11-02'
    assert packet['sources']['growth']['status'] == 'historical'
    assert packet['sources']['growth']['research']['paths']['sustained_growth']['status'] == 'met_reference'
    assert packet['sources']['turnover']['status'] == 'unavailable'
    assert packet['sources']['turnover']['window_days'] == ['2026-11-02']
    assert packet['sources']['market_value']['status'] == 'invalid'
    packet['sources']['growth']['research']['paths'].clear()
    assert item['growth_source']['research']['paths']
    assert packet['formal_screening_enabled'] is False


def test_packet_includes_bound_governance_clues_without_governance_pass():
    from stock_robot.domains.radar.stocks.manual_review_packet import (
        build_manual_review_packet,
    )

    source = detail()
    source['governance_clues'] = {'symbol': '600900', 'as_of': '2026-11-02', 'status': 'current',
                                  'observation': 'observed', 'reviewed': False, 'formal_screening_enabled': False,
                                  'records': [{'source': 'sse', 'listed_on': '2026-11-01',
                                               'measure_type': '监管工作函', 'object': '上市公司'}]}
    packet = build_manual_review_packet(source)
    assert packet['governance_clues']['records'][0]['measure_type'] == '监管工作函'
    assert next(row for row in packet['checks'] if row['code'] == 'governance')['outcome'] == 'pending_verification'
    source['governance_clues']['symbol'] = '600036'
    assert build_manual_review_packet(source)['governance_clues']['status'] == 'unavailable'
    source['governance_clues']['symbol'] = '600900'
    source['governance_clues']['as_of'] = '2026-11-01'
    assert build_manual_review_packet(source)['governance_clues']['status'] == 'unavailable'
    source['governance_clues']['as_of'] = '2026-11-02'
    source['governance_clues']['formal_screening_enabled'] = True
    assert build_manual_review_packet(source)['governance_clues']['status'] == 'unavailable'
