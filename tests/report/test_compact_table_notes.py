"""表注保留必要的财务口径，避免推断缺失数值。"""



def test_shared_note_reuses_number_and_double_digit_markers_are_contiguous():
    from stock_robot.report.table_notes import number_table_notes

    values = {f"字段{index}": index for index in range(12)}
    groups = {(f"字段{index}",): [f"说明{index}"] for index in reversed(range(12))}
    view = number_table_notes(values, groups)
    assert next(iter(view["metrics"])) == "字段0¹"
    assert list(view["metrics"])[9:] == ["字段9¹⁰", "字段10¹¹", "字段11¹²"]
    assert view["notes"][0] == "¹ 说明0。" and view["notes"][-1] == "¹² 说明11。"
    shared = number_table_notes({"甲": 1, "乙": 2}, {("甲",): ["相同说明"], ("乙",): ["相同说明"]})
    assert list(shared["metrics"]) == ["甲¹", "乙¹"]
    assert shared["notes"] == ["¹ 相同说明。"]
    overlap = number_table_notes({"甲": 1, "乙": 2}, {("乙",): ["仅乙"], ("甲", "乙"): ["共用"]})
    assert overlap["notes"] == ["¹ 共用。", "² 仅乙。"]


def test_rerendering_legacy_index_keeps_reasons_without_mutating_snapshot():
    from stock_robot.data.schemas import (
        AnalysisResult,
        AnalysisTarget,
        IndexAnalysisContext,
    )
    from stock_robot.domains.index.build_single import (
        IndexReportBuilder,
        render_index_report_markdown,
    )

    ctx = IndexAnalysisContext(target=AnalysisTarget(target_type="index", symbol="000300", name="沪深300", index_style="broad"))
    report = IndexReportBuilder().build(ctx, [
        AnalysisResult(dimension="index_valuation", status="unavailable", summary="估值不可用", metrics={"valuation_notes": ["估值源采集失败"]}),
        AnalysisResult(dimension="index_technical", status="unavailable", summary="行情不可用", metrics={"methodology": "技术口径限制", "errors": ["行情源失败"]}),
    ])
    for section in (report.section_technical, report.section_valuation):
        section["display"].pop("table_notes", None)
        section["display"].pop("table_note_marker", None)
    original = report.model_dump()
    markdown = render_index_report_markdown(report)
    assert "估值源采集失败" in markdown and "行情源失败" in markdown and "技术口径限制" in markdown
    assert report.model_dump() == original


def test_margin_cache_refreshes_once_without_promoting_missing_value():
    import time
    from datetime import date

    from stock_robot.core.resilient_collection import ResilientCollector, Snapshot
    from stock_robot.data.cache.manager import CacheEntry
    from stock_robot.data.collection_state import make_record
    from stock_robot.data.schemas import FinancialData

    row = FinancialData(symbol="688836", fiscal_quarter=date(2026, 9, 30), precision_version=1,
                        financial_source="同花顺财报", revenue=100)
    snap = Snapshot([row], make_record("同花顺财报", "complete"), CacheEntry("[]", time.time(), 3600, None))
    assert not ResilientCollector._fresh(snap)
    row.net_margin_basis = "未取得源披露净利率"
    assert ResilientCollector._fresh(snap)
    assert row.net_margin is None
