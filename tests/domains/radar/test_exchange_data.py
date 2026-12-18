"""交易所公开日终 CSV 兜底的数据边界测试。"""

import hashlib
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError

import pytest

from stock_robot.domains.radar.data import (
    OfficialExchangeETFDataProvider,
    ProviderCircuitOpenError,
    RadarDataError,
)


def _config(path: Path, template: str, *, enabled: bool = True) -> None:
    path.write_text(
        "sources:\n"
        f"  sse:\n    enabled: {str(enabled).lower()}\n    url_template: '{template}'\n    encoding: utf-8\n"
        f"  szse:\n    enabled: {str(enabled).lower()}\n    url_template: '{template}'\n    encoding: utf-8\n",
        encoding="utf-8",
    )


def test_official_exchange_downloads_configured_official_csv():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        config = Path(tmp_dir) / "sources.yaml"
        _config(config, "https://query.sse.com.cn/etf/{symbol}?start={start}&end={end}")
        requested: list[str] = []
        provider = OfficialExchangeETFDataProvider(
            config_path=config,
            downloader=lambda url: requested.append(url) or "日期,开盘,最高,最低,收盘,成交额\n2024-01-02,1,2,0.5,1.5,100\n".encode(),
        )

        result = provider.fetch_daily("510300", date(2024, 1, 1), date(2024, 1, 3))

        assert len(result) == 1
        assert result.iloc[0].close == 1.5
        assert requested == ["https://query.sse.com.cn/etf/510300?start=20240101&end=20240103"]


def test_official_exchange_rejects_non_official_download_host():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        config = Path(tmp_dir) / "sources.yaml"
        _config(config, "https://example.com/etf/{symbol}")
        provider = OfficialExchangeETFDataProvider(config_path=config)

        with pytest.raises(RadarDataError, match="必须为上交所或深交所"):
            provider.fetch_daily("510300", date(2024, 1, 1), date(2024, 1, 3))


def test_official_csv_receipt_is_committed_with_history(tmp_path):
    from stock_robot.domains.radar.data import FallbackETFDataProvider
    from stock_robot.domains.radar.history import HistoryStore, HistorySynchronizer

    source_url = "https://query.sse.com.cn/etf"
    config = tmp_path / "sources.yaml"
    _config(config, source_url)
    raw = b"date,open,high,low,close,amount\n2024-01-02,1,2,0.5,1.5,100\n"
    provider = OfficialExchangeETFDataProvider(config_path=config, downloader=lambda _: raw)
    store = HistoryStore(tmp_path / "radar.db")
    sync = HistorySynchronizer(store, FallbackETFDataProvider([provider]))
    day = date(2024, 1, 2)
    frame, _, record = sync.prepare_result("510300", "sse", day, day)
    assert len(frame) == 1 and frame.iloc[0].close == 1.5
    assert record.sources[0]["source_url"] == source_url
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT sha256, first_date, last_date, observations FROM daily_file_receipts").fetchone() == (
            hashlib.sha256(raw).hexdigest(), day.isoformat(), day.isoformat(), 1,
        )


def test_official_exchange_skips_disabled_source_without_network_request():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        config = Path(tmp_dir) / "sources.yaml"
        _config(config, "https://query.sse.com.cn/etf/{symbol}", enabled=False)
        provider = OfficialExchangeETFDataProvider(config_path=config)

        with pytest.raises(RadarDataError, match="尚未启用"):
            provider.fetch_daily("510300", date(2024, 1, 1), date(2024, 1, 3))


def test_official_exchange_opens_circuit_after_network_failure():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        config = Path(tmp_dir) / "sources.yaml"
        _config(config, "https://query.sse.com.cn/etf/{symbol}")
        calls = 0

        def unavailable(url: str) -> bytes:
            nonlocal calls
            calls += 1
            raise URLError("offline")

        provider = OfficialExchangeETFDataProvider(config_path=config, downloader=unavailable)

        with pytest.raises(RadarDataError, match="已熔断"):
            provider.fetch_daily("510300", date(2024, 1, 1), date(2024, 1, 3))
        with pytest.raises(ProviderCircuitOpenError):
            provider.fetch_daily("510500", date(2024, 1, 1), date(2024, 1, 3))
        assert calls == 1


def test_official_exchange_result_reports_source_and_failure():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        config = Path(tmp_dir) / "sources.yaml"
        _config(config, "https://query.sse.com.cn/etf/{symbol}")
        provider = OfficialExchangeETFDataProvider(
            config_path=config,
            downloader=lambda url: "日期,开盘,最高,最低,收盘,成交额\n2024-01-02,1,2,0.5,1.5,100\n".encode(),
        )

        result = provider.fetch_daily_result("510300", date(2024, 1, 1), date(2024, 1, 3))

        assert result.record.source == "OfficialExchangeETFDataProvider"
        assert result.record.result_state == "complete"
        assert result.value is not None
        assert result.value.iloc[0].close == 1.5

        unavailable = OfficialExchangeETFDataProvider(
            config_path=config,
            downloader=lambda url: (_ for _ in ()).throw(URLError("offline")),
        )
        failed = unavailable.fetch_daily_result("510300", date(2024, 1, 1), date(2024, 1, 3))
        assert failed.value is None
        assert failed.record.result_state == "failed"
        assert "offline" not in failed.record.error_message
