"""美股行业身份与未核实行情的关闭边界。"""
import pytest

from stock_robot.data.providers.us_industry import filter_members, us_industry_result


@pytest.fixture(autouse=True)
def no_live_operating(mocker):
    mocker.patch("stock_robot.data.providers.us_operating.load_operating", return_value={})


def row(code="MSFT", suffix="O", industry="系统软件", name="微软"):
    return {"SECURITY_CODE": code, "SECUCODE": f"{code}.{suffix}",
            "BELONG_INDUSTRY": industry, "ORG_NAME": name}


def test_members_exclude_self_foreign_invalid_and_other_industry():
    rows = [row(), row("AAPL"), row("FOREIGN", "F"), row("EMPTY", name=" "),
            row("OTHER", industry="其他"), row("BRK_B"), row("MSFT", "N")]
    assert filter_members(rows, "系统软件", "AAPL") == {"MSFT": "微软", "BRK.B": "微软"}


def test_unverified_quotes_never_become_comparison(mocker):
    mocker.patch("stock_robot.data.providers.us_industry._profiles", side_effect=[[row("AAPL")], [row()]])
    mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=({}, []))
    result = us_industry_result("AAPL")
    assert result.value is not None
    assert result.record.result_state == "partial"
    assert not result.value.comparison_ready
    assert result.value.comparison_snapshot["revenue"] is None
    assert result.value.comparison_snapshot["attempts"][-1]["status"] == "unverified"
    assert result.value._target_pe is None


@pytest.mark.parametrize("profile", [row("OTHER"), row("AAPL", "F"), row("AAPL", name="")])
def test_wrong_profile_fails_closed(mocker, profile):
    mocker.patch("stock_robot.data.providers.us_industry._profiles", return_value=[profile])
    mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=({}, []))
    result = us_industry_result("AAPL")
    assert result.value is None
    assert result.record.result_state == "failed"


def test_berkshire_identity_alias(mocker):
    fetch = mocker.patch("stock_robot.data.providers.us_industry._profiles", side_effect=[[row("BRK_B", "N")], []])
    mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=({}, []))
    result = us_industry_result("BRK.B")
    assert result.value is not None
    assert result.value.symbol == "BRK.B"
    assert fetch.call_args_list[0].args == ('(SECURITY_CODE="BRK_B")',)


def test_profiles_pages_and_timeout(mocker):
    from stock_robot.data.providers.us_industry import _profiles
    responses = [mocker.Mock(), mocker.Mock()]
    for response in responses:
        response.json.return_value = {"success": True, "result": {"pages": 2, "data": [row()]}}
    get = mocker.patch("stock_robot.data.providers.us_industry.requests.get", side_effect=responses)
    assert len(_profiles("x")) == 2
    assert [call.kwargs["params"]["pageNumber"] for call in get.call_args_list] == [1, 2]
    assert all(call.kwargs["timeout"] == 10 for call in get.call_args_list)


@pytest.mark.parametrize("data", [{"diff": []}, {"diff": [{"f12": "WRONG"}]}, None])
def test_batch_missing_or_wrong_identity_falls_back(mocker, data):
    from stock_robot.data.providers.us_industry import _quotes
    response = mocker.Mock()
    response.json.return_value = {"data": data}
    mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    single = mocker.patch("stock_robot.data.providers.us_industry._single_quote", return_value={"symbol": "AAPL", "basis_verified": False})
    quotes, attempts = _quotes(["105.AAPL"])
    single.assert_called_once_with("105.AAPL")
    assert quotes["AAPL"]["basis_verified"] is False
    assert attempts


def test_cache_refresh_and_symbol_isolation(mocker, tmp_path):
    from stock_robot.data.cache.manager import CacheManager
    cache = CacheManager(tmp_path / "cache.db")
    profiles = mocker.patch("stock_robot.data.providers.us_industry._profiles", side_effect=lambda expression: [row("AAPL")] if "SECURITY_CODE" in expression else [row()])
    quotes = mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=({"AAPL": {"basis_verified": False}}, []))
    us_industry_result("AAPL", cache=cache)
    us_industry_result("AAPL", cache=cache)
    assert profiles.call_count == 2
    assert quotes.call_count == 1
    us_industry_result("AAPL", cache=cache, refresh=True)
    assert profiles.call_count == 4
    assert quotes.call_count == 2
    assert us_industry_result("MSFT", cache=cache).value is None


def test_non_object_quote_responses_are_closed(mocker):
    payload = []
    from stock_robot.data.providers.us_industry import _quotes, _single_quote
    response = mocker.Mock()
    response.json.return_value = payload
    mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    with pytest.raises(TypeError):
        _single_quote("105.AAPL")
    quotes, attempts = _quotes(["105.AAPL"])
    assert quotes == {}
    assert all(item["status"] == "failed" for item in attempts)


def test_cache_keeps_original_quote_time(mocker, tmp_path):
    from stock_robot.data.cache.manager import CacheManager
    cache = CacheManager(tmp_path / "cache.db")
    mocker.patch("stock_robot.data.providers.us_industry._profiles", side_effect=lambda expression: [row("AAPL")] if "SECURITY_CODE" in expression else [row()])
    mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=({"AAPL": {"basis_verified": False}}, []))
    live = us_industry_result("AAPL", cache=cache)
    cached = us_industry_result("AAPL", cache=cache)
    assert live.value is not None and cached.value is not None
    assert live.record.collected_at == cached.record.collected_at
    assert live.value.comparison_snapshot["as_of"] == cached.value.comparison_snapshot["as_of"]
    assert cached.record.cache_status == "cache"


def test_corrupt_valid_json_cache_fails_closed(mocker, tmp_path):
    from datetime import datetime

    from stock_robot.data.cache.manager import CacheManager
    cache = CacheManager(tmp_path / "cache.db")
    expression = '(SECURITY_CODE="AAPL")'
    cache.put("us_industry_profile", f"us_industry::v1::AAPL::{expression}", datetime.now().astimezone().date().isoformat(), "null")
    assert us_industry_result("AAPL", cache=cache).value is None


def test_single_uses_reviewed_us_ttm_field_and_client_params(mocker):
    from stock_robot.data.providers.us_industry import _single_quote

    response = mocker.Mock()
    # 2026-11-16 东财单标的真实响应裁切。
    response.json.return_value = {"data": {"f57": "AAPL", "f58": "苹果", "f116": 5177380481140,
        "f115": "-", "f164": 39.17, "f167": 46.19, "f127": "信息技术"}}
    get = mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    quote = _single_quote("105.AAPL")
    assert quote["pe"] == 39.17
    assert quote["pb"] == 46.19
    assert quote["basis_verified"] is True
    assert quote["revenue"] is None
    assert get.call_args.kwargs["params"]["invt"] == 2
    assert get.call_args.kwargs["params"]["fltt"] == 2
    assert "ut" in get.call_args.kwargs["params"]
    assert "f164" in get.call_args.kwargs["params"]["fields"]
    assert "f115" not in get.call_args.kwargs["params"]["fields"]


def test_unreviewed_batch_values_cannot_prevent_reviewed_single_fallback(mocker):
    from stock_robot.data.providers.us_industry import _quotes

    response = mocker.Mock()
    response.json.return_value = {"data": {"diff": [{"f12": "AAPL", "f9": 999, "f23": 888, "f20": 100}]}}
    mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    single = mocker.patch("stock_robot.data.providers.us_industry._single_quote", return_value={
        "symbol": "AAPL", "pe": 39.17, "pb": 46.19, "basis_verified": True})
    quotes, _ = _quotes(["105.AAPL"])
    single.assert_called_once()
    assert quotes["AAPL"]["pe"] == 39.17


def f10_row(code="AAPL", **overrides):
    # 2026-11-16 F10 主指标实测裁切。
    return {"SECURITY_CODE": code, "SECURITY_NAME_ABBR": "苹果", "PE_TTM": 39.170648618423,
            "PB": 46.188258688232, "TOTAL_MARKET_CAP": 5177380481140,
            "TURNOVER": 478834000000, "SALE_NPR": 27.6035118642, **overrides}


def test_f10_fallback_keeps_push2_failure_and_independent_source(mocker):
    import requests

    from stock_robot.data.providers.us_industry import _quotes

    response = mocker.Mock()
    response.json.return_value = {"success": True, "result": {"pages": 1, "data": [f10_row("BRK_B")]}}
    get = mocker.patch("stock_robot.data.providers.us_industry.requests.get", side_effect=[requests.ConnectionError("push2断开"), response])
    mocker.patch("stock_robot.data.providers.us_industry._single_quote", side_effect=requests.ConnectionError("单标的断开"))
    quotes, attempts = _quotes(["106.BRK_B"])
    quote = quotes["BRK_B"]
    assert quote["source"] == "东财美股 F10 主指标"
    assert quote["basis_verified"] is True
    assert quote["basis"]["endpoint"] == "RPT_USF10_DATA_MAININDICATOR"
    assert quote["pe"] == pytest.approx(39.170648618423)
    assert quote["revenue"] is None and quote["net_margin"] is None
    assert quote["revenue_verified"] is False
    assert any(x["status"] == "failed" and "push2断开" in x["reason"] for x in attempts)
    assert any(x["status"] == "failed" and "单标的断开" in x["reason"] for x in attempts)
    params = get.call_args.kwargs["params"]
    assert params["filter"] == '(SECURITY_CODE in ("BRK_B"))'
    assert "TURNOVER" not in params["columns"] and "SALE_NPR" not in params["columns"]


@pytest.mark.parametrize("row_data", [
    f10_row("WRONG"),
    f10_row(PB=None),
    f10_row(PB=True),
])
def test_f10_rejects_mismatched_identity_or_missing_positive_fields(mocker, row_data):
    from stock_robot.data.providers.us_industry import _f10_metrics

    response = mocker.Mock()
    response.json.return_value = {"success": True, "result": {"pages": 1, "data": [row_data]}}
    mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    quotes, attempts = _f10_metrics(["AAPL"])
    if row_data["SECURITY_CODE"] == "WRONG":
        assert quotes == {}
        assert any(x["status"] == "failed" for x in attempts)
    else:
        assert "AAPL" in quotes
        assert any(value is not None for value in (quotes["AAPL"]["pe"], quotes["AAPL"]["pb"]))


def test_f10_only_fills_missing_reviewed_rows_and_records_unreviewed_push2(mocker):
    from stock_robot.data.providers.us_industry import _quotes

    response = mocker.Mock()
    response.json.return_value = {"data": {"diff": [
        {"f12": code, "f20": 100, "f9": 10, "f23": 2} for code in ("AAPL", "MSFT")]}}
    mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    mocker.patch("stock_robot.data.providers.us_industry._single_quote", side_effect=lambda secid: {
        "symbol": secid.split(".")[1], "basis_verified": secid.endswith("AAPL"),
        "market_cap": 100, "pe": 10, "pb": 2, "source": "东财美股行情"})
    fallback = mocker.patch("stock_robot.data.providers.us_industry._f10_metrics", return_value=({"MSFT": {
        "symbol": "MSFT", "basis_verified": True, "market_cap": 200, "pe": 20, "pb": 3,
        "source": "东财美股 F10 主指标", "revenue": None}}, []))
    quotes, attempts = _quotes(["105.AAPL", "105.MSFT"])
    fallback.assert_called_once_with(["MSFT"])
    assert quotes["AAPL"]["source"] == "东财美股行情"
    assert quotes["MSFT"]["source"] == "东财美股 F10 主指标"
    assert any(x["status"] == "unverified" for x in attempts)


def test_new_cache_version_does_not_reuse_old_snapshot(mocker, tmp_path):
    import json

    from stock_robot.data.cache.manager import CacheManager

    cache = CacheManager(tmp_path / "cache.db")
    cache.put("us_industry_quotes", "us_industry::v2::AAPL::系统软件", "snapshot",
              json.dumps({"version": 2, "quotes": {"AAPL": {"pe": 9999}}}))
    mocker.patch("stock_robot.data.providers.us_industry._profiles", side_effect=[[row("AAPL")], []])
    quotes = mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=({}, []))
    us_industry_result("AAPL", cache=cache)
    quotes.assert_called_once()


def test_reviewed_push2_success_does_not_call_f10(mocker):
    from stock_robot.data.providers.us_industry import _quotes

    response = mocker.Mock()
    response.json.return_value = {"data": {"diff": []}}
    mocker.patch("stock_robot.data.providers.us_industry.requests.get", return_value=response)
    mocker.patch("stock_robot.data.providers.us_industry._single_quote", return_value={"symbol": "AAPL", "basis_verified": True,
        "market_cap": 5177380481140, "pe": 39.17, "pb": 46.19, "source": "东财美股行情"})
    fallback = mocker.patch("stock_robot.data.providers.us_industry._f10_metrics")
    quotes, _ = _quotes(["105.AAPL"])
    assert quotes["AAPL"]["pe"] == 39.17
    fallback.assert_not_called()
def test_filter_members_accepts_class_shares():
    from stock_robot.data.providers.us_industry import filter_members

    rows = [{"SECURITY_CODE": code, "SECUCODE": code + ".N", "ORG_NAME": code,
             "BELONG_INDUSTRY": "测试"} for code in ("BRK.B", "BF_B", "MOG-A", "AAPL")]
    assert set(filter_members(rows, "测试", "AAPL")) == {"BRK.B", "BF.B", "MOG.A"}


def test_pe_pb_samples_are_independent():
    from stock_robot.data.providers.us_industry import metric_values

    rows = [{"pe": 10, "pb": None, "market_cap": 100},
            {"pe": None, "pb": 2, "market_cap": 90},
            {"pe": 12, "pb": 3, "market_cap": None}]
    assert metric_values(rows, "pe") == [10, 12]
    assert metric_values(rows, "pb") == [2, 3]
    assert metric_values(rows, "market_cap") == [100, 90]


def test_selected_peers_keep_partial_metrics_and_isolate_balance_failure(mocker):
    from stock_robot.data.processing.enrichers.us_industry_enricher import (
        UsIndustryEnricher,
    )
    from stock_robot.data.schemas import AnalysisContext, IndustryData

    peers = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    quotes = {code: {"symbol": code, "basis_verified": True, "market_cap": 100,
                     "pe": None if code == "AAA" else 10, "pb": None if code == "BBB" else 2}
              for code in ["AAPL", *peers]}
    op = {code: {"basis": "TTM", "end": "2026-09-30", "currency": "USD",
                 "net_profits": [10, 10, 10, 10]} for code in quotes}
    def balance(code, statement):
        assert statement == "资产负债表"
        if code == "AAA":
            raise ValueError("balance failed")
        return {"2026-09-30": {"004013999": 100, "_meta": {"currency": "USD"}}}
    mocker.patch("stock_robot.data.providers.us_stock._statement", side_effect=balance)
    ctx = AnalysisContext(symbol="AAPL", market="us", name="Apple")
    ctx.industry_data = IndustryData(symbol="AAPL", industry="test", sector="", peers=peers,
        comparison_snapshot={"target": quotes["AAPL"], "quotes": quotes, "operating": op})
    mocker.patch("stock_robot.data.providers.us_industry._profiles", side_effect=[
        [row("AAPL")], [row(code) for code in peers]])
    mocker.patch("stock_robot.data.providers.us_industry._quotes", return_value=(quotes, []))
    mocker.patch("stock_robot.data.providers.us_operating.load_operating", return_value=op)
    result = us_industry_result("AAPL")
    assert result.value is not None
    assert set(result.value.peers) == set(peers)
    ctx.industry_data = result.value
    UsIndustryEnricher().enrich(ctx)
    enriched = ctx.enriched_industry
    assert enriched is not None
    assert enriched.peer_count == 6
    assert enriched.peer_pe_sample == enriched.peer_pb_sample == 5
    metrics = enriched.comparison["periods"]["latest"]["metrics"]
    roe = next(metric for metric in metrics if metric["key"] == "roe")
    assert roe["target"] == 40
    assert roe["sample_count"] == 5
    assert enriched.top_peers[0].roe is None
