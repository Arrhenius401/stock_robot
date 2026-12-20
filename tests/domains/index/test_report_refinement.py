"""新版指数报告展示和数据质量契约。"""
from stock_robot.data.schemas import AnalysisTarget, IndexAnalysisContext
from stock_robot.domains.index.build_single import (
    IndexReportBuilder,
    render_index_report_markdown,
)


def test_empty_report_has_no_fabricated_judgment_or_position():
    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    report = IndexReportBuilder().build(ctx, [])
    text = render_index_report_markdown(report)
    assert report.report_version == 2
    assert report.position_coeff is None
    assert "中性震荡" not in text
    assert "仓位" not in text
    assert report.data_quality["dimensions"]
    assert render_index_report_markdown(report) == text


def test_news_text_and_url_are_safe_and_timestamp_not_invented():
    from stock_robot.data.schemas import AnalysisResult
    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    item = {"title": "<script>bad</script>\n## 假章节", "source": "来源", "published_at": None, "url": "javascript:alert(1)"}
    result = AnalysisResult(dimension="index_sentiment", status="partial", summary="本次取得市场新闻", metrics={"items": [item]})
    text = render_index_report_markdown(IndexReportBuilder().build(ctx, [result]))
    assert "<script>" not in text
    assert "javascript:" not in text
    assert "\n## 假章节" not in text


import pytest


@pytest.mark.parametrize(("result_state", "cache_status", "error", "expected"), [
    ("partial", "live", "Shibor请求失败", "partial"),
    ("failed", "live", "官方源超时", "unavailable"),
    ("complete", "stale", "刷新失败", "partial"),
])
def test_quality_merges_collection_diagnostics_with_analysis(result_state, cache_status, error, expected):
    from stock_robot.data.schemas import AnalysisResult, DataCollectionRecord
    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    ctx.collection_records["index_macro"] = DataCollectionRecord(source="官方", result_state=result_state, cache_status=cache_status, error_message=error)
    report = IndexReportBuilder().build(ctx, [AnalysisResult(dimension="index_macro", status="ok", summary="PMI50.1", metrics={"pmi": 50.1})])
    row = next(row for row in report.data_quality["summary_rows"] if row["key"] == "macro")
    assert row["status"] == expected
    if error:
        assert error in str(report.data_quality["limitations"])
    if cache_status == "stale":
        assert "使用过期缓存" in str(report.data_quality["limitations"])


def test_daily_pe_summary_does_not_call_it_a_monthly_factsheet():
    from datetime import date

    from stock_robot.data.schemas import IndexValuationData
    from stock_robot.domains.index.analysis.valuation import IndexValuationAnalyzer
    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    ctx.valuation_data = IndexValuationData(symbol="000300", date=date(2026, 10, 28), pe_snapshot=12.76, pe_snapshot_basis="官方日频PE（peg字段，口径未声明TTM）", valuation_valid=False)
    result = IndexValuationAnalyzer().analyze(ctx)
    assert "日频PE 12.76" in result.summary
    assert "单张PE" not in result.summary


def test_global_evidence_uses_benchmark_column_and_preserves_observation_dates():
    from datetime import date
    from io import StringIO

    import pandas as pd

    from stock_robot.domains.index.global_evidence import (
        benchmark_valuation,
        latest_bis_point,
    )

    tables = pd.read_html(StringIO("""
        <table><tr><th>Fundamentals</th><th>Fund</th><th>Benchmark</th><th>As at</th></tr>
        <tr><td>Price earning / ratio (P/E)</td><td>99.0 x</td><td>14.2 x</td><td>31 Oct 2026</td></tr>
        <tr><td>Price / accounting ratio (P/B)</td><td>9.9 x</td><td>2.2 x</td><td>31 Oct 2026</td></tr>
        </table>"""))
    assert benchmark_valuation(tables[0]) == {"pe": (14.2, date(2026, 10, 31)), "pb": (2.2, date(2026, 10, 31))}
    series = "REF_AREA,TIME_PERIOD,OBS_VALUE\nJP,2026-11,\nJP,2026-10,2.1\nKR,2026-11,3.2\n"
    assert latest_bis_point(series, "JP", date(2026, 12, 4)) == ("2026-10", 2.1)
def test_nikkei_archive_keeps_index_weight_and_actual_observation_dates():
    from datetime import date

    from stock_robot.domains.index.global_evidence import parse_nikkei_series

    html = """<table><tr><th>日付</th><th>加重平均</th><th>指数ベース</th></tr>
    <tr><td>2026.12.04</td><td>14.00</td><td>18.47</td></tr>
    <tr><td>2026.12.03</td><td>13.98</td><td>18.99</td></tr>
    <tr><td>2026.12.02</td><td>13.90</td><td>-</td></tr></table>"""
    assert parse_nikkei_series(html) == {date(2026, 12, 4): 18.47, date(2026, 12, 3): 18.99}


def test_korea_macro_preserves_last_verified_rate_when_official_site_fails(monkeypatch, tmp_path):
    from datetime import date

    import requests

    from stock_robot.data.cache.manager import CacheManager
    from stock_robot.domains.index import global_evidence

    cache = CacheManager(tmp_path / "index.db")
    monkeypatch.setattr(global_evidence, "evidence_cache", lambda: cache)
    monkeypatch.setattr(global_evidence, "_bis", lambda *_: ("2026-10", 3.3, global_evidence.BIS_CPI))
    monkeypatch.setattr(global_evidence, "_bok_rate", lambda *_: ("2026-11-26", 3.25, global_evidence.BOK))
    today = date(2026, 12, 4)
    complete = global_evidence.fetch_study_macro("KOSPI", today)
    assert complete.record is not None and complete.record.result_state == "complete"

    def unavailable(*_args):
        raise requests.ReadTimeout("source unavailable")

    monkeypatch.setattr(global_evidence, "_bok_rate", unavailable)
    monkeypatch.setattr(global_evidence, "_bis", unavailable)
    partial = global_evidence.fetch_study_macro("KOSPI", today)
    assert partial.record is not None and partial.record.result_state == "partial"
    assert partial.rows[0].local_evidence[0] == {
        "label": "当地CPI同比", "value": 3.3, "as_of": "2026-10",
        "source_url": global_evidence.BIS_CPI, "source": "BIS历史缓存",
    }
    assert partial.rows[0].local_evidence[-1] == {
        "label": "政策利率", "value": 3.25, "as_of": "2026-11-26",
        "source_url": global_evidence.BOK, "source": "韩国央行历史缓存",
    }
