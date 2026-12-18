"""美股取数：行情、财务、估值、新闻与 TTM 的离线单元测试。"""
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from stock_robot.data.providers.us_stock import (
    us_financials,
    us_history,
    us_news,
    us_ttm,
    us_valuation,
)
from stock_robot.data.schemas import FinancialData


def test_statement_cache_is_shared_between_analyses_but_refresh_bypasses_it(tmp_path, mocker):
    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.collection_runtime import CollectionRuntime
    from stock_robot.data.providers.us_stock import _statement

    statement = {"2025-12-31": {"_meta": {"currency": "USD", "notice": "2026-01-15",
                                          "accounting": "US GAAP"}, "004013999": 500.0}}
    source = mocker.patch("stock_robot.data.providers.us_stock._load_statement", return_value=statement)
    cache = CacheManager(tmp_path / "cache.db")
    with CollectionRuntime(interval=0) as runtime:
        for refresh in (False, False, True):
            with runtime.scope(cache=cache, refresh=refresh):
                first = _statement("AAPL", "资产负债表")
                assert first == statement
                first["2025-12-31"]["004013999"] = 1
                assert _statement("AAPL", "资产负债表") == statement
        assert source.call_count == 2
        with runtime.scope(cache=cache):
            assert _statement("MSFT", "资产负债表") == statement
        assert source.call_count == 3


def test_failed_statement_refresh_never_returns_expired_data_as_live(tmp_path, mocker, monkeypatch):
    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.collection_runtime import CollectionRuntime
    from stock_robot.data.providers.us_stock import _statement

    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    source = mocker.patch("stock_robot.data.providers.us_stock._load_statement", return_value={
        "2025-12-31": {"_meta": {"currency": "USD"}, "004013999": 5.0}})
    cache = CacheManager(tmp_path / "cache.db")
    with CollectionRuntime(interval=0) as runtime:
        with runtime.scope(cache=cache):
            _statement("AAPL", "资产负债表")
        clock[0] += 21600
        source.side_effect = ConnectionError("source failed")
        with runtime.scope(cache=cache), pytest.raises(ConnectionError):
            _statement("AAPL", "资产负债表")
        assert source.call_count == 2


def test_explicit_financial_refresh_overrides_nonrefresh_scope(tmp_path, mocker):
    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.collection_runtime import CollectionRuntime

    frames = _statement_frames()
    for periods in frames.values():
        for row in periods.values():
            row["_meta"] = {"currency": "USD"}
    source = mocker.patch("stock_robot.data.providers.us_stock._load_statement", side_effect=lambda _, name: frames[name])
    cache = CacheManager(tmp_path / "cache.db")
    with CollectionRuntime(interval=0) as runtime, runtime.scope(cache=cache):
        first = us_financials("MSFT")
        assert source.call_count == 3
        assert us_financials("MSFT", refresh_cache=True) == first
        assert source.call_count == 6


@pytest.mark.parametrize("old_period,clock_backwards", [
    ("2026-06-30", False), ("2026-09-30", False), ("2026-09-30", True),
])
def test_concurrent_statement_refresh_preserves_newer_facts(tmp_path, mocker, monkeypatch, old_period, clock_backwards):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.collection_runtime import CollectionRuntime
    from stock_robot.data.providers.us_stock import _statement

    started, release = Event(), Event()
    calls = []
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])

    def load(*args):
        calls.append(1)
        if len(calls) == 1:
            started.set()
            assert release.wait(3)
            period, value = old_period, 1.0
        else:
            period, value = "2026-09-30", 2.0
        return {period: {"_meta": {"currency": "USD"}, "004013999": value}}

    source = mocker.patch("stock_robot.data.providers.us_stock._load_statement", side_effect=load)
    cache = CacheManager(tmp_path / "cache.db")
    with CollectionRuntime(interval=0) as runtime, ThreadPoolExecutor(max_workers=2) as pool:
        def fetch(refresh):
            with runtime.scope(cache=cache, refresh=refresh):
                return _statement("AAPL", "资产负债表")

        slow = pool.submit(fetch, True)
        try:
            assert started.wait(3)
            if clock_backwards:
                clock[0] -= 1
            newest = pool.submit(fetch, True).result(timeout=3)
        finally:
            release.set()
        if old_period < "2026-09-30":
            with pytest.raises(ValueError, match="报表期早于"):
                slow.result(timeout=3)
        else:
            slow.result(timeout=3)
        assert fetch(False) == newest
        assert set(newest) == {"2026-09-30"}
        assert source.call_count == 2


def _price_frame(start: date, days: int = 60) -> pd.DataFrame:
    rows = []
    for index in range(days):
        close = 10 + index * 0.5
        rows.append({
            "date": start + timedelta(days=index),
            "open": close - 0.2, "high": close + 0.4, "low": close - 0.6,
            "close": close, "volume": 1000 + index,
        })
    return pd.DataFrame(rows)


def _statement_frames() -> dict[str, Any]:
    periods = ("2025-09-26", "2025-12-26", "2026-03-27", "2026-06-26", "2026-09-25")
    income = {}
    cash = {}
    for index, period in enumerate(periods):
        revenue = 100 + index * 10
        income[period] = {
            "004001999": revenue,
            "004015999": 10 + index,
            "004005999": revenue * 0.7,
            "004017003": 1.0 + index,
        }
        cash[period] = {"003999": 20 + index}
    # 资产负债表缺失最新期，验证回退到最近可得日期并标注 ROE 分母。
    balance = {
        periods[0]: {"004005999": 1000, "004013999": 500, "004017999": 500},
        periods[1]: {"004005999": 1010, "004013999": 505, "004017999": 505},
        periods[2]: {"004005999": 1020, "004013999": 510, "004017999": 510},
        periods[3]: {"004005999": 1030, "004013999": 515, "004017999": 515},
    }
    return {"综合损益表": income, "资产负债表": balance, "现金流量表": cash}


@pytest.mark.parametrize("count", [1, 3])
def test_us_financials_keep_one_to_three_quarters(mocker, count):
    frames = {name: dict(list(rows.items())[-count:])
              for name, rows in _statement_frames().items()}
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=lambda _ticker, name: frames[name])
    rows = us_financials("TEST")
    assert len(rows) == count
    assert rows[-1].financial_selection_status == "partial"
    assert "暂不计算" in rows[-1].financial_selection_note
    assert rows[-1].roe is None
    assert us_ttm(rows)["revenue"] is None


@pytest.mark.parametrize(("metric_name", "key", "field"), [
    ("市盈率(TTM)", "pe", "pe_ttm"), ("市净率", "pb", "pb"),
])
def test_us_short_window_falls_back_to_same_five_year_curve(mocker, metric_name, key, field):
    def curve(_ticker, metric, chart_select="近一年"):
        if metric == metric_name and chart_select == "近一年":
            raise ValueError("短窗失败")
        return {date(2024, 1, 2): 30, date(2026, 11, 13): 41}

    mocker.patch("stock_robot.data.providers.us_stock._baidu_metric", side_effect=curve)
    mocker.patch("stock_robot.data.processing.dividend_yield.us_dividend_yield")
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={})
    item = us_valuation("TEST")[0]
    assert getattr(item, field) == 41
    assert getattr(item, f"{key}_as_of") == date(2026, 11, 13)
    assert getattr(item, f"{key}_source") == "百度美股估值"
    assert getattr(item, f"{key}_history") == {date(2026, 11, 13): 41}
    assert date(2024, 1, 2) in getattr(item, f"extended_{key}_history")
    assert f"{key}_history" not in item.failed_components
    assert not item.cache_degraded


def test_us_pe_remains_missing_when_long_window_has_no_recent_sample(mocker):
    def curve(_ticker, metric, chart_select="近一年"):
        if metric == "市盈率(TTM)":
            return {} if chart_select == "近一年" else {date(2024, 1, 2): 30}
        return {date(2026, 11, 13): 4}

    mocker.patch("stock_robot.data.providers.us_stock._baidu_metric", side_effect=curve)
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={})
    mocker.patch("stock_robot.data.processing.dividend_yield.us_dividend_yield")
    item = us_valuation("TEST")[0]
    assert item.pe_ttm is None and not item.pe_history
    assert item.extended_pe_history == {date(2024, 1, 2): 30}
    assert item.cache_degraded and "pe_history" in item.failed_components


@pytest.mark.parametrize("stamp, identity", [
    ("2026-11-13 16:00:00", "TEST"),
    ("20261113160000", "OTHER"),
])
def test_us_pb_second_snapshot_never_creates_history(mocker, identity, stamp):
    def curve(_ticker, metric, chart_select="近一年"):
        if metric == "市净率":
            raise ValueError("PB 曲线失败")
        return {date(2026, 11, 13): 20}

    fields = [""] * 52
    fields[30], fields[51] = stamp, "3.5"
    response = mocker.Mock()
    response.content = f'v_us{identity}="{"~".join(fields)}";'.encode("gbk")
    mocker.patch("stock_robot.data.providers.us_stock.requests.get", return_value=response)
    mocker.patch("stock_robot.data.providers.us_stock._baidu_metric", side_effect=curve)
    mocker.patch("stock_robot.data.processing.dividend_yield.us_dividend_yield")
    item = us_valuation("TEST")[0]
    assert item.pb_history == {}
    assert item.extended_pb_history == {}
    assert "pb_history" in item.failed_components
    if identity == "TEST":
        assert item.pb == 3.5
        assert item.pb_as_of == date(2026, 11, 13)
        assert item.pb_source == "腾讯美股快照PB"
    else:
        assert item.pb is None


def test_us_history_parses_and_calculates_change(mocker):
    start, end = date(2026, 1, 1), date(2026, 3, 1)
    mocker.patch("akshare.stock_us_daily", return_value=_price_frame(start))
    rows = us_history("TEST", start=start, end=end)
    assert len(rows) == 60
    assert rows[0].symbol == "TEST"
    assert rows[-1].change_pct == pytest.approx(
        round((rows[-1].close / rows[-2].close - 1) * 100, 2))


@pytest.mark.parametrize("missing_statements", [
    {"现金流量表"}, {"资产负债表"}, {"现金流量表", "资产负债表"},
])
def test_us_financials_keeps_profit_when_supplementary_sheets_fail(mocker, missing_statements):
    frames = _statement_frames()

    def fetch(_ticker, statement):
        if statement == "现金流量表" and statement in missing_statements:
            raise TimeoutError("模拟超时")
        return {} if statement in missing_statements else frames[statement]

    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=fetch)
    latest = us_financials("MSFT")[-1]
    assert latest.fiscal_quarter == date(2026, 9, 30)
    assert latest.revenue == 140 and latest.net_profit == 14
    assert latest.operating_cash_flow == (None if "现金流量表" in missing_statements else 24)
    assert latest.total_assets == (None if "资产负债表" in missing_statements else 1030)
    assert latest.financial_selection_status == "partial"
    assert all(name in latest.financial_selection_note for name in missing_statements)


def test_us_financials_normalizes_period_and_derives_ttm(mocker):
    frames = _statement_frames()
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=lambda _ticker, name: frames[name])
    mocker.patch("stock_robot.data.providers.us_stock._annual_roe", return_value=(1.5, date(2026, 9, 26)))
    rows = us_financials("MSFT")
    assert len(rows) == 5
    latest = rows[-1]
    assert latest.fiscal_quarter == date(2026, 9, 30)
    assert latest.period_start is None
    assert latest.period_basis == "single"
    assert latest.report_currency == ""
    assert latest.amount_currency_verified is False
    assert latest.gross_margin == pytest.approx(0.7)
    # 最新期资产负债表缺失，回退到最近可得日期并在字段来源标注。
    assert latest.total_assets == 1030
    assert "2026-06-26" in latest.field_sources["total_assets"]
    assert "资产负债表最近可得 2026-06-26" in latest.financial_selection_note
    # 有完整资产负债表的那一期按四季净利/权益派生 ROE（小数，不是百分数）。
    complete = rows[3]
    assert "分母日期 2026-06-26" in complete.field_sources["roe"]
    assert complete.roe == pytest.approx((10 + 11 + 12 + 13) / 515)
    # 最新期使用最近可得权益，不再回退年报 ROE。
    assert latest.roe == pytest.approx((11 + 12 + 13 + 14) / 515)
    assert "分母日期 2026-06-26" in latest.field_sources["roe"]
    assert "最近四个财季合计为 TTM" in latest.financial_selection_note


def test_us_ttm_sums_last_four_quarters_only():
    rows = [
        FinancialData(symbol="MSFT", fiscal_quarter=date(2026, month, 30),
                      revenue=10, net_profit=1, operating_cash_flow=2,
                      total_equity=50, common_equity=50,
                      field_precision={"revenue": "source_native", "net_profit": "source_native",
                                       "operating_cash_flow": "source_native"})
        for month in (3, 6, 9, 12)
    ]
    result = us_ttm(rows)
    assert result["revenue"] == 40
    assert result["net_profit"] == 4
    assert result["operating_cash_flow"] == 8
    assert result["equity"] == 50


class _BaiduResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _baidu_payload(ticker: str, metric: str, value: float) -> dict:
    return {"Result": [{"DisplayData": {"resultData": {"tplData": {"result": {
        "code": ticker,
        "chartInfo": [{"header": [metric], "body": [
            ["2026-11-12", str(value - 0.1)],
            ["2026-11-13", str(value)],
        ]}],
    }}}}}]}


def test_us_valuation_parses_snapshot_and_history(mocker):
    def fake_get(_url, params, timeout):
        metric = params["query"]
        value = 27.28 if metric == "市盈率(TTM)" else 8.27
        return _BaiduResponse(_baidu_payload("MSFT", metric, value))

    mocker.patch("stock_robot.data.providers.us_stock.requests.get", side_effect=fake_get)
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={
        "market_cap": 3890434802425, "quoted_at": "2026-11-14 09:16:08",
    })
    item = us_valuation("MSFT")[0]
    assert item.pe_ttm == pytest.approx(27.28)
    assert item.pb == pytest.approx(8.27)
    assert item.pe_as_of == date(2026, 11, 13)
    assert item.pb_as_of == date(2026, 11, 13)
    assert item.market_cap == pytest.approx(3890434802425)
    assert item.market_cap_as_of == date(2026, 11, 14)
    assert len(item.pe_history) == 2
    assert item.history_source == "百度美股估值（近一年）"
    assert any("PS(TTM)" in note for note in item.valuation_notes)
    assert item.cache_degraded is False


def test_us_valuation_marks_single_metric_failure(mocker):
    def fake_get(_url, params, timeout):
        if params["query"] == "市盈率(TTM)":
            raise ValueError("pe unavailable")
        return _BaiduResponse(_baidu_payload("MSFT", "市净率", 8.27))

    mocker.patch("stock_robot.data.providers.us_stock.requests.get", side_effect=fake_get)
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={"market_cap": None})
    item = us_valuation("MSFT")[0]
    assert item.pe_ttm is None
    assert item.pb == pytest.approx(8.27)
    assert item.cache_degraded is True
    assert "pe_history" in item.failed_components


@pytest.fixture
def news_observation_day(mocker):
    """让固定样本始终位于检索窗口内。"""
    clock = mocker.patch("stock_robot.data.providers.us_stock.datetime", wraps=datetime)
    clock.now.side_effect = lambda tz: datetime(2026, 11, 14, tzinfo=tz)


def test_us_news_filters_relevance_and_deduplicates(mocker, news_observation_day):
    rows = [
        {"date": "2026-11-13 10:00:00", "title": "微软发布新服务", "content": "微软表示服务恢复",
         "mediaName": "财联社", "url": "https://example.com/1"},
        {"date": "2026-11-13 11:00:00", "title": "市场综述", "content": "正文提到微软但标题无关",
         "mediaName": "示例", "url": "https://example.com/2"},
        {"date": "2026-11-13 10:00:00", "title": "微软发布新服务", "content": "重复链接",
         "mediaName": "财联社", "url": "https://example.com/1"},
    ]
    mocker.patch("stock_robot.data.providers.us_stock.search_news", return_value=rows)
    result = us_news("MSFT", "微软")[0]
    assert result.headlines == ["微软发布新服务"]
    assert result._raw_sentiment is not None
    assert len(result._raw_sentiment.items) == 1
    assert result._raw_sentiment.items[0].media == "财联社"


def test_us_news_drops_ambiguous_agriculture_and_futures_titles(mocker, news_observation_day):
    rows = [
        {"date": "2026-11-13 10:00:00", "title": "苹果股价升至360美元/股", "content": "续刷纪录新高",
         "mediaName": "第一财经", "url": "https://example.com/1"},
        {"date": "2026-11-13 10:00:00", "title": "延庆苹果红薯“进城”记", "content": "商超尝鲜",
         "mediaName": "华夏时报", "url": "https://example.com/2"},
        {"date": "2026-11-13 10:00:00", "title": "苹果主力合约收涨2.18%", "content": "期货",
         "mediaName": "南方财经", "url": "https://example.com/3"},
        {"date": "2026-11-13 10:00:00", "title": "苹果调整以旧换新价格", "content": "产品",
         "mediaName": "界面新闻", "url": "https://example.com/4"},
        {"date": "2026-11-13 10:00:00", "title": "苹果熟了", "content": "果园采摘",
         "mediaName": "示例", "url": "https://example.com/5"},
    ]
    mocker.patch("stock_robot.data.providers.us_stock.search_news", return_value=rows)
    result = us_news("AAPL", "苹果")[0]
    assert result.headlines == ["苹果股价升至360美元/股", "苹果调整以旧换新价格"]


@pytest.mark.parametrize("code,secucode", [("OTHER", "BRK_B.N"), ("BRK_B", "OTHER.N")])
def test_class_share_rejects_conflicting_identity(mocker, code, secucode):
    from stock_robot.data.providers.us_stock import _statement

    frame = pd.DataFrame([{"SECURITY_CODE": code, "SECUCODE": secucode,
                               "REPORT_DATE": "2026-09-30", "STD_ITEM_CODE": "004001999", "AMOUNT": 100}])
    mocker.patch("akshare.stock_financial_us_report_em", return_value=frame)
    with pytest.raises(ValueError, match="代码不匹配"):
        _statement("BRK.B", "综合损益表")


def test_class_share_uses_verified_f10_variant(mocker):
    mocker.patch("stock_robot.data.providers.us_stock._statement_metadata", return_value={})
    from stock_robot.data.providers.us_stock import _statement

    # 2026-11-15 实测身份为 BRK_B / BRK_B.N，原始响应保留在 tmp。
    frame = pd.DataFrame([{"SECURITY_CODE": "BRK_B", "SECUCODE": "BRK_B.N",
                               "REPORT_DATE": "2026-09-30", "STD_ITEM_CODE": "004001999", "AMOUNT": 100}])
    fetch = mocker.patch("akshare.stock_financial_us_report_em", return_value=frame)
    assert _statement("BRK.B", "综合损益表") == {"2026-09-30": {"004001999": 100}}
    fetch.assert_called_once_with(stock="BRK_B", symbol="综合损益表", indicator="单季报")


@pytest.mark.parametrize("ticker,prefix,revenue_code,profit_code", [
    ("JPM", "001", "001008999", "001015999"),
    ("BRK.B", "002", "002001999", "002011999"),
])
def test_financial_company_statement_mapping(mocker, ticker, prefix, revenue_code, profit_code):
    frames = _statement_frames()
    frames["综合损益表"] = {key: {revenue_code: 100, profit_code: 10} for key in frames["综合损益表"]}
    frames["资产负债表"] = {key: {prefix + "001999": 1000, prefix + "005999": 500,
                                     prefix + "009999": 550} for key in frames["资产负债表"]}
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=lambda _ticker, name: frames[name])
    mocker.patch("stock_robot.data.providers.us_stock._annual_roe", return_value=(None, None))
    latest = us_financials(ticker)[-1]
    assert latest.revenue == (None if ticker == "BRK.B" else 100)
    assert latest.net_profit == 10
    assert latest.total_assets == 1000
    assert latest.common_equity == 500
    assert latest.gross_margin is None
    assert latest.gross_margin_basis == "银行/保险不适用"


@pytest.mark.parametrize("ticker,report_type", [("AAPL", "年报"), ("MSFT", "一季报")])
def test_us_balance_uses_raw_f10(mocker, ticker, report_type):
    from stock_robot.data.providers.us_stock import _statement

    row = {"SECURITY_CODE": ticker, "SECUCODE": f"{ticker}.O", "REPORT_DATE": "2026-09-26",
           "CURRENCY_ABBR": "美元", "REPORT_TYPE": report_type, "STD_ITEM_CODE": "004005999", "AMOUNT": 100}
    request = mocker.patch("stock_robot.data.providers.us_stock.requests.get")
    request.return_value.json.return_value = {"success": True, "result": {"data": [
        row, {**row, "REPORT_TYPE": "其他"},
        {**row, "REPORT_DATE": "2026-06-27", "AMOUNT": 1},
        {**row, "REPORT_DATE": "2026-06-27", "AMOUNT": 2},
        {**row, "REPORT_DATE": "2026-03-28", "CURRENCY_ABBR": None},
        {**row, "REPORT_DATE": None},
    ]}}
    periods = _statement(ticker, "资产负债表")
    assert set(periods) == {"2026-09-26"}
    assert periods["2026-09-26"]["004005999"] == 100
    assert request.call_args.kwargs["params"]["filter"] == f'(SECURITY_CODE="{ticker}")'


@pytest.mark.parametrize("rows", [[], [{"SECURITY_CODE": "AAPL", "SECUCODE": "OTHER.O"}]])
def test_us_balance_rejects_empty_or_wrong_identity(mocker, rows):
    from stock_robot.data.providers.us_stock import _statement

    request = mocker.patch("stock_robot.data.providers.us_stock.requests.get")
    request.return_value.json.return_value = {"success": True, "result": {"data": rows}}
    with pytest.raises(ValueError):
        _statement("AAPL", "资产负债表")


def test_aapl_five_year_window_is_separate_from_legacy_scoring_input(mocker):
    from datetime import timedelta

    def curve(_ticker, _metric, chart_select="近一年"):
        if chart_select == "近一年":
            return {date(2026, 11, 13): 30}
        return {date(2026, 11, 13) - timedelta(days=offset): 30 for offset in range(1000)}

    mocker.patch("stock_robot.data.providers.us_stock._baidu_metric", side_effect=curve)
    mocker.patch("stock_robot.data.providers.us_stock.us_quote", return_value={})
    item = us_valuation("AAPL")[0]
    assert item.history_window_label == "近五年"
    assert len(item.extended_pe_history) > 252
    assert len(item.pe_history) == 1


def test_us_financial_positions_match_shared_contract(mocker):
    frames = _statement_frames()
    for rows in frames.values():
        for values in rows.values():
            values["_meta"] = {"currency": "USD", "start": "2026-07-01", "accounting": "US GAAP"}
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=lambda _ticker, name: frames[name])
    row = us_financials("MSFT")[-1]
    for field, definition in (("revenue", "revenue"), ("net_profit", "parent_net_profit"),
                              ("operating_cash_flow", "operating_cash_flow"),
                              ("total_assets", "total_assets"), ("common_equity", "common_equity")):
        position = row.field_positions[field]
        assert position["definition"] == definition
        assert position["unit"] == "currency"
        assert position["scope"] == "consolidated"
        assert position["calculation"] == "reported"
    assert row.field_positions["revenue"]["basis"] == "single"
    assert row.field_positions["total_assets"]["basis"] == "instant"
    assert row.field_positions["total_assets"]["start"] == ""
    assert row.field_positions["total_assets"]["end"] == "2026-06-26"


def test_us_source_positions_restore_yoy(mocker):
    from stock_robot.analysis.financial_trends import build_financial_trends

    frames = _statement_frames()
    for rows in frames.values():
        for period, values in rows.items():
            end = date.fromisoformat(period)
            values["_meta"] = {"currency": "USD", "start": date(end.year, 7 if end.month == 9 else max(1, end.month - 2), 1).isoformat(), "accounting": "US GAAP"}
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=lambda _ticker, name: frames[name])
    trends = build_financial_trends(us_financials("MSFT"), "MSFT")
    assert trends["latest_yoy"]["revenue_growth_yoy"] == pytest.approx(0.4)


def test_us_reported_revenue_yoy_is_percentage(mocker):
    frames = _statement_frames()
    frames["综合损益表"]["2026-09-25"]["YOY_RATIO"] = 15
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=lambda _ticker, name: frames[name])
    frames["综合损益表"]["2026-09-25"]["_meta"] = {
        "start": "2026-06-28", "currency": "USD", "accounting": "US GAAP",
    }
    from stock_robot.analysis.financial_trends import build_financial_trends

    rows = us_financials("MSFT")
    assert rows[-1].reported_metrics["revenue_growth_yoy"] == pytest.approx(0.15)
    assert build_financial_trends(rows, "MSFT")["latest_yoy"]["revenue_growth_yoy"] == pytest.approx(0.15)
