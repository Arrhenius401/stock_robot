import pytest

from stock_robot.core.numbers import parse_cn_number


def test_chinese_unit_multipliers():
    assert parse_cn_number("-3.54亿") == pytest.approx(-3.54e8)
    assert parse_cn_number("7,217.13万") == pytest.approx(7.21713e7)
    assert parse_cn_number("1.2万亿") == pytest.approx(1.2e12)


def test_numbers_without_units():
    assert parse_cn_number("123.45") == pytest.approx(123.45)
    assert parse_cn_number(100) == 100.0


def test_missing_and_invalid_values():
    assert parse_cn_number(None) is None
    assert parse_cn_number("--") is None
    assert parse_cn_number("abc") is None
