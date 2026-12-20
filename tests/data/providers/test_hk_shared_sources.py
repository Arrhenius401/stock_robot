"""共同来源选择与港股备用来源回归。"""
from datetime import date, timedelta
from typing import Any

import pytest

from stock_robot.data.processing.dividend_yield import DividendYield
from stock_robot.data.providers.akshare import AkShareAdapter


@pytest.fixture(autouse=True)
def isolate_ps_snapshot(mocker):
    """本文件只验证原行情/百度来源，新 PS 与股息率独立测试且禁止意外联网。"""
    mocker.patch("stock_robot.data.providers.akshare.valuation_comparison_snapshot", side_effect=TimeoutError())
    mocker.patch("stock_robot.data.processing.dividend_yield.hk_dividend_yield",
                 return_value=DividendYield(None, None, "", "", "test"))


def history(count, close=505):
    return [[(date(2026, 7, 1) + timedelta(days=i)).isoformat(), "500", str(close), "510", "495", "100"]
            for i in range(count)]


def chart(metric, points, code="00700"):
    return {"Result": [{"DisplayData": {"resultData": {"tplData": {"result": {
        "code": code, "releaseDate": "2004-06-16", "chartInfo": [{"header": [metric], "body": points}],
    }}}}}]}


@pytest.mark.parametrize(("primary_count", "backup_count", "expected_close"),
                         [(60, 90, 505), (59, 60, 506), (9, 10, 506), (9, 9, 506)])
def test_hk_shared_short_history_selection(mocker, primary_count, backup_count, expected_close):
    primary = mocker.patch("stock_robot.data.providers.akshare.tencent_history", return_value=history(primary_count))
    backup = mocker.patch("stock_robot.data.providers.akshare.daily_history", return_value=[
        ",".join(row) for row in history(backup_count, 506)])
    rows = AkShareAdapter().fetch("00700.HK", market="hk", data_type="price",
                                 start_date="20260701", end_date="20261019")
    assert rows[0].close == expected_close
    assert len(rows) == (primary_count if primary_count >= 60 else max(primary_count, backup_count))
    assert "腾讯" in rows[0]._data_source if expected_close == 505 else "东方财富" in rows[0]._data_source
    primary.assert_called_once()
    assert backup.call_count == (0 if primary_count >= 60 else 1)


@pytest.mark.parametrize("payload", [{"code": 1}, {"code": 0, "data": {"hk00005": {"day": history(2)}}},
    {"code": 0, "data": {"hk00700": {"qfqday": history(2)}}}])
def test_tencent_rejects_wrong_code_or_adjusted_response(mocker, payload):
    from stock_robot.data.providers.hk_alternatives import tencent_history
    mocker.patch("requests.get").return_value.json.return_value = payload
    with pytest.raises((ValueError, TypeError)):
        tencent_history("00700", "20260701", "20261019", 111)


def test_hk_history_rejects_bad_ohlc_and_date(mocker):
    mocker.patch("stock_robot.data.providers.akshare.tencent_history", return_value=history(2) + [
        ["2026-07-03", "500", "520", "510", "495", "100"],
        ["2026-07-04", "500", "505", "510", "495", "-1"],
        ["bad", "500", "505", "510", "495", "100"]])
    mocker.patch("stock_robot.data.providers.akshare.daily_history", return_value=[])
    rows = AkShareAdapter().fetch("00700.HK", market="hk", data_type="price",
                                 start_date="20260701", end_date="20261019")
    assert len(rows) == 2


@pytest.mark.parametrize(("pe_points", "pb_points", "expected_pe", "expected_pb"), [
    ([["2026-10-18", "14"], ["2026-10-19", "15"]], [["2026-10-18", "3"]],
     (date(2026, 10, 19), 15), (date(2026, 10, 18), 3)),
    ([["2026-10-18", "14"]], [["2026-10-19", "3"]],
     (date(2026, 10, 18), 14), (date(2026, 10, 19), 3)),
    ([["2026-10-19", "14"]], [], (date(2026, 10, 19), 14), (None, None)),
])
def test_baidu_valuation_keeps_each_observation_date_and_partial_diagnostic(
    mocker, pe_points, pb_points, expected_pe, expected_pb,
):
    mocker.patch("stock_robot.data.providers.akshare.stock_snapshot", side_effect=TimeoutError())
    def response(_url, *, params, timeout):
        assert timeout == 10
        metric = params["query"]
        result = mocker.Mock()
        result.json.return_value = chart(metric, pe_points if metric == "市盈率(TTM)" else pb_points)
        return result
    request = mocker.patch("requests.get", side_effect=response)
    adapter = AkShareAdapter()
    rows = adapter.fetch("00700.HK", market="hk", data_type="valuation")
    assert len(rows) == 1
    assert (rows[0].pe_as_of, rows[0].pe_ttm) == expected_pe
    assert (rows[0].pb_as_of, rows[0].pb) == expected_pb
    assert rows[0].date == date(2026, 10, 19)
    assert rows[0].cache_degraded
    assert "百度" in rows[0]._data_source
    assert request.call_count == 2
    diagnostic = adapter.get_collection_error()
    assert diagnostic is not None
    assert "东方财富" in diagnostic.error_message
    assert "东方财富港股估值对比" in diagnostic.error_message


def test_hk_backup_success_preserves_primary_failure(mocker):
    primary = mocker.patch("stock_robot.data.providers.akshare.tencent_history", side_effect=TimeoutError())
    backup = mocker.patch("stock_robot.data.providers.akshare.daily_history", return_value=[",".join(row) for row in history(60)])
    adapter = AkShareAdapter()
    rows = adapter.fetch("00700.HK", market="hk", data_type="price",
                         start_date="20260701", end_date="20261019")
    assert len(rows) == 60
    assert rows[0]._data_source == "东方财富港股行情（不复权）"
    diagnostic = adapter.get_collection_error()
    assert diagnostic is not None
    assert "腾讯港股行情" in diagnostic.error_message
    assert diagnostic.error_kind == "timeout"
    primary.assert_called_once()
    backup.assert_called_once()


def _hk_increment_fixture(mocker, *, eastmoney=False):
    from stock_robot.data.schemas import PriceData

    days = [date(2026, 7, 1) + timedelta(days=i) for i in range(111)]
    days = [d for d in days if d.weekday() < 5]
    base = [PriceData(symbol="00700.HK", trade_date=d, open=500, close=505,
                      high=510, low=495, volume=100) for d in days[:-1]]
    lines = [[d.isoformat(), "500", "505", "510", "495", "100"] for d in days]
    lines[-1][2] = "506"
    source = "东方财富港股行情（不复权）" if eastmoney else "腾讯港股行情（不复权）"
    args: dict[str, Any] = {
        "market": "hk", "data_type": "price", "start_date": "20260701", "end_date": "20261019",
        "history_base": (source, base), "minimum_end_date": base[-1].trade_date, "minimum_points": len(base),
    }
    tx = mocker.patch("stock_robot.data.providers.akshare.tencent_history", return_value=[])
    em = mocker.patch("stock_robot.data.providers.akshare.daily_history", return_value=[])
    return args, lines, tx, em


@pytest.mark.parametrize("eastmoney", [False, True])
def test_hk_same_source_increment_checks_overlap_without_mutating_cache(mocker, eastmoney):
    args, lines, tx, em = _hk_increment_fixture(mocker, eastmoney=eastmoney)
    source, base = args["history_base"]
    primary, backup = (em, tx) if eastmoney else (tx, em)
    primary.return_value = [",".join(line) for line in lines[-11:]] if eastmoney else lines[-11:]
    result = AkShareAdapter().fetch_result("00700.HK", **args)
    overlap_start = base[-10].trade_date
    primary.assert_called_once_with("00700", overlap_start.strftime("%Y%m%d"), "20261019",
                                    (date(2026, 10, 19) - overlap_start).days + 1)
    backup.assert_not_called()
    assert [row.trade_date.isoformat() for row in result.rows] == [line[0] for line in lines]
    assert result.rows[-1].close == 506 and all(row._data_source == source for row in result.rows)
    if not eastmoney:
        assert result.rows[-1].change_pct == 0.2
    assert all(row._data_source == "" for row in base) and result.rows[0] is not base[0]


@pytest.mark.parametrize("fault", ["missing", "volume", "revised", "no_tail", "conflict"])
def test_hk_incomplete_increment_reloads_full_window(mocker, fault):
    args, lines, tx, em = _hk_increment_fixture(mocker)
    recent = [line.copy() for line in lines[-11:]]
    if fault == "missing":
        del recent[3]
    elif fault == "volume":
        recent[2][-1] = "200"
    elif fault == "revised":
        recent[4][1] = "501"
    elif fault == "no_tail":
        recent.pop()
    else:
        recent.append([*recent[-1][:-1], "200"])
    lines[0][2] = "503"
    tx.side_effect = [recent, lines]
    rows = AkShareAdapter().fetch_result("00700.HK", **args).rows
    assert tx.call_count == 2 and tx.call_args.args[1] == "20260701"
    assert rows[0].close == 503 and len(rows) == len(lines)
    em.assert_not_called()


def test_hk_increment_network_failure_uses_whole_backup_or_no_data(mocker):
    args, lines, tx, em = _hk_increment_fixture(mocker)
    tx.side_effect = TimeoutError()
    lines[0][2] = "502"
    em.side_effect = [[",".join(line) for line in lines], TimeoutError()]
    adapter = AkShareAdapter()
    rows = adapter.fetch_result("00700.HK", **args).rows
    assert em.call_args.args[1] == "20260701" and rows[0].close == 502
    assert all(row._data_source == "东方财富港股行情（不复权）" for row in rows)
    assert not adapter.fetch_result("00700.HK", **args).rows
    assert args["history_base"][1][-1].trade_date == date(2026, 10, 16)


@pytest.mark.parametrize("fault", ["other_symbol", "other_source", "gap"])
def test_hk_incompatible_history_never_uses_increment(mocker, fault):
    args, lines, tx, em = _hk_increment_fixture(mocker)
    _, base = args["history_base"]
    if fault == "other_symbol":
        base[0].symbol = "01448.HK"
    elif fault == "other_source":
        base[0]._data_source = "东方财富港股行情（不复权）"
    else:
        del base[15:23]
    tx.return_value = lines
    rows = AkShareAdapter().fetch_result("00700.HK", **args).rows
    tx.assert_called_once_with("00700", "20260701", "20261019", 111)
    em.assert_not_called()
    assert len(rows) == len(lines) and all(row.symbol == "00700.HK" for row in rows)


def test_baidu_single_metric_timeout_keeps_other_metric(mocker):
    mocker.patch("stock_robot.data.providers.akshare.stock_snapshot", side_effect=TimeoutError())
    def fetch(_code, metric):
        if metric == "市盈率(TTM)":
            raise TimeoutError()
        return {date(2026, 10, 19): 3.0}
    backup = mocker.patch("stock_robot.data.providers.akshare.baidu_metric", side_effect=fetch)
    adapter = AkShareAdapter()
    rows = adapter.fetch("00700.HK", market="hk", data_type="valuation")
    assert len(rows) == 1
    assert rows[0].pe_ttm is None
    assert rows[0].pb == 3
    assert backup.call_count == 2
    diagnostic = adapter.get_collection_error()
    assert diagnostic is not None
    assert "东方财富" in diagnostic.error_message
    assert "百度港股市盈率(TTM)" in diagnostic.error_message


@pytest.fixture(autouse=True)
def isolate_capital_network(mocker, request):
    """旧估值回归不意外访问新增股本接口；专用回退用例自行注入来源。"""
    if not request.node.name.startswith("test_capital_fallback"):
        mocker.patch("stock_robot.data.providers.hk_eastmoney.capital_fallback", return_value={})
