"""IMF 国际流动性数据集的全球黄金数量、时间和原件凭据。"""
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest

from stock_robot.domains.gold import imf_reserves

NOW = datetime(2026, 12, 19, 17, tzinfo=UTC)
# 2026-12-19 匿名读取 IMF.STA,IL/G001.RGV_REVS.FTO.M，裁去未消费字段及后续月份。
_HEADER = (
    "DATAFLOW,COUNTRY,INDICATOR,UNIT,FREQUENCY,TIME_PERIOD,OBS_VALUE,SCALE,"
    "DERIVATION_TYPE,IFS_FLAG,PUBLISHER,PUBLICATION_DATE,UPDATE_DATE"
)
_JAN = (
    "IMF.STA:IL(13.0.1),G001,RGV_REVS,FTO,M,2024-M01,1159162107.428054,6,"
    "O,true,IMF,2026-12-19T10:00:39.188899700Z,2026-12-19T10:00:39.526638300Z"
)
_FEB = _JAN.replace("2024-M01,1159162107.428054", "2024-M02,1158873458.738195")
_CSV = f"{_HEADER}\n{_JAN}\n{_FEB}\n"


def test_global_volume_reaches_both_windows_and_only_fresh_snapshots_are_used(mocker, tmp_path):
    from stock_robot.domains.gold.data import GoldCollector
    from stock_robot.domains.gold.service import GoldService
    from stock_robot.domains.gold.sources import fetch_source

    def direct(module, function, kwargs, *, timeout):
        return fetch_source(**kwargs)

    request = mocker.patch.object(imf_reserves, "collection_get")
    rows = [_JAN.replace("2024-M01", f"{2024 + i // 12}-M{i % 12 + 1:02d}")
            .replace("1159162107.428054", str(1159100000 + i * 10000)) for i in range(34)]
    request.return_value.content = "\n".join([_HEADER, *rows]).encode()
    collector = GoldCollector(tmp_path, sources=["global_reserves"], request_executor=direct)
    service = GoldService(config={}, collector=collector)
    payload = service.run(now=NOW, save=False)
    item = next(row for row in payload["observations"] if row["key"] == "global_reserves")
    assert item["result_state"] == "complete" and item["state"] == "有效"
    assert item["main"]["change"] == 6 and item["marginal"]["change"] == 3
    assert "IMF 国际流动性" in payload["markdown"]
    request.side_effect = TimeoutError
    # 快照写入时间包含本轮采集耗时，模拟下一分钟刷新，避免读到未来记录。
    refreshed = service.run(now=NOW + timedelta(minutes=1), save=False, refresh_cache=True)
    old = next(row for row in refreshed["observations"] if row["key"] == "global_reserves")
    assert old["source_status"] == "stale" and old["latest_value"] == item["latest_value"]
    assert old["main"]["change"] is None and old["marginal"]["change"] is None


def test_imf_gold_volume_keeps_world_units_dates_and_receipt(mocker, tmp_path):
    request = mocker.patch.object(imf_reserves, "collection_get")
    request.return_value.content = _CSV.encode()
    result = imf_reserves.fetch_reserves(NOW, str(tmp_path))
    assert request.call_args.args == (imf_reserves.URL + "?startPeriod=2024-01",)
    assert "csv" in request.call_args.kwargs["headers"]["Accept"]
    assert result.key == "global_reserves" and result.frequency == "monthly"
    assert result.unit == "万盎司" and result.as_of == date(2024, 2, 29)
    assert result.observations[0].value == pytest.approx(115916.2107428054)
    assert result.published_at == datetime(2026, 12, 19, 10, 0, 39, 188899, tzinfo=UTC)
    assert result.metadata["update_date"] == "2026-12-19T10:00:39.526638300Z"
    assert result.metadata["coverage"]["months"] == 2
    assert result.metadata["source_file"]["sha256"] == sha256(_CSV.encode()).hexdigest()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("old,new", [
    ("G001", "CHN"), ("RGV_REVS", "RGOLDMV_REVS"), ("FTO", "USD"),
    (",M,", ",Q,"), (",6,O,", ",0,O,"), ("true", "false"),
    ("1159162107.428054", "NaN"), ("1159162107.428054", "0"),
    ("2024-M02", "2024-M03"), ("2024-M02", "2024-M01"), ("2024-M02", "2026-M12"),
    ("2026-12-19T10", "2026-12-20T10"), ("PUBLICATION_DATE", "MISSING"),
])
def test_imf_gold_rejects_wrong_identity_missing_volume_and_invalid_dates(mocker, old, new):
    request = mocker.patch.object(imf_reserves, "collection_get")
    request.return_value.content = _CSV.replace(old, new).encode()
    with pytest.raises(ValueError):
        imf_reserves.fetch_reserves(NOW)
