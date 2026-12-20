"""黄金服务边界：保持事实不受 AI 影响，归档与正文绑定。"""
from types import SimpleNamespace

import pytest

from stock_robot.domains.gold.models import GoldRules
from stock_robot.domains.gold.service import is_gold_request, load_rules


@pytest.mark.parametrize("text", [
    "Au99.99",
    "XAUUSD",
    "国际黄金值得买吗？",
])
def test_gold_aliases(text):
    assert is_gold_request(text)


@pytest.mark.parametrize("text", ["山东黄金", "黄金ETF", "黄金首饰价格"])
def test_stock_and_product_names_do_not_route_to_gold(text):
    assert not is_gold_request(text)


def test_unknown_rules_rejected():
    with pytest.raises(ValueError):
        load_rules(SimpleNamespace(get=lambda *_: {"unknown_rule": 1}))


@pytest.mark.parametrize("settings", [
    {"rate_threshold_bp": float("inf")},
    {"total_timeout_seconds": 61},
    {"significant_low_percentile": 90},
    {"annual_days": 1},
])
def test_rules_reject_invalid_budgets_and_thresholds(settings):
    with pytest.raises(ValueError):
        GoldRules(**settings)
