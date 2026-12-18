
from stock_robot.core.symbols import (
    normalize_symbol,
    normalize_us_symbol,
    validate_analyze_symbol,
    validate_symbol,
)


class TestNormalizeSymbol:
    def test_pads_to_six_digits(self):
        assert normalize_symbol("1") == "000001"
        assert normalize_symbol("sz000001") == "000001"
        assert normalize_symbol("sh600036") == "600036"

    def test_normalizes_hk_symbol(self):
        assert normalize_symbol("00700") == "00700.HK"
        assert normalize_symbol("00700.HK") == "00700.HK"
        assert normalize_symbol("hk00700") == "00700.HK"


class TestValidateSymbol:
    def test_invalid_prefix_mismatch_sh_on_sz_code(self):
        """sh 前缀不能用于深交所代码"""
        assert validate_symbol("sh000001") is False

class TestUsSymbol:
    def test_normalize_us(self):
        assert normalize_us_symbol("aapl") == "AAPL"
        assert normalize_us_symbol("aapl.us") == "AAPL"
        assert normalize_us_symbol("BRK.B") == "BRK.B"
        assert normalize_us_symbol("BRK-B") == "BRK.B"
        assert normalize_us_symbol("BF-B") == "BF.B"

    def test_validate_analyze_symbol(self):
        assert validate_analyze_symbol("AAPL") is True
        assert validate_analyze_symbol("600519") is True
        assert validate_analyze_symbol("00700.HK") is True
        assert validate_analyze_symbol("") is False
        assert validate_analyze_symbol("AAPL US") is False
        # 旧入口保持 A 股/港股语义，回测等不会误收美股。
        assert validate_symbol("AAPL") is False
