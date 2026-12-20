"""AkShare 指数数据采集测试"""
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from stock_robot.data.providers.akshare import AkShareAdapter


def test_index_valuation_uses_csi_history(mocker):
    from stock_robot.data.schemas import IndexValuationData
    provider = mocker.patch("stock_robot.domains.index.valuation_data.StrategyValuationProvider").return_value
    provider.fetch.return_value = IndexValuationData(symbol="000300", date=date(2026, 10, 28), pe_snapshot=12.76, valuation_valid=False)
    result = AkShareAdapter().fetch("000300", data_type="index_valuation")
    assert result[0].pe_ttm is None
    assert result[0].pe_snapshot == 12.76
    assert result[0].pe_percentile is None
    assert result[0].valuation_valid is False
    provider.fetch.assert_called_once_with("000300", provider="csi", include_daily_pe=True)


def test_index_valuation_routes_chinext_to_cni_snapshot(mocker):
    from stock_robot.data.schemas import IndexValuationData
    provider = mocker.patch("stock_robot.domains.index.valuation_data.StrategyValuationProvider").return_value
    # 2026-10-29探针：国证399006官方2026年9月单张PE31.28、PB5.20，未声明TTM。
    provider.fetch.return_value = IndexValuationData(symbol="399006", date=date(2026, 9, 30), pe_snapshot=31.28, pb=5.2, valuation_valid=False)
    result = AkShareAdapter().fetch("399006", data_type="index_valuation")
    assert result[0].pe_snapshot == 31.28
    assert result[0].pe_ttm is None
    assert result[0].pb == 5.2
    provider.fetch.assert_called_once_with("399006", provider="cni", include_daily_pe=False)


class TestAkShareIndexAdapter:
    def test_fetch_index_price_returns_empty_on_error(self):
        adapter = AkShareAdapter()
        result = adapter.fetch("INVALID_INDEX", data_type="index_price")
        assert result == []


def test_fetch_index_price_computes_change_pct_without_column(mocker):
    """指数源无涨跌幅列（安装版 akshare 现状）：按前收盘计算，首行为 None"""

    def _mock_em(symbol):
        return pd.DataFrame([
            {"date": "2026-07-01", "open": "3000.0", "high": "3050.0", "low": "2990.0",
             "close": "3000.0", "volume": 100000, "amount": 5.0e8},
            {"date": "2026-07-02", "open": "3010.0", "high": "3060.0", "low": "3000.0",
             "close": "3030.0", "volume": 110000, "amount": 5.5e8},
        ])

    mocker.patch("akshare.stock_zh_index_daily_em", side_effect=_mock_em)
    mocker.patch("akshare.stock_zh_index_daily", return_value=pd.DataFrame())
    mocker.patch("akshare.stock_zh_index_daily_tx", return_value=pd.DataFrame())
    adapter = AkShareAdapter()
    results = adapter.fetch("000300", data_type="index_price", index_style="broad")
    assert len(results) == 2
    assert results[0].change_pct is None  # 首行无前收盘
    assert results[1].change_pct == pytest.approx(1.0)  # (3030-3000)/3000*100


def test_fetch_index_price_uses_pct_column(mocker):
    """指数源提供涨跌幅列时取列值（列优先于前收盘计算）"""

    def _mock_em(symbol):
        return pd.DataFrame([
            {"date": "2026-07-01", "open": "3000.0", "high": "3050.0", "low": "2990.0",
             "close": "3000.0", "volume": 100000, "amount": 5.0e8, "涨跌幅": "1.20"},
            {"date": "2026-07-02", "open": "3010.0", "high": "3060.0", "low": "3000.0",
             "close": "3030.0", "volume": 110000, "amount": 5.5e8, "涨跌幅": "1.00"},
        ])

    mocker.patch("akshare.stock_zh_index_daily_em", side_effect=_mock_em)
    mocker.patch("akshare.stock_zh_index_daily", return_value=pd.DataFrame())
    mocker.patch("akshare.stock_zh_index_daily_tx", return_value=pd.DataFrame())
    adapter = AkShareAdapter()
    results = adapter.fetch("000300", data_type="index_price", index_style="broad")
    assert len(results) == 2
    assert results[0].change_pct == pytest.approx(1.2)
    assert results[1].change_pct == pytest.approx(1.0)


def test_nonempty_but_old_or_truncated_index_sources_do_not_stop_fallback(mocker):
    end = datetime.now().astimezone().date() - timedelta(days=1)

    def frame(days, lag):
        return pd.DataFrame([{"date": (end - timedelta(days=lag + i)).isoformat(),
                              "open": 100, "close": 100, "high": 101, "low": 99, "volume": 100}
                             for i in reversed(range(days))])

    mocker.patch("akshare.stock_zh_index_daily_em", return_value=frame(100, 35))
    mocker.patch("akshare.stock_zh_index_daily", return_value=frame(2, 0))
    mocker.patch("akshare.stock_zh_index_daily_tx", return_value=frame(90, 0))
    result = AkShareAdapter().fetch_result("000300", data_type="index_price", index_style="broad")
    assert len(result.rows) == 90 and result.rows[-1].trade_date == end
    assert result.rows[-1]._data_source.startswith("腾讯")


def test_sw_daily_backup_uses_only_confirmed_closes(mocker):
    from stock_robot.data.schemas import IndexClosePriceData

    mocker.patch("akshare.index_hist_sw", side_effect=TimeoutError())
    response = mocker.patch("stock_robot.domains.index.valuation_data.collection_get").return_value
    end = datetime.now().astimezone().date() - timedelta(days=1)
    days = [end - timedelta(days=i) for i in range(6) if (end - timedelta(days=i)).weekday() < 5]
    rows = [{"swindexcode": "801780", "bargaindate": day.isoformat(), "closeindex": 100 - i}
            for i, day in enumerate(days)]
    response.json.return_value = {"code": "200", "data": {"count": len(rows), "results": rows}}
    adapter = AkShareAdapter()
    result = adapter.fetch("801780", data_type="index_price", index_style="sector")
    assert isinstance(result[-1], IndexClosePriceData) and result[-1].close == 100
    assert result[-1].change_pct == pytest.approx(100 / 99)
    assert not adapter.fetch("801790", data_type="index_price", index_style="sector")


def test_fetch_index_price_sector_accepts_chinese_columns(mocker):
    """申万行业指数接口返回中文列名时，应正常解析而不是整批跳过"""

    def _mock_sw(symbol):
        return pd.DataFrame([
            {"日期": "2026-07-01", "开盘": "3000.0", "最高": "3050.0",
             "最低": "2990.0", "收盘": "3000.0", "成交量": 100000,
             "成交额": 5.0e8, "涨跌幅": "1.20"},
            {"日期": "2026-07-02", "开盘": "3010.0", "最高": "3060.0",
             "最低": "3000.0", "收盘": "3030.0", "成交量": 110000,
             "成交额": 5.5e8, "涨跌幅": "1.00"},
        ])

    sw = mocker.patch("akshare.index_hist_sw", side_effect=_mock_sw)
    mocker.patch("stock_robot.domains.index.valuation_data.sw_daily_closes", return_value=[])
    adapter = AkShareAdapter()
    results = adapter.fetch("801010", data_type="index_price", index_style="sector")

    sw.assert_called_once_with(symbol="801010")
    assert len(results) == 2
    assert results[0].symbol == "801010"
    assert results[0].close == pytest.approx(3000.0)
    assert results[0].turnover == pytest.approx(5.0)
    assert results[1].change_pct == pytest.approx(1.0)


def test_fetch_overseas_index_falls_back_to_sina_hk(mocker):
    """东财全球指数接口失败时回退新浪港股日线源（HSI 走 stock_hk_index_daily_sina）"""

    def _mock_sina(symbol):
        return pd.DataFrame([
            {"date": "2026-07-01", "open": 25000.0, "high": 25200.0,
             "low": 24900.0, "close": 25100.0, "volume": 1000},
            {"date": "2026-07-02", "open": 25100.0, "high": 25300.0,
             "low": 25000.0, "close": 25200.0, "volume": 1200},
        ])

    mocker.patch("akshare.index_global_hist_em", side_effect=ConnectionError("东财失效"))
    sina = mocker.patch("akshare.stock_hk_index_daily_sina", side_effect=_mock_sina)
    adapter = AkShareAdapter()
    results = adapter.fetch("HSI", data_type="index_price", index_style="overseas")
    sina.assert_called_once_with(symbol="HSI")
    assert len(results) == 2
    assert results[0].close == pytest.approx(25100.0)
    assert results[1].change_pct == pytest.approx(0.4)


@pytest.mark.parametrize("primary_rows", [[], [{"日期": "2026-07-01"}]], ids=["empty", "malformed"])
def test_fetch_overseas_index_falls_back_to_sina_us(mocker, primary_rows):
    """东财无可解析日线时使用新浪的同指数行情。"""

    def _mock_us(symbol):
        return pd.DataFrame([
            {"date": "2026-07-01", "open": 5000.0, "high": 5050.0,
             "low": 4980.0, "close": 5020.0, "volume": 1000},
        ])

    mocker.patch("akshare.index_global_hist_em", return_value=pd.DataFrame(primary_rows))
    us = mocker.patch("akshare.index_us_stock_sina", side_effect=_mock_us)
    adapter = AkShareAdapter()
    results = adapter.fetch("SPX", data_type="index_price", index_style="overseas")
    us.assert_called_once_with(symbol=".INX")
    assert len(results) == 1
    assert results[0].close == pytest.approx(5020.0)
    assert results[0]._data_source == "新浪全球指数历史（东方财富回退）"


def test_fetch_overseas_index_unknown_symbol_returns_empty(mocker):
    """无新浪映射的海外符号且东财失败时返回空列表而非崩溃"""
    mocker.patch("akshare.index_global_hist_em", side_effect=ConnectionError("东财失效"))
    adapter = AkShareAdapter()
    results = adapter.fetch("UNKNOWN_INDEX", data_type="index_price", index_style="overseas")
    assert results == []


def test_index_history_result_reports_source_and_state(monkeypatch):
    frame = pd.DataFrame({"date": ["2024-01-02"], "close": [3500.0]})
    monkeypatch.setattr("stock_robot.data.providers.akshare._ak_csindex", lambda **_: frame)
    from stock_robot.data.providers.akshare import fetch_index_history_result

    result = fetch_index_history_result("000300", "20240101", "20240131")
    assert result.value is frame
    assert result.record.source == "中证指数官网"
    assert result.record.result_state == "complete"
    assert result.record.collected_at is not None


def test_index_history_result_empty_and_safe_failure(monkeypatch):
    from stock_robot.data.providers.akshare import fetch_index_history_result

    monkeypatch.setattr("stock_robot.data.providers.akshare._ak_csindex", lambda **_: None)
    empty = fetch_index_history_result("000300", "20240101", "20240131")
    assert empty.value is None
    assert empty.record.result_state == "empty"

    def fail(**kwargs):
        raise TimeoutError("敏感的上游细节")

    monkeypatch.setattr("stock_robot.data.providers.akshare._ak_csindex", fail)
    failed = fetch_index_history_result("000300", "20240101", "20240131")
    assert failed.value is None
    assert failed.record.result_state == "failed"
    assert failed.record.error_kind == "timeout"
    assert "敏感的上游细节" not in failed.record.error_message

@pytest.mark.parametrize('timestamp, source', [(float('nan'), float('nan')), ('not-a-date', '媒体'), (pd.NaT, pd.NA)])
def test_index_news_invalid_metadata_stays_missing(mocker, timestamp, source):
    from stock_robot.data.schemas import AnalysisTarget, IndexAnalysisContext
    from stock_robot.domains.index.analysis.sentiment import IndexSentimentAnalyzer
    mocker.patch('akshare.stock_news_main_em', return_value=pd.DataFrame([{'title':'真实标题','pub_time':timestamp,'source':source}]), create=True)
    news = AkShareAdapter().fetch('000300', data_type='index_sentiment')[0]
    item = news.index_items[0]
    assert item['published_at'] is None
    if not isinstance(source, str):
        assert item['source'] == '未记录'
    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type='index',symbol='000300',name='沪深300',index_style='broad'), news_items=news.index_items)
    assert IndexSentimentAnalyzer().analyze(ctx).status != 'ok'


def test_index_news_preserves_valid_date_and_fallback(mocker):
    mocker.patch('akshare.stock_news_main_em', return_value=pd.DataFrame([{'title':'真实标题','pub_time':float('nan'),'publish_time':'2026-10-29 09:30:00','source':'来源媒体'}]), create=True)
    item=AkShareAdapter().fetch('000300',data_type='index_sentiment')[0].index_items[0]
    assert item['published_at'] == '2026-10-29 09:30:00'
    assert item['source'] == '来源媒体'


def test_index_news_cache_preserves_known_endpoint_source(mocker, tmp_path):
    from stock_robot.domains.index.request_cache import IndexRequestCache
    mocker.patch("akshare.stock_news_main_em", side_effect=AttributeError, create=True)
    mocker.patch("akshare.stock_news_main_cx", return_value=pd.DataFrame([{"title":"财新标题","pub_time":"2026-10-29 09:30:00","source":float("nan"),"url":"https://www.caixin.com/example"}]))
    cache=IndexRequestCache(tmp_path/"news-cache.db")
    first=cache.fetch_cached(AkShareAdapter(),"000300","index_sentiment")
    assert first.record is not None
    assert first.record.source == "财新要闻接口"
    assert first.rows[0].index_items[0]["source"] == "未记录"
    cached=cache.fetch_cached(AkShareAdapter(),"000300","index_sentiment")
    assert cached.record is not None
    assert cached.record.source == "财新要闻接口"
    assert cached.record.cache_status == "cache"


def test_index_news_old_cache_recovers_known_source_from_link(mocker, tmp_path):
    import json
    from datetime import datetime

    from stock_robot.domains.index.request_cache import IndexRequestCache
    cache=IndexRequestCache(tmp_path/"old-cache.db")
    payload={"rows":[{"symbol":"000300","date":"2026-10-29","headlines":["标题"],"index_items":[{"title":"标题","source":"nan","published_at":"nan","url":"https://www.caixin.com/article"}]}],"record":{"source":"来源未记录","collected_at":datetime.now().astimezone().isoformat()}}
    cache.cache.put("index_sentiment","000300:","status",json.dumps(payload),300)
    result=cache.fetch_cached(mocker.Mock(),"000300","index_sentiment")
    assert result.record is not None
    assert result.record.source == "财新要闻（缓存原始链接）"

@pytest.mark.parametrize('symbol,provider', [('000016','csi'), ('399001','cni')])
def test_existing_broad_indices_keep_verified_official_valuation(mocker,symbol,provider):
    from stock_robot.data.schemas import IndexValuationData
    from stock_robot.data.storage.index_mapping import IndexMapping
    entry=IndexMapping().lookup(symbol)
    assert entry is not None and entry.provider == provider and entry.source_url
    source=mocker.patch('stock_robot.domains.index.valuation_data.StrategyValuationProvider').return_value
    source.fetch.return_value=IndexValuationData(symbol=symbol,date=date(2026,9,30),pe_snapshot=10.95,pb=1.15,valuation_valid=False)
    source.fetch_current.return_value=source.fetch.return_value
    result=AkShareAdapter().fetch(symbol,data_type='index_valuation')
    assert result and result[0].pe_snapshot == 10.95 and result[0].pe_ttm is None
    source.fetch.assert_called_once_with(symbol, provider=provider, include_daily_pe=provider in {"csi", "sse"})


def test_verified_sse50_official_layout_keeps_valuation():
    from pathlib import Path

    from stock_robot.domains.index.valuation_factsheet import parse_factsheet_text
    # 中证官方上证50单张，2026-10-29采样，保留2026-09-30两页真实文本布局。
    text=(Path(__file__).resolve().parents[2]/'resources/index/csi-000016-valuation-factsheet-20260930.txt').read_text(encoding='utf-8')
    result=parse_factsheet_text(text,'000016','csi',date(2026,10,29))
    assert result['pe_snapshot']==10.95
    assert result['pb']==1.15
    assert result['as_of']==date(2026,9,30)


def test_us_index_valuation_is_not_supported():
    adapter = AkShareAdapter()
    assert adapter._fetch_index_valuation("SPX") == []
    record = adapter.get_collection_error()
    assert record is not None and record.error_kind == "not_supported"


def test_eastmoney_spx_uses_historical_open_and_close(mocker):
    # 东方财富 SPX 2026-11-17 历史日线探针单行，字段口径与新浪同日交叉核验。
    eastmoney = mocker.patch("akshare.index_global_hist_em", return_value=pd.DataFrame([{
        "日期": "2026-11-17", "代码": "SPX", "名称": "标普500", "今开": 7411.02,
        "最新价": 7340.53, "最高": 7415.37, "最低": 7288.34, "振幅": 1.71,
    }]))
    # 单行历史仍应触发补查。备源无数据时，主源的原始开收盘字段须完整保留。
    sina = mocker.patch("akshare.index_us_stock_sina", return_value=pd.DataFrame())

    result = AkShareAdapter().fetch("SPX", data_type="index_price", index_style="overseas")

    eastmoney.assert_called_once_with(symbol="标普500")
    sina.assert_called_once_with(symbol=".INX")
    assert len(result) == 1
    row = result[0]
    assert row.trade_date == date(2026, 11, 17)
    assert (row.open, row.high, row.low, row.close) == (7411.02, 7415.37, 7288.34, 7340.53)
    assert row._data_source == "东方财富全球指数历史"


@pytest.mark.parametrize(("query", "sina_name", "market", "currency"), [
    ("日经225", "日经225指数", "jp", "JPY"),
    ("EURO STOXX 50", "欧洲Stoxx50指数", "eurozone", "EUR"),
])
def test_global_index_reports_use_valid_closed_daily_rows(mocker, query, sina_name, market, currency):
    from datetime import UTC, datetime

    from stock_robot.data.schemas import (
        AnalysisTarget,
        IndexAnalysisContext,
        IndexClosePriceData,
    )
    from stock_robot.data.storage.index_mapping import IndexMapping
    from stock_robot.domains.index.analysis.performance import IndexPerformanceAnalyzer
    from stock_robot.domains.index.analysis.technical import IndexTechnicalAnalyzer
    from stock_robot.domains.index.build_single import (
        IndexReportBuilder,
        render_index_report_markdown,
    )

    mocker.patch("stock_robot.data.processing.global_index.market_now", return_value=datetime(2026, 7, 2, 3, tzinfo=UTC))
    mocker.patch("akshare.index_global_hist_em", side_effect=ConnectionError("东财断连"))
    mocker.patch("stock_robot.data.processing.global_index.fetch_naver_kospi_frame", side_effect=ConnectionError("Naver 断连"))
    mocker.patch("stock_robot.data.processing.global_index.fetch_stoxx_daily_frame", side_effect=ConnectionError("STOXX 断连"))
    history = mocker.patch("akshare.index_global_hist_sina", return_value=pd.DataFrame([
        {"date": "2026-07-02", "open": 105, "high": 110, "low": 100, "close": 110, "volume": 0},
        {"date": "2026-07-01", "open": 98, "high": 98, "low": 97, "close": 100, "volume": 0},
        {"date": "2026-06-30", "open": 95, "high": 101, "low": 90, "close": 95, "volume": 0},
    ]))
    entry = IndexMapping().resolve(query)
    assert entry is not None and entry.market == market and entry.supported
    result = AkShareAdapter().fetch_result(entry.symbol, market=market, data_type="index_price", index_style="overseas")
    history.assert_called_once_with(symbol=sina_name)
    assert [row.trade_date for row in result.rows] == [date(2026, 6, 30), date(2026, 7, 1)]
    assert isinstance(result.rows[-1], IndexClosePriceData)
    target = AnalysisTarget(target_type="index", market=market, symbol=entry.symbol, name=entry.name, index_style="overseas")
    assert result.record is not None
    ctx = IndexAnalysisContext(target=target, price_data=result.rows, collection_records={"index_price": result.record})
    report = IndexReportBuilder().build(ctx, [
        IndexTechnicalAnalyzer().analyze(ctx), IndexPerformanceAnalyzer().analyze(ctx),
    ])
    markdown = render_index_report_markdown(report)
    assert currency in markdown and "新浪全球指数历史" in markdown and "2026-07-01" in markdown
    assert report.section_performance is not None
    assert report.section_performance["metrics"]["return_pct"] == pytest.approx(100 / 95 * 100 - 100)
    assert report.section_technical["metrics"]["atr_20"] is None


def test_stoxx_keeps_compiler_close_and_only_matching_intraday_ranges(mocker):
    from datetime import UTC, datetime

    from stock_robot.data.processing.global_index import STOXX_PRICE_SOURCE
    from stock_robot.data.schemas import IndexClosePriceData, IndexPriceData

    mocker.patch("stock_robot.data.processing.global_index.market_now", return_value=datetime(2026, 7, 3, 19, tzinfo=UTC))
    mocker.patch("stock_robot.data.processing.global_index.fetch_stoxx_daily_frame", return_value=pd.DataFrame([
        {"date": "2021-07-02", "close": 70},
        {"date": "2026-07-02", "close": 100},
        {"date": "2026-07-03", "close": 105},
    ]))
    mocker.patch("akshare.index_global_hist_em", side_effect=ConnectionError("东财断连"))
    mocker.patch("akshare.index_global_hist_sina", return_value=pd.DataFrame([
        {"date": "2026-07-02", "open": 98, "high": 100, "low": 96, "close": 100},
        {"date": "2026-07-03", "open": 100, "high": 108, "low": 98, "close": 101},
    ]))
    result = AkShareAdapter().fetch_result("SX5E", market="eurozone", data_type="index_price", index_style="overseas")

    assert result.record is not None and STOXX_PRICE_SOURCE in result.record.source
    assert [row.close for row in result.rows] == [70, 100, 105]
    assert isinstance(result.rows[0], IndexClosePriceData)
    assert isinstance(result.rows[1], IndexPriceData)
    assert isinstance(result.rows[2], IndexClosePriceData)
    assert result.rows[2].change_pct == pytest.approx(5)


def test_nasdaq_index_history_uses_identity_and_closed_sessions(mocker):
    from datetime import UTC, datetime

    from stock_robot.data.schemas import IndexClosePriceData

    def row(day, close, symbol="XNDX"):
        return {"x": datetime(2026, 12, day, tzinfo=UTC).timestamp() * 1000,
                "y": close, "FPSymbol": symbol, "Open": 150, "High": 130, "Low": 90}

    mocker.patch("stock_robot.data.providers.nasdaq_index.market_now", return_value=datetime(2026, 12, 4, 20, tzinfo=UTC))
    response = mocker.patch("stock_robot.data.providers.nasdaq_index.requests.post").return_value
    response.json.return_value = [row(3, 110), row(2, 100), row(4, 120)]
    adapter = AkShareAdapter()
    result = adapter.fetch_result("XNDX", data_type="index_price", market="us", nasdaq_symbol="XNDX")
    assert all(isinstance(point, IndexClosePriceData) for point in result.rows)
    assert [(point.low, point.high) for point in result.rows] == [(90, 130), (90, 130)]
    assert all(not hasattr(point, "open") for point in result.rows)
    assert [(point.trade_date, point.close) for point in result.rows] == [
        (date(2026, 12, 2), 100), (date(2026, 12, 3), 110),
    ]
    assert result.rows[-1].change_pct == pytest.approx(10)
    assert result.record and result.record.source.startswith("Nasdaq")

    response.json.return_value = [row(2, 100, "NDX"), row(3, 110)]
    failed = adapter.fetch_result("XNDX", data_type="index_price", market="us", nasdaq_symbol="XNDX")
    assert not failed.rows
    assert failed.record and failed.record.result_state == "failed"


def test_nasdaq_history_filters_real_exchange_holidays():
    from datetime import UTC, datetime

    from stock_robot.data.providers.nasdaq_index import _parse_history

    days = [date(2021, 12, 31), date(2022, 1, 17), date(2025, 1, 8),
            date(2025, 1, 9), date(2026, 11, 26), date(2026, 11, 27)]
    rows = [
        {"x": datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() * 1000,
         "y": 100 + i, "FPSymbol": "NQUSB"}
        for i, day in enumerate(days)
    ]
    result = _parse_history(rows, "NQUSB", days[-1])
    assert [point.trade_date for point in result] == [days[0], days[2], days[-1]]
