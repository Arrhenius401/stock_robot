"""季度及半年累计会计数据保守解析回归。"""

from datetime import date
from pathlib import Path

import pytest

from stock_robot.domains.stock.financial.interim_extract import extract_interim_text

ROOT = Path(__file__).parents[3] / 'resources' / 'radar'
AS_OF = date(2026, 10, 15)


def parse(name, disclosed, *, pages=None, symbol='600900'):
    if pages is None:
        pages = (ROOT / name).read_text(encoding='utf-8').split('\f')
    return extract_interim_text(pages, symbol=symbol, source_url='https://static.cninfo.com.cn/report.pdf',
                                disclosed_on=disclosed, as_of=AS_OF)


@pytest.mark.parametrize('name,disclosed,months,current,previous', [
    ('cninfo-600900-2026-q1-accounting.txt', '2026-04-30', 3, '6761006898.48', '5180785597.87'),
    ('cninfo-600900-2026-h1-accounting.txt', '2026-08-31', 6, '14755694774.53', '13056352473.55'),
    ('cninfo-600900-2025-q3-accounting.txt', '2025-10-31', 9, '28192874494.95', '28024923212.82'),
])
def test_actual_fixtures_use_cumulative_current_and_prior(name, disclosed, months, current, previous):
    result = parse(name, disclosed)
    assert result['status'] == 'matched_template'
    assert result['period_months'] == months
    assert result['period_basis'] == 'year_to_date'
    assert len(result['financial_proposals']) == 8
    values = {row['comparison_basis']: row for row in result['financial_proposals'] if row['metric'] == 'parent_net_profit'}
    assert values['current']['amount_yuan'] == current
    prior = values.get('previous_unadjusted') or values['previous_adjusted_after']
    assert prior['amount_yuan'] == previous
    assert prior['fiscal_year'] == values['current']['fiscal_year'] - 1
    assert all(row['period_basis'] == 'year_to_date' and row['requires_review'] for row in result['financial_proposals'])
    assert result['comparison_requires_review'] == (months != 3)


def simple_q3():
    return '证券代码：600900\n2026年第三季度报告\n（一）主要会计数据和财务指标\n单位：元 币种：人民币\n项目 本报告期 本报告期比上年同期增减(%) 年初至报告期末 年初至报告期末比上年同期增减(%)\n营业收入 10 1 30 2\n归属于上市公司股东的净利润 2 1 7 2\n归属于上市公司股东的扣除非经常性损益的净利润 1 1 6 2\n经营活动产生的现金流量净额 不适用 不适用 8 2\n'


def test_ordinary_q3_never_treats_single_quarter_as_cumulative():
    result = parse('', '2026-10-10', pages=[simple_q3()])
    assert result['status'] == 'matched_template'
    assert len(result['financial_proposals']) == 4
    assert {row['comparison_basis'] for row in result['financial_proposals']} == {'current'}
    assert next(row for row in result['financial_proposals'] if row['metric'] == 'parent_net_profit')['amount_yuan'] == '7'


def test_adjusted_prior_after_is_not_before_and_is_marked_for_review():
    raw = (ROOT / 'cninfo-600900-2026-h1-accounting.txt').read_text(encoding='utf-8')
    raw = raw.replace('13,056,352,473.55 13,056,352,473.55', '13,056,352,473.55 1.00')
    result = parse('', '2026-08-31', pages=raw.split('\f'))
    prior = next(row for row in result['financial_proposals'] if row['metric'] == 'parent_net_profit' and row['comparison_basis'] != 'current')
    assert prior['amount_yuan'] == '13056352473.55'
    assert prior['comparison_basis'] == 'previous_adjusted_after'
    assert prior['comparison_requires_review'] is True
    assert prior['period_end'] == '2025-06-30'
    assert prior['page_number'] == 2


def test_negative_and_zero_amounts_preserved_without_imputing_missing():
    raw = simple_q3().replace('2 1 7 2', '2 1 -7 2').replace('1 1 6 2', '1 1 0 2')
    result = parse('', '2026-10-10', pages=[raw])
    assert result['status'] == 'matched_template'
    values = {row['metric']: row['amount_yuan'] for row in result['financial_proposals']}
    assert values['parent_net_profit'] == '-7'
    assert values['deducted_parent_net_profit'] == '0'


def test_actual_q1_page_footer_and_eps_rows_do_not_contaminate_cash_amounts():
    raw = (ROOT / 'cninfo-600900-2026-q1-accounting.txt').read_text(encoding='utf-8')
    raw += '\f中国长江电力股份有限公司2026 年第一季度报告\n2 / 17\n基本每股收益（元/股） 0.2763 0.2117 30.50\n稀释每股收益（元/股） 0.2763 0.2117 30.50\n加权平均净资产收益率\n（%）\n3.01 2.43\n增加 0.58 个百分点\n本报告期末 上年度末\n'
    result = parse('', '2026-04-30', pages=raw.split('\f'))
    assert result['status'] == 'matched_template'
    cash = next(row for row in result['financial_proposals'] if row['metric'] == 'operating_cash_flow' and row['comparison_basis'] == 'current')
    assert cash['amount_yuan'] == '11710663090.9'


def test_actual_q3_eps_after_cash_row_is_not_cash_column():
    raw = (ROOT / 'cninfo-600900-2025-q3-accounting.txt').read_text(encoding='utf-8')
    raw += '\n基本每股收益（元/股） 0.6186 0.6810 0.6810 -9.16 1.1522 1.1454 1.1454 0.60\n稀释每股收益（元/股） 0.6186 0.6810 0.6810 -9.16 1.1522 1.1454 1.1454 0.60\n本报告期末 上年度末\n'
    result = parse('', '2025-10-31', pages=raw.split('\f'))
    assert result['status'] == 'matched_template'
    cash = next(row for row in result['financial_proposals'] if row['metric'] == 'operating_cash_flow' and row['comparison_basis'] == 'current')
    assert cash['amount_yuan'] == '42895214451.84'


def test_conflicting_unit_or_currency_declarations_do_not_choose_first():
    raw = (ROOT / 'cninfo-600900-2026-q1-accounting.txt').read_text(encoding='utf-8')
    for extra in ('单位：万元 币种：人民币', '单位：元 币种：美元', '单位：千元 币种：人民币'):
        altered = raw.replace('单位：元 币种：人民币', '单位：元 币种：人民币\n' + extra)
        result = parse('', '2026-04-30', pages=[altered])
        assert result['status'] == 'pending_verification'
        assert result['financial_proposals'] == []
