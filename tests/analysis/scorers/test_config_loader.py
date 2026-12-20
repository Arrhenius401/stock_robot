"""ConfigLoader 单元测试"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / "src"))

from stock_robot.analysis.config_loader import ConfigLoader

CONFIG_DIR = Path(__file__).parent.parent.parent.parent / "src" / "stock_robot" / "analysis" / "config"


class TestConfigLoader:
    @pytest.fixture
    def loader(self):
        return ConfigLoader(CONFIG_DIR)

    def test_load_unknown_industry_falls_back(self, loader):
        """未映射的行业降级为高端制造 + GeneralScorer"""
        cfg = loader.load("不存在的行业")
        assert cfg["meta"]["strategy_key"] == "GeneralScorer"

    def test_load_electronics_override(self, loader):
        """电子行业覆写 ROE 阈值"""
        cfg = loader.load("电子")
        assert cfg["meta"]["strategy_key"] == "TechGrowthScorer"
        assert cfg["financial"]["roe"]["max_score"] == 1.5
