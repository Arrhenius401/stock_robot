"""发行人类型分类的保守边界。"""
from datetime import date

from stock_robot.domains.stock.governance.issuer_type import classify_issuer


def test_positive_license_matches():
    assert classify_issuer('平安银行股份有限公司', 'J 金融业')['issuer_type'] == 'bank'
    assert classify_issuer('中国平安保险(集团)股份有限公司', 'J 金融业')['issuer_type'] == 'insurance'
    assert classify_issuer('中信证券股份有限公司', 'J 金融业')['issuer_type'] == 'securities'
    assert classify_issuer('建元信托股份有限公司', 'J 金融业')['issuer_type'] == 'other_financial'


def test_ordinary_requires_non_financial_industry_and_name():
    result = classify_issuer('合成制造股份有限公司', 'C 制造业')
    assert result['issuer_type'] == 'ordinary' and result['status'] == 'verified'
    assert classify_issuer('上海陆家嘴金融贸易区开发股份有限公司', '房地产')['issuer_type'] == 'ordinary'
    assert classify_issuer('中油资本股份有限公司', 'J 金融业')['status'] == 'unclassified_financial'
    assert classify_issuer('渤海租赁股份有限公司', 'L 商务服务')['status'] == 'unclassified_financial'
    assert classify_issuer('东方财富信息股份有限公司', 'J 金融业')['status'] == 'unclassified_financial'
    assert classify_issuer('', 'C 制造业')['status'] == 'pending_verification'


def test_unverified_issuer_does_not_pass_security_condition():
    from stock_robot.domains.stock.archive.admission import evaluate_common_admission
    from stock_robot.domains.stock.research.company_profile_admission import (
        merge_common_profile,
    )

    day = date(2026, 11, 7)
    manual = evaluate_common_admission('600000', [], day)
    source = {'symbol': '600000', 'evaluation_as_of': day.isoformat(), 'status': 'current',
              'as_of': day.isoformat(), 'checks': [],
              'security_market': {'symbol': '600000', 'status': 'verified', 'exchange': 'SSE',
                                  'security_type': 'ordinary_a', 'issuer_type': None,
                                  'issuer_type_status': 'unavailable'}}
    result = merge_common_profile(manual, source, day)
    security = next(row for row in result['checks'] if row['code'] == 'security')
    assert security['outcome'] == 'pending_verification'
