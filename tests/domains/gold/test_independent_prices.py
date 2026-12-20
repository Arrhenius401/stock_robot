"""黄金整段换源、日线时间和宏观状态在统一采集及两类报告间保持一致。"""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from stock_robot.domains.gold import (
    domestic_backup,
    imf_reserves,
    international_backup,
    sources,
)
from stock_robot.domains.gold.data import GoldCollector
from stock_robot.domains.gold.models import GoldBar
from stock_robot.domains.gold.service import GoldService

NOW = datetime(2026, 12, 19, 14, tzinfo=UTC)
END = date(2026, 12, 17)  # 纽约日期减二，周四。


def _direct_source(module, function, kwargs, *, timeout):
    return sources.fetch_source(**kwargs)


def _quote(day, close=102):
    stamp = int(datetime.combine(day, datetime.min.time(), tzinfo=UTC).timestamp())
    return [stamp, close, 100, 105, 98]


def _response(lines, code="XAUUSD"):
    # 故意交换开收盘列，确保按字段名读取。
    return json.dumps({"code": 20000, "data": {
        "fields": ["tick_at", "close_px", "open_px", "high_px", "low_px"],
        "candle": {code: {"securities_type": "commodity", "lines": lines}},
    }}).encode()


def test_international_backup_validates_utc_dates_and_excludes_flat_holiday_rows():
    prior = _quote(END - timedelta(days=1))
    flat = [prior[0], 101, 101, 101, 101]
    content = _response([_quote(END + timedelta(days=1)), _quote(END), flat])
    bars = international_backup.parse_international(content, END - timedelta(days=1), END)
    assert bars == [GoldBar(trade_date=END, open=100, high=105, low=98, close=102)]


@pytest.mark.parametrize("bad", ["code", "timestamp", "duplicate", "ohlc"])
def test_international_backup_rejects_wrong_identity_dates_or_prices(bad):
    row = _quote(END)
    if bad == "timestamp":
        row[0] += 1
    elif bad == "ohlc":
        row[1] = 200
    with pytest.raises(ValueError):
        international_backup.parse_international(
            _response([row, row] if bad == "duplicate" else [row], "XAGUSD" if bad == "code" else "XAUUSD"),
            END, END,
        )


def test_international_outage_switches_whole_series_and_keeps_source_on_cache_hit(mocker, tmp_path):
    primary = mocker.patch.object(sources, "_fetch", side_effect=TimeoutError())
    backup = mocker.patch.object(international_backup, "get")
    days = [END - timedelta(days=i) for i in range(-1, 1850)]
    backup.return_value.content = _response([_quote(day) for day in days if day.weekday() < 5])
    collector = GoldCollector(tmp_path, sources=["international"], request_executor=_direct_source)
    service = GoldService(config={}, collector=collector)
    for objective, status in ((True, "live"), (False, "cache")):
        payload = service.run(now=NOW + timedelta(minutes=int(not objective)), objective=objective, save=False)
        market = payload["markets"]["international"]
        assert market["as_of"] == END.isoformat() and market["indicators"]["ma60"] == 102
        assert market["source"] == international_backup.SOURCE and market["result_state"] == "complete"
        assert payload["sources"][0]["collection_record"]["cache_status"] == status
        text = payload["markdown"]
        assert "华尔街见闻" in text and "国际 XAU/USD" in text and "CFD" not in text
        assert "已排除纽约当日及前一日" in text
    assert primary.call_count == 2 and backup.call_count == 1


@pytest.mark.parametrize("key", ["domestic", "international"])
def test_newer_one_day_backup_never_replaces_complete_current_history(mocker, key):
    end = END + timedelta(days=int(key == "domestic"))
    latest = end - timedelta(days=1)
    days = [latest - timedelta(days=i) for i in range(1849, -1, -1)]
    days = [day for day in days if day.weekday() < 5]
    one = [GoldBar(trade_date=end, open=103, high=104, low=101, close=102)]
    if key == "domestic":
        raw = json.dumps({"time": [[d.isoformat(), 100, 101, 99, 102] for d in days]}).encode()
        mocker.patch.object(sources, "_fetch", side_effect=[raw, TimeoutError(), TimeoutError()])
        backup = mocker.patch.object(domestic_backup, "fetch_domestic", return_value=one)
    else:
        raw = json.dumps([{"date": d.isoformat(), "open": 100, "close": 101, "low": 99, "high": 102}
                          for d in days]).encode()
        mocker.patch.object(sources, "_fetch", return_value=b"callback(" + raw + b")")
        backup = mocker.patch.object(international_backup, "fetch_international", return_value=one)
    result = sources.fetch_source(key, NOW.isoformat())
    backup.assert_called_once()
    assert result["source"] == sources.SOURCE_INFO[key][1]
    assert len(result["bars"]) == len(days) and result["bars"][-1]["trade_date"] == latest.isoformat()
    assert result["metadata"]["price_attempts"][-1]["status"] == "rejected"


def test_domestic_timeouts_leave_budget_for_independent_source(mocker):
    primary = mocker.patch.object(sources, "_fetch", side_effect=TimeoutError())
    day = date(2026, 12, 18)
    backup = mocker.patch.object(domestic_backup, "fetch_domestic", return_value=[
        GoldBar(trade_date=day, open=101, high=103, low=98, close=102),
    ])
    result = sources.fetch_source("domestic", NOW.isoformat())
    assert sum(call.kwargs["timeout"] for call in primary.call_args_list) <= 15
    assert result["source"] == domestic_backup.SOURCE and len(result["bars"]) == 1
    backup.assert_called_once()


def test_expired_imf_observations_are_historical_in_both_report_sections(mocker, tmp_path):
    header = ("DATAFLOW,COUNTRY,INDICATOR,UNIT,FREQUENCY,TIME_PERIOD,OBS_VALUE,SCALE,"
              "DERIVATION_TYPE,IFS_FLAG,PUBLISHER,PUBLICATION_DATE,UPDATE_DATE")
    row = ("IMF.STA:IL(13.0.1),G001,RGV_REVS,FTO,M,2024-M01,1159162107,6,"
           "O,true,IMF,2026-12-19T10:00:00Z,2026-12-19T10:00:01Z")
    mocker.patch.object(imf_reserves, "collection_get").return_value.content = f"{header}\n{row}\n".encode()
    collector = GoldCollector(tmp_path, sources=["global_reserves"], request_executor=_direct_source)
    payload = GoldService(config={}, collector=collector).run(now=NOW, objective=True, save=False)
    assert "历史参考值" in payload["markdown"]
    coverage = next(section for section in payload["objective_report"]["sections"] if section["title"] == "数据覆盖与口径")
    table = next(block for block in coverage["blocks"] if block["type"] == "table")
    assert table["rows"][0][1:] == [imf_reserves.SOURCE, "2024-01-31", "旧缓存/过期"]
