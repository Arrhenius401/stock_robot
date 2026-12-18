from datetime import date, datetime
from io import BytesIO

import pytest
from openpyxl import Workbook

from stock_robot.domains.index.hk_pe import parse_hsi_pe


def workbook(title="Hang Seng Index", metric="MONTH-END WEIGHTED AVERAGE P/E RATIO (times)"):
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "HSI"
    sheet.append([metric])
    sheet.append(["(last update on 30 Sep 2026)"])
    sheet.append([None, title])
    sheet.append([date(2026, 9, 30), 13.79])
    result = BytesIO()
    book.save(result)
    return result.getvalue()


def test_pe_requires_correct_type_and_identity():
    assert parse_hsi_pe(workbook(), "HSI", "Hang Seng Index") == (date(2026, 9, 30), 13.79)
    with pytest.raises(ValueError):
        parse_hsi_pe(b"<html>404</html>", "HSI", "Hang Seng Index")
    with pytest.raises(ValueError):
        parse_hsi_pe(workbook(title="Other"), "HSI", "Hang Seng Index")
    with pytest.raises(ValueError):
        parse_hsi_pe(workbook(metric="OTHER"), "HSI", "Hang Seng Index")


def test_month_only_snapshot_never_displays_a_fabricated_day():
    from stock_robot.data.schemas import (
        AnalysisTarget,
        IndexAnalysisContext,
        IndexValuationData,
    )
    from stock_robot.domains.index.build_single import IndexReportBuilder
    from stock_robot.domains.index.presentation import valuation_rows
    from stock_robot.report.valuation_dates import index_date_presentation

    value = IndexValuationData(symbol="HSTECH", date=date(2026, 5, 31), pe_snapshot=20.0,
        pe_snapshot_period="2026-05", pe_snapshot_basis="月末加权平均市盈率", valuation_valid=False)
    target = AnalysisTarget(target_type="index", symbol="HSTECH", name="恒生科技", market="hk", index_style="overseas")
    ctx = IndexAnalysisContext(target=target, valuation_data=value)
    assert "2026-05-31" not in str(valuation_rows(ctx))
    assert "2026-05" in str(valuation_rows(ctx))
    assert "2026-05-31" not in str(index_date_presentation(value, {"pe_snapshot": 20.0}, strategy=False))
    assert "2026-05-31" not in str(IndexReportBuilder().build(ctx, []).data_quality)


def test_corrupt_xlsx_has_safe_parse_error():
    with pytest.raises(ValueError):
        parse_hsi_pe(b"PKbroken", "HSI", "Hang Seng Index")


def test_corrupt_cached_xlsx_is_refetched(monkeypatch, tmp_path):
    import base64
    from unittest.mock import Mock

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.domains.index.hk_pe import fetch_hsi_pe

    cache = CacheManager(tmp_path / "pe.db")
    cache.put("hsi_pe", "00001.00", "xlsx", base64.b64encode(b"PKbroken").decode())
    response = Mock(content=workbook())
    monkeypatch.setattr("stock_robot.domains.index.hk_pe.requests.get", lambda *args, **kwargs: response)
    result = fetch_hsi_pe("HSI", "00001.00", cache)
    assert result.value is not None and result.value.pe_snapshot == 13.79
    saved = cache.get_entry("hsi_pe", "00001.00", "xlsx")
    assert saved and "sha256" in saved.value


def test_hsi_official_failure_keeps_mirror_month_and_source(tmp_path, mocker):
    from datetime import timedelta

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.domains.index.hk_pe import HSI_MIRROR, fetch_hsi_pe

    latest = datetime.now().astimezone().date().replace(day=1) - timedelta(days=1)
    page = f"""<title>恒生指数市盈率_乐咕乐股网</title><table id="tableID">
    <tr><th>时间</th><th>恒生指数</th><th>市盈率（PE)</th></tr>
    <tr><td>{latest.year}年{latest.month}月</td><td>22902.43</td><td>12.82</td></tr>
    </table>"""
    mirror = mocker.Mock(content=page.encode("utf-8"))
    mocker.patch("stock_robot.domains.index.hk_pe.requests.get", side_effect=[OSError("offline"), mirror])
    result = fetch_hsi_pe("HSI", "00001.00", CacheManager(tmp_path / "pe.db"))
    assert result.value is not None and result.value.pe_snapshot == 12.82
    assert result.value.pe_snapshot_period == latest.strftime("%Y-%m")
    assert result.value.pe_snapshot_as_of is None and result.value.pe_snapshot_source_url == HSI_MIRROR
    assert result.record.source == "乐咕乐股恒生月末估值"


def test_hstech_title_in_first_header_cell_uses_value_column():
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "HSTECH"
    sheet.append(["MONTH-END WEIGHTED AVERAGE P/E RATIO (times)"])
    sheet.append(["(last update on 30 Sep 2026)"])
    sheet.append(["Hang Seng TECH Index"])
    sheet.append(["Sep 2026", 28.23])
    result = BytesIO()
    book.save(result)
    assert parse_hsi_pe(result.getvalue(), "HSTECH", "Hang Seng TECH Index") == (date(2026, 9, 30), 28.23)


def test_quality_labels_snapshot_without_daily_samples():
    from stock_robot.data.schemas import (
        AnalysisTarget,
        IndexAnalysisContext,
        IndexValuationData,
    )
    from stock_robot.domains.index.presentation import build_quality

    value = IndexValuationData(symbol="HSI", date=date(2026, 10, 30), pe_snapshot=13.04,
        pe_snapshot_as_of=date(2026, 10, 30), pe_snapshot_basis="月末加权平均市盈率")
    ctx = IndexAnalysisContext(target=AnalysisTarget(
        target_type="index", symbol="HSI", name="恒生指数", market="hk", index_style="overseas"), valuation_data=value)
    quality = build_quality(ctx, {"valuation": {"status": "partial", "metrics": {}}})
    fields = {field["label"]: field["value"] for dimension in quality["dimensions"]
              if dimension["key"] == "valuation" for field in dimension["fields"]}
    assert "PE 无日频样本" in fields["样本范围"]
    assert "PE 快照 13.04" in fields["样本范围"]


def test_cache_fallback_keeps_original_collection_time(monkeypatch):
    import base64
    from types import SimpleNamespace
    from unittest.mock import Mock

    from stock_robot.domains.index.hk_pe import fetch_hsi_pe

    created = int(datetime.now().astimezone().timestamp()) - 60
    cache = Mock()
    cache.get_entry.return_value = SimpleNamespace(
        value=base64.b64encode(workbook()).decode(), created_at=created, ttl_seconds=1)
    monkeypatch.setattr("stock_robot.domains.index.hk_pe.requests.get", Mock(side_effect=OSError("offline")))
    result = fetch_hsi_pe("HSI", "00001.00", cache)
    assert result.record.cache_status == "stale"
    assert result.record.collected_at == datetime.fromtimestamp(created).astimezone()


def test_hstech_invalid_workbook_reason_reaches_report(tmp_path, mocker):
    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.schemas import AnalysisTarget, IndexAnalysisContext
    from stock_robot.domains.index.analysis.valuation import IndexValuationAnalyzer
    from stock_robot.domains.index.build_single import IndexReportBuilder
    from stock_robot.domains.index.hk_pe import fetch_hsi_pe

    response = mocker.patch("stock_robot.domains.index.hk_pe.requests.get").return_value
    response.content = b"<html>"
    value = fetch_hsi_pe("HSTECH", "02083.00", CacheManager(tmp_path / "pe.db"))
    assert value.value is None
    assert "恒生估值响应不是 XLSX" in value.record.error_message
    target = AnalysisTarget(target_type="index", symbol="HSTECH", name="恒生科技指数", market="hk", index_style="overseas")
    context = IndexAnalysisContext(target=target, collection_records={"index_valuation": value.record})
    result = IndexValuationAnalyzer().analyze(context)
    report = IndexReportBuilder().build(context, [result])
    assert value.record.error_message in report.section_valuation["summary"]
    assert any(row["value"] == value.record.error_message for row in report.data_quality["limitations"])


def test_hscei_month_end_snapshot(monkeypatch):
    from unittest.mock import Mock

    from stock_robot.domains.index.hk_pe import SOURCES, fetch_hsi_pe
    assert SOURCES["00014.00"] == ("hscei", "HSCEI", "Hang Seng China Enterprises Index")
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "HSCEI"
    sheet.append(["MONTH-END WEIGHTED AVERAGE P/E RATIO (times)"])
    sheet.append(["(last update on 31 Oct 2026)"])
    sheet.append([None, "Hang Seng China Enterprises Index"])
    sheet.append([date(2026, 10, 31), 12.03])
    buf = BytesIO()
    book.save(buf)
    monkeypatch.setattr("stock_robot.domains.index.hk_pe.requests.get", lambda *a, **kw: Mock(content=buf.getvalue()))
    result = fetch_hsi_pe("HSCEI", "00014.00", Mock(get_entry=Mock(return_value=None)))
    assert result.value is not None
    assert result.value.pe_snapshot == 12.03
    assert result.value.pe_percentile is None and not result.value.valuation_valid


def test_roundup_preserves_newer_date_and_survives_corrupt_cache(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.data.collection_state import ValueResult, make_record
    from stock_robot.domains.index import hk_roundup

    cache = CacheManager(tmp_path / "roundup.db")
    previous = ValueResult(None, make_record("恒生估值", "empty"))
    key = ("hsi_monthly_roundup", "hk", "last-success")
    cache.put(*key, "{")
    month = {"date": "2026-11-30", "url": "https://www.hsi.com.hk/content/dam/month.pdf",
             "values": {"00001.01": [9.33, 4.13]}}
    monkeypatch.setattr(hk_roundup, "_get", lambda *_args, **_kwargs: SimpleNamespace(
        content=b"pdf-sample", json=lambda: {"title": "Monthly Roundup (November)", "elements": {
            "url": {"value": "/content/dam/wpb/hsil/en_hk/monthly_roundup/content/20261130T000000.pdf"}}},
    ))
    monkeypatch.setattr(hk_roundup, "_parse_month", lambda *_: month)
    result = hk_roundup.add_monthly_valuation("HSI:00001.01", "00001.01", cache, previous)
    assert result.value and result.value.dividend_yield == 4.13
    assert result.value.pe_snapshot == 9.33 and result.value.pe_ttm is None
    archived = cache.get_stale("hsi_roundup_by_month", "hk", "2026-11")
    assert archived and json.loads(archived)["observations"] == 1 and json.loads(archived)["sha256"]
    monkeypatch.setattr(hk_roundup, "_parse_month", lambda *_: {**month, "date": "2026-10-30"})
    result = hk_roundup.add_monthly_valuation("HSI:00001.01", "00001.01", cache, previous, refresh=True)
    assert result.value and result.value.date.isoformat() == "2026-11-30"
    assert result.record.cache_status == "stale"
