"""策略指数目录与ETF跟踪关系回归测试。"""
import pytest

from stock_robot.data.storage.index_mapping import IndexMapping


def test_catalog_separates_low_volatility_indices():
    mapping = IndexMapping()
    for name, code in [("沪深300红利低波动", "930740"), ("中证红利低波动100", "930955"),
                       ("h30269", "H30269"), ("国证自由现金流", "980092"), ("中证现金流", "932365")]:
        entry = mapping.resolve(name)
        assert entry is not None
        assert entry.symbol == code
    cashflow = mapping.lookup("980092")
    assert cashflow is not None
    assert cashflow.provider == "cni"
    assert len(mapping.search("红利")) >= 5


def test_ambiguous_name_is_not_arbitrarily_resolved():
    with pytest.raises(ValueError, match="多个指数"):
        IndexMapping().resolve("自由现金流")


def test_legacy_csv_remains_loadable(tmp_path):
    path = tmp_path / "legacy.csv"
    path.write_text("symbol,name,index_style,market\n000300,沪深300,broad,a-shares\n", encoding="utf-8")
    entry = IndexMapping(path).resolve("000300")
    assert entry is not None
    assert entry.name == "沪深300"
    assert entry.strategy_kind == ""
