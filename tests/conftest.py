import pandas as pd
import pytest


@pytest.fixture
def verified_fx(mocker):
    """与币种折算无关的日期/门禁用例显式采用合成 1:1 汇率，禁止联网。"""
    from stock_robot.data.providers.fx_rates import FxRate

    mocker.patch("stock_robot.data.providers.fx_rates.rate_on", side_effect=lambda currency, target="CNY", *, day:
                 FxRate(currency, target, 1.0, (day,)))
    mocker.patch("stock_robot.data.providers.fx_rates.average_rate", side_effect=lambda currency, start, end, target="CNY":
                 FxRate(currency, target, 1.0, (start, end)))


@pytest.fixture(autouse=True)
def _test_defaults(mocker, tmp_path_factory):
    """全局测试默认：新数据源不可用则自动回退到已被 mock 覆盖的旧数据源"""
    for api in ("abstract", "cash", "debt"):
        mocker.patch(f"akshare.stock_financial_{api}_new_ths",
                     side_effect=ConnectionError("mock: use legacy financial"))
    mocker.patch("akshare.stock_zh_a_daily", side_effect=ConnectionError("mock: use fallback"))
    mocker.patch("akshare.stock_financial_debt_ths", side_effect=ConnectionError("mock: use fallback"))
    # 管道测试不访问新增主营页面；适配器测试直接调用原函数并单独替换HTTP。
    from stock_robot.data.collection_state import ValueResult, make_record

    mocker.patch("stock_robot.core.pipeline.load_business_profile_result",
                 return_value=ValueResult({"status": "unavailable", "main_business": ""},
                                          make_record("主营资料", "failed")))
    mocker.patch("stock_robot.data.providers.latest_quote.load_latest_quote", return_value={"status": "unavailable"})
    mocker.patch("stock_robot.data.providers.latest_quote.load_hk_quote", return_value={"status": "unavailable"})
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={"price": None})
    mocker.patch("stock_robot.data.providers.us_nasdaq.get", side_effect=ConnectionError("mock: Nasdaq unavailable"))
    mocker.patch("stock_robot.data.providers.cn_margin.get", side_effect=ConnectionError("mock: Eastmoney margin unavailable"))
    mocker.patch("stock_robot.data.providers.us_filings.fetch_filings", return_value=[])
    # 东财个股信息接口（含行业/总股本字段）全局 mock，行业判定与总股本反推不依赖网络
    mocker.patch("akshare.stock_individual_info_em",
                 return_value=pd.DataFrame({"item": ["行业", "总股本"],
                                            "value": ["银行", "194.05亿"]}))

    # 新增来源的成功缓存逐测试隔离，不读写开发者真实运行缓存。
    from stock_robot.data.cache.manager import CacheManager
    cache_path = None

    def source_cache():
        nonlocal cache_path
        if cache_path is None:
            cache_path = tmp_path_factory.mktemp("source-success") / "cache.db"
        return CacheManager(cache_path)

    mocker.patch("stock_robot.data.providers.a_valuation_history._source_cache", side_effect=source_cache)
    mocker.patch("stock_robot.data.providers.a_valuation_history._query_baostock", side_effect=ConnectionError("mock: BaoStock unavailable"))
    mocker.patch("stock_robot.data.providers.us_sec._source_cache", side_effect=source_cache)
    mocker.patch("stock_robot.data.providers.us_sec.get", side_effect=ConnectionError("mock: SEC unavailable"))
    mocker.patch("stock_robot.data.providers.hk_ths_financial.get", side_effect=ConnectionError("mock: 同花顺港股财报不可用"))
    mocker.patch("stock_robot.data.providers.fx_rates._source_cache", side_effect=source_cache)
    mocker.patch("stock_robot.data.providers.fx_rates._request", side_effect=ConnectionError("mock: FX unavailable"))
    mocker.patch("stock_robot.data.providers.fx_rates._request_ecb", side_effect=ConnectionError("mock: ECB unavailable"))
    mocker.patch("akshare.stock_value_em", side_effect=ConnectionError("mock: valuation unavailable"))
    mocker.patch("akshare.stock_financial_hk_analysis_indicator_em", side_effect=ConnectionError("mock: indicator unavailable"))
