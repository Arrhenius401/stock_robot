"""黄金专用来源遵循统一数据和诊断契约。"""
from datetime import UTC, date, datetime

import pytest

from stock_robot.data.base import CollectionResult, DataSource
from stock_robot.data.collection_state import record_consistent
from stock_robot.domains.gold.adapter import GoldSourceAdapter
from stock_robot.domains.gold.models import GoldObservation, SourceKey
from stock_robot.domains.gold.sources import empty_series
from stock_robot.domains.radar.provider_request import ProviderRequestError

NOW = datetime(2026, 10, 26, 10, tzinfo=UTC)


def valid_response(key: SourceKey = "dollar"):
    series = empty_series(key, NOW, "")
    series.status, series.error = "ok", None
    series.observations = [GoldObservation(observation_date=date(2026, 10, 23), value=100)]
    return series.model_dump(mode="json")


def test_adapter_implements_contract_and_passes_original_budget(tmp_path):
    calls = []

    def execute(module, function, kwargs, *, timeout):
        calls.append((module, function, kwargs, timeout))
        return valid_response()

    adapter = GoldSourceAdapter(execute, tmp_path, 2592000)
    assert isinstance(adapter, DataSource)
    assert type(adapter).fetch_result is not DataSource.fetch_result
    assert adapter.supports("gold", "dollar")
    assert adapter.supports("gold", "gold_dollar")
    assert not adapter.supports("a-shares", "dollar")
    result = adapter.fetch_result("GOLD", key="dollar", now=NOW, timeout=13)
    assert isinstance(result, CollectionResult)
    assert len(result.rows) == 1 and result.rows[0].as_of == date(2026, 10, 23)
    assert result.record is not None and record_consistent(result.record)
    assert result.record.source == "美联储 H.10"
    assert result.record.collected_at == NOW
    assert result.record.result_state == "complete" and result.record.cache_status == "live"
    assert calls == [("stock_robot.domains.gold.sources", "fetch_source", {"key": "dollar", "now_iso": NOW.isoformat(),
                      "history_dir": str(tmp_path), "historical_cache_seconds": 2592000}, 13)]


def test_network_failure_has_safe_diagnostic_and_does_not_leak_secret(tmp_path):
    def fail(*args, **kwargs):
        raise RuntimeError("https://example.org/?key=secret 原始响应")

    response = GoldSourceAdapter(fail, tmp_path, 10).fetch_result("GOLD", key="dollar", now=NOW, timeout=3)
    assert response.rows == [] and response.record is not None
    assert response.record.result_state == "failed" and response.record.collected_at is None
    assert "secret" not in response.record.error_message
    assert "原始响应" not in response.record.error_message


@pytest.mark.parametrize("error", [TimeoutError("秘密"), ProviderRequestError("数据源请求超过 3 秒，已终止超时进程")])
def test_timeout_is_distinct_from_other_failures(tmp_path, error):
    def fail(*args, **kwargs):
        raise error

    response = GoldSourceAdapter(fail, tmp_path, 10).fetch_result("GOLD", key="dollar", now=NOW, timeout=3)
    assert response.record is not None and response.record.error_kind == "timeout"
    assert response.record.error_message == "黄金来源请求超时"
