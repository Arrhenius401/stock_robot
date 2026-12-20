"""指数初筛严格解析、完整性与来源保留回归。"""
import io
from datetime import date
from pathlib import Path

import pytest
from openpyxl import Workbook

from stock_robot.domains.stock.screening.index_scope import (
    INDEX_SOURCES,
    build_index_scope,
    parse_index_constituents,
)

AS_OF = date(2026, 10, 16)
CSI_HEADER = ['日期Date', '指数代码 Index Code', '指数名称 Index Name',
              '成份券代码Constituent Code', '成份券名称Constituent Name', '交易所Exchange']
CNI_HEADER = ['日期', '样本代码', '样本简称', '所属行业', '总市值(亿元)', '权重（%）']


def _book(rows, header=None):
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(header or CSI_HEADER)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def _csi(code='000510', symbols=('000001',), **kwargs):
    return parse_index_constituents(_book([
        ['20261016', code, INDEX_SOURCES[code]['name'], symbol, '样本公司',
         '上海证券交易所' if symbol.startswith(('6',)) else '深圳证券交易所']
        for symbol in symbols]), code, AS_OF, **kwargs)


@pytest.mark.parametrize('code', ['000510', '000688'])
def test_full_synthetic_production_count(code):
    symbols = [f'600{number:03}' for number in range(INDEX_SOURCES[code]['count'])]
    result = _csi(code, symbols)
    assert result['complete']
    assert result['row_count'] == INDEX_SOURCES[code]['count']
    assert result['effective_date'] is None


def test_truncated_actual_cni_keeps_original_snapshot():
    path = Path(__file__).parents[3] / 'resources/radar/cni-399006-constituents-20260930.xlsx'
    result = parse_index_constituents(path.read_bytes(), '399006', AS_OF)
    assert result['row_count'] == 3
    assert not result['complete']
    assert result['snapshot_date'] == '2026-09-30'
    assert result['rows'][0]['symbol'] == '300661'
    assert result['rows'][0]['source_fields']['样本简称'] == '圣邦股份'
    full_slice = parse_index_constituents(path.read_bytes(), '399006', AS_OF, expected_count=3)
    assert full_slice['complete']
    assert full_slice['rows'][2]['symbol'] == '302132'


@pytest.mark.parametrize(('code', 'excluded_symbol'), [('000922', '920599'), ('000688', '689009')])
def test_actual_csi_out_of_scope_rows(code, excluded_symbol):
    path = Path(__file__).parents[3] / f'resources/radar/csi-{code}-constituents-20261016.xlsx'
    partial = parse_index_constituents(path.read_bytes(), code, AS_OF)
    assert not partial['complete']
    assert partial['row_count'] == 2
    result = parse_index_constituents(path.read_bytes(), code, AS_OF, expected_count=2)
    assert result['complete']
    assert len(result['rows']) == 1
    assert result['scope_exclusions'][0]['symbol'] == excluded_symbol
    assert result['scope_exclusions'][0]['source_fields']['成份券代码Constituent Code'] == excluded_symbol


def test_union_preserves_all_sources_and_remains_research():
    items = [_csi(code, expected_count=1) for code in ('000510', '000922', 'H30269', '000688')]
    cni = parse_index_constituents(_book([['2026-09-30', '300001', '公司', '制造', '1', '1']], CNI_HEADER),
                                   '399006', AS_OF, expected_count=1)
    items.append(cni)
    result = build_index_scope(items, AS_OF)
    assert result['scope_complete']
    company = result['companies'][0]
    assert company['symbol'] == '000001'
    assert set(company['sources']) == {'000510', '000922', 'H30269', '000688'}
    assert set(company['pool_ids']) == {'dividend_value', 'growth_trend'}
    assert len(company['research_hints']) == 4
    assert company['admission_status'] == 'pending_verification'
    assert result['members_published'] == 0
    assert result['financial_verified'] is False
    assert result['index_removal_triggers_exit'] is False


def test_missing_source_partial_and_no_market_fallback():
    result = build_index_scope([_csi(expected_count=1)], AS_OF)
    assert result['status'] == 'partial'
    assert len(result['companies']) == 1
    assert all(pool['status'] == 'partial' for pool in result['pools'].values())
    assert build_index_scope([], AS_OF)['companies'] == []


@pytest.mark.parametrize(('field', 'value'), [('symbol', '920001'), ('snapshot_date', '2026-10-17'),
                                           ('name', ''), ('exchange', 'SSE')])
def test_tampered_rows_cannot_complete(field, value):
    item = _csi(expected_count=1)
    item['rows'][0][field] = value
    assert build_index_scope([item], AS_OF)['companies'] == []
