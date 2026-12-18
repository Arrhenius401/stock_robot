from datetime import date

from stock_robot.domains.stock.dividend.dividend_extract import extract_dividend_text

URL = 'https://example.com/dividend.pdf'
SIMPLE = '''证券代码：600123 证券简称：测试公司
2025年年度权益分派实施公告
发放年度：2025年年度
3.分配方案：本次利润分配以公司总股本100,000,000股为基数，
每股派发现金红利1.2345678912元（含税），共计派发现金红利123,456,789.12元。
三、相关日期
股份类别 股权登记日 最后交易日 除权（息）日 现金红利发放日
Ａ股 2026/7/16 － 2026/7/17 2026/7/17
四、分配实施办法
'''

from hashlib import sha256
from pathlib import Path

import pytest

from stock_robot.domains.stock.dividend.dividend_extract import (
    extract_archived_documents,
)

RESOURCES = Path(__file__).parents[3] / 'resources' / 'radar'


def extract(text=SIMPLE, **kwargs):
    return extract_dividend_text(text, symbol=kwargs.get('symbol', '600123'), source_url=URL,
                                 disclosed_on=kwargs.get('disclosed_on', '2026-07-01'),
                                 as_of=date(2026, 10, 14))


@pytest.mark.parametrize(('filename', 'symbol', 'amount', 'paid'), [
    ('cypc-600900-2023-dividend-implementation.txt', '600900', '20063938527.12', '2024-07-19'),
    ('cypc-600900-2024-dividend-implementation.txt', '600900', '17935203585.83', '2025-07-18'),
    ('cypc-600900-2025-dividend-implementation.txt', '600900', '19329891995.64', '2026-07-17'),
    ('hkex-000333-2025-a-dividend-implementation.txt', '000333', '25916074233', '2026-06-29'),
    ('cninfo-601088-2025-dividend-implementation.txt', '601088', '18861310873.12', '2026-07-13'),
])
def test_actual_clipped_documents(filename, symbol, amount, paid):
    result = extract((RESOURCES / filename).read_text(encoding='utf-8'), symbol=symbol)
    assert result['status'] == 'matched_template', result['reasons']
    current = result['event_proposals'][0]
    assert current['amount_yuan'] == amount
    assert current['paid_on'] == paid
    assert current['share_class'] == 'A'
    assert current['financial_verified'] is False
    if symbol == '000333':
        assert current['eligible_shares'] == '6820019535'
        assert current['per_share_yuan'] == '3.8'
        assert all(row['amount_yuan'] != '28586881851' for row in result['event_proposals'])
    assert all(row['share_class'] == 'A' for row in result['event_proposals'])
    if '2023' in filename:
        assert len(result['event_proposals']) == 1


def test_archive_passes_verified_bytes_and_preserves_review_state(tmp_path, monkeypatch):
    from io import BytesIO

    import stock_robot.domains.stock.dividend.dividend_extract as module

    payload = b'%PDF-1.7\nverified payload'
    filename = sha256(URL.encode()).hexdigest() + '.pdf'
    item = {'source_url': URL, 'symbol': '600123', 'disclosed_on': '2026-07-01',
            'status': 'downloaded', 'file': filename,
            'sha256': sha256(payload).hexdigest(), 'bytes': len(payload)}
    path = tmp_path / filename
    path.write_bytes(payload)

    class Page:
        def extract_text(self):
            return SIMPLE

    class Reader:
        def __init__(self, stream):
            assert isinstance(stream, BytesIO)
            assert stream.getvalue() == payload
            path.write_bytes(b'%PDF-replaced after validation')
            self.pages = [Page()]

    monkeypatch.setattr(module, 'PdfReader', Reader)
    result = extract_archived_documents({'items': [item]}, tmp_path, date(2026, 10, 14))
    assert result['items'][0]['status'] == 'matched_template'
    assert result['event_proposals'][0]['amount_yuan'] == '123456789.12'
    assert result['financial_verified'] is False
    item['discovery_status'] = 'pending_review'
    result = extract_archived_documents({'items': [item]}, tmp_path, date(2026, 10, 14))
    assert result['event_proposals'] == []
    assert '尚待人工确认' in result['items'][0]['reasons'][0]


@pytest.mark.parametrize(('filename', 'symbol', 'amount', 'shares', 'period'), [
    ('cninfo-600900-2025-interim-implementation.txt', '600900', '5138325720.36', '24468217716', 'interim'),
    ('cninfo-600900-2024-interim-implementation.txt', '600900', '5138325720.36', '24468217716', 'interim'),
    ('cninfo-601088-2025-interim-implementation.txt', '601088', '16161217195.9', '16491037955', 'interim'),
    ('cninfo-000333-2025-interim-implementation.txt', '000333', '3448324163.5', '6896648327', 'interim'),
    ('cninfo-000333-2024-annual-implementation.txt', '000333', '24443728680', '6983922480', 'annual'),
])
def test_actual_interim_and_tip_variants(filename, symbol, amount, shares, period):
    result = extract((RESOURCES / filename).read_text(encoding='utf-8'), symbol=symbol)
    assert result['status'] == 'matched_template', result['reasons']
    row = result['event_proposals'][0]
    assert row['amount_yuan'] == amount
    assert row['eligible_shares'] == shares
    assert row['distribution_period'] == period
    assert row['financial_verified'] is False


def test_explicit_amount_relation_conflict_and_rounding():
    wrong = SIMPLE.replace('123,456,789.12元', '999元')
    result = extract(wrong)
    assert result['status'] == 'pending_verification'
    assert any('矛盾' in reason for reason in result['reasons'])
    rounded = SIMPLE.replace('1.2345678912', '1.23456789128')
    assert extract(rounded)['status'] == 'matched_template'
    beyond = SIMPLE.replace('1.2345678912', '1.2345678924')
    assert extract(beyond)['status'] == 'pending_verification'


@pytest.mark.parametrize(('filename', 'year', 'period', 'paid', 'amount'), [
    ('cninfo-600036-2025-annual-implementation.txt', 2025, 'annual', '2026-07-10', '206.91'),
    ('cninfo-600036-2025-interim-implementation.txt', 2025, 'interim', '2026-01-16', '208.97'),
    ('cninfo-600036-2024-annual-implementation.txt', 2024, 'annual', '2025-07-11', '412.58'),
])
def test_real_bank_a_share_approximate_amount_never_becomes_exact(filename, year, period, paid, amount):
    # 巨潮招商银行原PDF于2026-11-02采样，裁切至相关日期；来源与SHA见项目实施记录。
    result = extract((RESOURCES / filename).read_text(encoding='utf-8'), symbol='600036')
    assert result['status'] == 'pending_verification'
    assert len(result['event_proposals']) == 1
    proposal = result['event_proposals'][0]
    assert (proposal['fiscal_year'], proposal['distribution_period'], proposal['share_class'], proposal['paid_on']) == (year, period, 'A', paid)
    assert proposal['amount_yuan'] is None
    assert proposal['approximate_amount'] == {'value': amount, 'unit': '亿元', 'currency': 'CNY'}
    assert proposal['financial_verified'] is False


@pytest.mark.parametrize(('filename', 'year', 'paid', 'amount'), [
    ('cninfo-601318-2026-interim-implementation.txt', 2026, '2026-09-10', '10446863781.34'),
    ('cninfo-601318-2025-annual-implementation.txt', 2025, '2026-06-10', '18655113895.25'),
])
def test_real_ping_an_uses_explicit_a_share_not_company_total(filename, year, paid, amount):
    # 巨潮2026-11-02采样，裁切到相关日期，来源与摘要记录在实施计划。
    text = (RESOURCES / filename).read_text(encoding='utf-8')
    result = extract(text, symbol='601318')
    assert result['status'] == 'matched_template', result['reasons']
    assert len(result['event_proposals']) == 1
    proposal = result['event_proposals'][0]
    assert (proposal['share_class'], proposal['fiscal_year'], proposal['paid_on'], proposal['amount_yuan']) == ('A', year, paid, amount)
