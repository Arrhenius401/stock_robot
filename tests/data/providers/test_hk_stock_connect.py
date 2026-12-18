"""港股通名单与申万归属分离，失败不得发布不完整名单。"""
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
import pytest

from stock_robot.data.providers import hk_stock_connect as connect


def sample():
    rows = [{"f12": "00700", "f14": "腾讯控股"}, {"f12": "09988", "f14": "阿里巴巴-W"}]
    frame = pd.DataFrame({"代码": ["00700", "09988"], "名称": ["腾讯控股", "阿里巴巴-W"]})
    pages = [{"page": 1, "total": 2, "rows": rows}]
    return frame, pages


def snapshot():
    frame, pages = sample()
    return connect.build_snapshot(frame, pages, datetime(2026, 10, 24, tzinfo=UTC))


SSE_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "resources" / "hk_stock_connect" / "sse-hk-connect-eligible-sample.jsonp"
)


def sse_payload():
    return connect._sse_payload(SSE_FIXTURE.read_text(encoding="utf-8"))


def sse_snapshot():
    return connect.build_sse_snapshot(sse_payload(), datetime(2026, 10, 24, tzinfo=UTC))


def test_valid_snapshot_uses_names_not_industry_and_preserves_leading_zero():
    result = snapshot()
    assert result.source == "ak.stock_hk_ggt_components_em"
    assert result.data_date is None
    assert result.total == 2
    assert result.contains("00700.HK")
    assert not result.contains("000001")
    assert not result.contains("09999.HK")
    assert result.members[0].name == "腾讯控股"
    assert "sw_level1" not in result.members[0].model_dump()
    assert result.fetched_at.tzinfo is not None


def test_multiple_pages_must_cover_total_and_final_frame():
    frame, pages = sample()
    rows = pages[0]["rows"]
    pages = [{"page": 1, "total": 2, "rows": rows[:1]},
             {"page": 2, "total": 2, "rows": rows[1:]}]
    assert connect.build_snapshot(frame, pages, datetime.now(UTC)).total == 2


def test_sse_snapshot_filters_etf_and_records_official_source():
    result = sse_snapshot()
    assert result.source == connect.SSE_SOURCE
    assert result.source_url == connect.SSE_URL
    assert result.data_date == date(2026, 10, 23)
    assert result.total == 3
    assert result.pages[0].count == 3
    assert result.contains("00005.HK")
    assert result.contains("00700.HK")
    assert not result.contains("02800.HK")
    assert [member.name for member in result.members] == ["汇丰控股", "腾讯控股", "BABA-W"]


@pytest.mark.parametrize("case", [
     "no_page",
     "total_mismatch",
     "page_count",
     "etf_only",
     "duplicate",
     "bad_code",
     "mixed_dates",
     "naive_time",
 ])
def test_invalid_or_incomplete_sse_snapshot_is_rejected(case):
    payload = sse_payload()
    page = payload["pageHelp"]
    timestamp = datetime(2026, 10, 24, tzinfo=UTC)
    if case == "no_page":
        payload.pop("pageHelp")
    elif case == "empty":
        page["data"] = []
        page["total"] = 0
    elif case == "total_mismatch":
        page["total"] = 5
    elif case == "page_count":
        page["pageCount"] = 2
    elif case == "etf_only":
        for row in page["data"]:
            row["SECURITY_TYPE"] = "ETF"
    elif case == "duplicate":
        page["data"][0]["SECURITY_CODE"] = "00700"
    elif case == "bad_code":
        page["data"][0]["SECURITY_CODE"] = "500"
    elif case == "blank_name":
        page["data"][0]["ABBR_CN"] = ""
        page["data"][0]["ABBR_EN"] = "   "
    elif case == "mixed_dates":
        page["data"][0]["UPDATE_DATE"] = "2026-10-22"
    elif case == "bad_date":
        for row in page["data"]:
            row["UPDATE_DATE"] = "2026/10/23"
    elif case == "naive_time":
        timestamp = timestamp.replace(tzinfo=None)
    with pytest.raises((TypeError, ValueError)):
        connect.build_sse_snapshot(payload, timestamp)


@pytest.fixture
def files(tmp_path):
    mapping = tmp_path / "industry_mapping.csv"
    mapping.write_text("symbol,sw_level1,sw_level2,style_category,mapping_status\n"
                       "000001,银行,股份制银行Ⅱ,大金融,verified\n", encoding="utf-8")
    saved = tmp_path / "hk_stock_connect.snapshot.json"
    return mapping, saved


def test_refresh_result_success_and_failure_keep_old_snapshot(files, mocker):
    _, saved = files
    mocker.patch.object(connect, "fetch_sse_snapshot", return_value=sse_snapshot())
    result, record = connect.refresh_local_mapping_result(saved)
    assert result is not None and record.source == result.source
    assert (record.result_state, record.published) == ("complete", True)
    before = saved.read_bytes()
    mocker.patch.object(connect, "fetch_sse_snapshot", side_effect=connect.HKStockConnectError("失败"))
    result, record = connect.refresh_local_mapping_result(saved)
    assert result is None
    assert (record.result_state, record.published) == ("failed", False)
    assert saved.read_bytes() == before


def test_snapshot_write_failure_preserves_old_snapshot(files, mocker):
    mapping, saved = files
    saved.write_text("old successful snapshot", encoding="utf-8")
    before = mapping.read_bytes(), saved.read_bytes()
    mocker.patch.object(connect, "_atomic_write", side_effect=PermissionError("测试模拟名单发布失败"))
    with pytest.raises(OSError):
        connect.publish_snapshot(snapshot(), saved)
    assert (mapping.read_bytes(), saved.read_bytes()) == before


def test_worker_timeout_is_bounded_and_reported(mocker):
    run = mocker.patch.object(connect.subprocess, "run", side_effect=subprocess.TimeoutExpired("sdk", 45))
    with pytest.raises(connect.HKStockConnectError, match="超时"):
        connect.fetch_snapshot()
    assert run.call_args.kwargs["timeout"] == 45
