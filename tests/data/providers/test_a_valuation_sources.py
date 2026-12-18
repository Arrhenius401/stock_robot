from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from stock_robot.data.providers.akshare import AkShareAdapter


def tencent_text(pe="22.21", pb="6.73"):
    fields = ["0"] * 48
    fields[1], fields[2], fields[3] = "贵州茅台", "600519", "1460.00"
    fields[30], fields[39], fields[46] = "20261124150522", pe, pb
    return 'v_sh600519="' + "~".join(fields) + '";'


def history_frame():
    today = datetime.now().astimezone().date()
    records = []
    for offset in (10, 9, 8, 7, 6, 5):
        day = today - timedelta(days=offset)
        records.append({"数据日期": day.isoformat(), "当日收盘价": 1400,
                        "PE(TTM)": 21.0 + offset / 100, "市净率": 6.5,
                        "市销率": 10.3, "总市值": 1.8e12,
                        "总股本": 1250081601})
    return pd.DataFrame(records)


class FakeResponse:
    def __init__(self, text):
        self.text = text


def test_tencent_snapshot_keeps_ps_and_long_history(mocker):
    mocker.patch("requests.get", return_value=FakeResponse(tencent_text()))
    mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", return_value=history_frame())
    row = AkShareAdapter().fetch("600519", market="a-shares", data_type="valuation")[0]
    assert row.pe_ttm == pytest.approx(22.21)
    assert row.pb == pytest.approx(6.73)
    assert row.ps_ttm == pytest.approx(10.3)
    assert row.ps_as_of is not None
    assert row.history_source == "东财日频估值历史"
    assert row.history_window_days == 1827
    assert row.history_window_label == "近五年"
    assert row.extended_pe_history


def test_tencent_failure_uses_eastmoney_latest_snapshot(mocker):
    mocker.patch("requests.get", side_effect=TimeoutError("tencent down"))
    mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", return_value=history_frame())
    row = AkShareAdapter().fetch("600519", market="a-shares", data_type="valuation")[0]
    assert row.pe_ttm is not None and row.pb is not None
    assert row.pe_as_of == row.ps_as_of
    assert "东财" in (row._data_source or "")


def test_both_snapshot_sources_fail_uses_baidu_latest(mocker):
    mocker.patch("requests.get", side_effect=TimeoutError("tencent down"))
    mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", side_effect=ValueError("eastmoney down"))
    mocker.patch("stock_robot.data.providers.akshare.baidu_metric", side_effect=lambda _s, metric, **_k: {
        date(2026, 11, 21): 20.0 if metric == "市盈率(TTM)" else 6.0})
    row = AkShareAdapter().fetch("600519", market="a-shares", data_type="valuation")[0]
    assert row.pe_ttm == pytest.approx(20.0)
    assert row.pb == pytest.approx(6.0)
    assert "百度" in (row._data_source or "")


def test_eastmoney_failure_uses_baostock_with_unadjusted_trading_dates(mocker):
    mocker.patch("requests.get", side_effect=TimeoutError("腾讯失败"))
    mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", side_effect=TimeoutError("东财失败"))

    def bao(code, start, end):
        closed = end - timedelta(days=1)
        while closed.weekday() >= 5:
            closed -= timedelta(days=1)
        prior = closed - timedelta(days=7)
        return [[str(prior), code, "1450", "0", "22", "6", "10"],
                [str(closed), code, "1525.52", "1", "23.210895", "7.031678", "10.932646"]]

    mocker.patch("stock_robot.data.providers.a_valuation_history._query_baostock", side_effect=bao)
    row, = AkShareAdapter().fetch("600519", market="a-shares", data_type="valuation")
    assert row.pe_ttm == 23.210895 and row.ps_ttm == 10.932646
    assert row.pe_as_of == row.ps_as_of and row.pe_as_of is not None
    assert row.extended_pe_history == {row.pe_as_of: 23.210895}
    assert row.history_metric_sources["pe"].startswith("BaoStock")
    assert row.total_shares is None and row.market_cap is None


def test_pipeline_refresh_bypasses_both_valuation_source_caches(mocker, tmp_path):
    from stock_robot.core.config import Config
    from stock_robot.core.pipeline import Pipeline
    from stock_robot.core.registry import Registry

    mocker.patch("requests.get", side_effect=TimeoutError)
    eastmoney = mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", return_value=history_frame())
    registry = Registry()
    registry.register_data_source(AkShareAdapter())
    pipeline = Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)

    def collect(refresh=False):
        return pipeline.collect("600519", "贵州茅台", data_types=["valuation"], refresh_cache=refresh)

    initial = collect()
    assert initial.valuation_data and initial.valuation_data.ps_ttm == 10.3
    eastmoney.side_effect = TimeoutError

    def bao(code, start, end):
        closed = end - timedelta(days=1)
        while closed.weekday() >= 5:
            closed -= timedelta(days=1)
        return [[str(closed), code, "1500", "1", "23", "7", ps]]

    ps = "10.4"
    backup = mocker.patch("stock_robot.data.providers.a_valuation_history._query_baostock", side_effect=bao)
    second = collect(refresh=True)
    assert second.valuation_data and second.valuation_data.ps_ttm == 10.4
    ps = "10.5"
    refreshed = collect(refresh=True)
    assert refreshed.valuation_data and refreshed.valuation_data.ps_ttm == 10.5
    assert eastmoney.call_count == 3 and backup.call_count == 2

    backup.side_effect = TimeoutError
    failed = collect(refresh=True)
    assert failed.collection_records["valuation"].cache_status == "stale"
    assert failed.collection_records["valuation"].result_state == "partial"
    assert failed.valuation_data and failed.valuation_data.ps_ttm == 10.5
    cached = collect()
    assert cached.valuation_data and cached.valuation_data.ps_ttm == 10.5
    assert cached.valuation_data.ps_as_of == refreshed.valuation_data.ps_as_of
    assert cached.collection_records["valuation"].collected_at == refreshed.collection_records["valuation"].collected_at


def test_default_price_window_is_365_calendar_days(mocker):
    today = datetime.now().astimezone().date()
    captured = {}

    def fake_daily(**kwargs):
        captured["start"] = kwargs["start_date"]
        rows = []
        for index in range(60):
            day = today - timedelta(days=index)
            rows.append({"date": day.isoformat(), "open": 10, "high": 11,
                         "low": 9, "close": 10, "volume": 100})
        return pd.DataFrame(rows)

    mocker.patch("stock_robot.data.providers.akshare._ak_daily", side_effect=fake_daily)
    mocker.patch("stock_robot.data.providers.akshare._ak_hist", return_value=pd.DataFrame())
    AkShareAdapter()._fetch_price("600519")
    assert captured["start"] == (today - timedelta(days=365)).strftime("%Y%m%d")


@pytest.mark.parametrize("missing", [("pe",), ("pb",), ("pe", "pb")])
def test_missing_eastmoney_metrics_fall_back_independently(mocker, missing):
    frame = history_frame()
    for key in missing:
        frame["PE(TTM)" if key == "pe" else "市净率"] = None
    mocker.patch("requests.get", side_effect=TimeoutError("腾讯失败"))
    mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", return_value=frame)
    today = datetime.now().astimezone().date()
    mocker.patch("stock_robot.data.providers.akshare.baidu_metric", side_effect=lambda _symbol, metric, **kwargs: {
        today: 20.0 if metric == "市盈率(TTM)" else 6.0})
    row = AkShareAdapter().fetch("600519", market="a-shares", data_type="valuation")[0]
    for key in missing:
        assert getattr(row, f"{key}_source").startswith("百度")
        assert getattr(row, f"{key}_history")
        assert row.history_metric_sources[key].startswith("百度")
    assert row.ps_ttm == pytest.approx(10.3)


def test_latest_missing_with_older_values_still_uses_baidu_snapshot(mocker):
    frame = history_frame()
    frame.loc[frame.index[-1], ["PE(TTM)", "市净率"]] = None
    mocker.patch("requests.get", side_effect=TimeoutError("腾讯失败"))
    mocker.patch("stock_robot.data.providers.a_valuation_history.ak.stock_value_em", return_value=frame)
    today = datetime.now().astimezone().date()
    mocker.patch("stock_robot.data.providers.akshare.baidu_metric", return_value={today: 20.0})
    row = AkShareAdapter().fetch("600519", market="a-shares", data_type="valuation")[0]
    assert row.pe_source.startswith("百度") and row.pb_source.startswith("百度")
    assert row.history_metric_sources["pe"].startswith("东财")
