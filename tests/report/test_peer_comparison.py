"""同行比较的网页数据与 Markdown 必须共享完整证据。"""
from copy import deepcopy

import pytest

from data.peer_comparison_rules import normalize_financial_rows, period_comparison
from data.schemas import AnalysisContext, AnalysisResult
from report.builder import ReportBuilder
from report.payload import build_stock_payload


def comparison_sample():
    """百分数按 12.5 = 12.5% 存储，不沿用财务维度的小数口径。"""
    def metric(key, label, target, unit="percent", count=5):
        return {"key": key, "label": label, "unit": unit, "target": target,
                "median": 10.5 if count >= 5 else None,
                "percentile": 60 if count >= 5 else None, "sample_count": count,
                "status": "ok" if count >= 5 else "partial",
                "reason": "" if count >= 5 else "样本不足：至少需要 5 家有效同行"}

    peers = [{"symbol": f"00000{i}", "name": f"同行{i}", "pe_ttm": -8 if i == 1 else 20,
              "market_cap": (7 - i) * 1e8, "price": None if i == 2 else i + 10,
              "pb": None if i == 2 else 2.5, "revenue_growth_yoy": -5.5,
              "net_margin": 10.2, "roe": 8.5, "start": "2025-01-01", "end": "2025-12-31",
              "reason": "非正 PE 不参与统计" if i == 1 else ""} for i in range(1, 7)]
    annual = {"label": "2025 年报", "start": "2025-01-01", "end": "2025-12-31",
              "basis": "年度累计；加权 ROE", "source": "经营来源",
              "metrics": [metric("revenue_growth_yoy", "营收同比", 12.5),
                          metric("net_margin", "净利率", -2.5), metric("roe", "ROE", 15.5, count=3)],
              "peers": peers}
    latest = deepcopy(annual)
    latest.update(label="2026 中报", start="2026-01-01", end="2026-06-30", basis="半年度累计；加权 ROE")
    latest["metrics"][0]["target"] = 6.25
    latest["peers"] = [{**p, "start": "2026-01-01", "end": "2026-06-30"} for p in peers]
    return {"version": 1, "scope": "申万三级：示例行业", "peer_count": 6,
            "valuation": {"as_of": "2026-10-23", "source": "估值来源",
                          "metrics": [metric("pe_ttm", "PE TTM", 22.2, "multiple"),
                                      metric("pb", "PB", 3.1, "multiple")], "peers": peers},
            "periods": {"annual": annual, "latest": latest}, "notes": ["统计已排除目标公司"], "errors": []}


@pytest.mark.parametrize("market", ["a-shares", "hk"])
def test_peer_comparison_markdown_shows_summaries_and_payload_preserves_peer_evidence(market):
    comparison = comparison_sample()
    original = deepcopy(comparison)
    result = AnalysisResult(dimension="industry", status="partial", summary="同行比较",
                            metrics={"comparison": comparison, "industry_median_pe": 9999,
                                     "top_peers": [{"symbol": "旧同行"}]})
    markdown = ReportBuilder().build("600000", "目标", [result], {}, market="港股" if market == "hk" else "A 股")
    for expected in ["估值对比", "统计期间", "2025 财年", "2026 年上半年（累计）", "12.50%", "6.25%",
                     "-2.50%", "样本不足", "估值来源", "经营来源", "2026-10-23",
                     "半年度累计", "加权 ROE", "有效同行", "5 家"]:
        assert expected in markdown
    assert "9999" not in markdown and "旧同行" not in markdown
    assert "1250.00%" not in markdown
    assert "全部同行" not in markdown and "同行6" not in markdown
    company_table = markdown.split("#### 主要同行", 1)[1].split("#### 估值对比", 1)[0]
    assert "| 同行1 | 6.00 | 11.00 | -8.00 | 2.50 |" in company_table
    assert "| 同行2 | 5.00 | — | 20.00 | — |" in company_table
    assert "| 目标（本公司） |" in company_table
    assert company_table.index("同行1") < company_table.index("同行5")
    assert markdown.count("#### 经营表现") == 1
    assert "同行市值排名" not in markdown and "PB_SOURCE" not in markdown
    payload = build_stock_payload("600000", "目标", [result], {}, AnalysisContext(symbol="600000", name="目标", market=market))
    assert payload["dimensions"]["industry"]["metrics"]["comparison"] == original
    assert comparison == original


def test_peer_comparison_markdown_failure_keeps_valuation_and_does_not_hide_reason():
    comparison = comparison_sample()
    comparison["periods"]["latest"] = {"label": "最新一期", "metrics": [], "peers": [], "reason": "经营接口超时"}
    comparison["errors"] = ["经营接口超时"]
    result = AnalysisResult(dimension="industry", status="partial", summary="", metrics={"comparison": comparison})
    markdown = ReportBuilder().build("000001", "目标", [result], {})
    assert "经营接口超时" in markdown
    assert "22.20" in markdown


def test_legacy_industry_report_still_shows_original_metrics():
    result = AnalysisResult(dimension="industry", status="ok", summary="", metrics={
        "industry": "银行", "peer_count": 8, "peers": ["600036"],
        "peer_names": {"600036": "招商银行"}, "top_peers": [{"symbol": "600036", "name": "招商银行"}],
        "peer_display_note": "仅展示头部同行名单",
    })
    markdown = ReportBuilder().build("000001", "目标", [result], {})
    assert "银行" in markdown and "8" in markdown
    assert "600036" not in markdown and "招商银行" not in markdown
    assert "仅展示头部同行名单" not in markdown


def missing_latest_comparison():
    """复现源只返回旧年报，但目标已披露更新期间的真实规则输出。"""
    rows = normalize_financial_rows([{
        "SECURITY_CODE": "600519", "SECURITY_NAME_ABBR": "目标公司",
        "REPORT_DATE": "2025-12-31", "REPORT_TYPE": "年报",
        "TOTALOPERATEREVETZ": 12.5, "XSJLL": 15.2, "ROEJQ": 20.3,
    }], "a-shares")
    comparison = comparison_sample()
    comparison["periods"]["latest"] = period_comparison(
        "latest", rows, "600519", [], expected_latest="2026-06-30")
    comparison["notes"] = []
    comparison["errors"] = []
    return comparison


def test_latest_period_reason_is_visible_with_empty_metric_summary():
    comparison = missing_latest_comparison()
    block = comparison["periods"]["latest"]
    assert len(block["metrics"]) == 3
    assert all(metric["target"] is None for metric in block["metrics"])
    result = AnalysisResult(dimension="industry", status="partial", summary="", metrics={"comparison": comparison})
    markdown = ReportBuilder().build("600519", "目标公司", [result], {})
    latest_section = markdown.split("#### 经营表现", 1)[1].split("### 5.", 1)[0]
    assert block["reason"] in latest_section
    assert "2026-06-30" in latest_section
    assert "2025 财年" in latest_section and "仅供参考" in latest_section
    assert "旧期参考·年报" not in latest_section
    assert "最新一期·年报" not in latest_section


def test_classification_staleness():
    from report.peer_comparison import format_peer_comparison_markdown
    text = format_peer_comparison_markdown({"classification_as_of": "2020-01-01"})
    assert "2020-01-01" in text and "成员可能已变化" in text


def test_cross_year_fiscal_and_rolling_periods_show_real_dates():
    from report.peer_comparison import format_peer_comparison_markdown

    comparison = comparison_sample()
    annual, latest = (comparison["periods"][key] for key in ("annual", "latest"))
    annual.update(label="完整年度（参考）", start="2025-01-27", end="2026-01-25",
                  basis="FY", reference_only=True)
    latest.update(label="TTM最新期", start="2025-10-27", end="2026-10-25", basis="TTM")
    text = format_peer_comparison_markdown(comparison)
    assert "| 完整财年¹ |" in text
    assert "2025-01-27 至 2026-01-25" in text and "仅供参考" in text
    assert "| 近 12 个月（截至 2026-10-25）" in text
    assert "2025 财年" not in text and "2026 财年" not in text
