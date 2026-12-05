"""年报建议保持原始口径和保守列映射。"""
import hashlib
from datetime import date
from pathlib import Path

import pytest

from radar.stocks.financial_extract import (
    extract_annual_text,
    extract_archived_financials,
)

URL = "https://www.cypc.com.cn/report.pdf"
AS_OF = date(2026, 10, 14)
HEADER = "公司代码：600900\n2025 年年度报告"
TABLE = """主要会计数据 单位：元 币种：人民币
2025年 2024年 本期比上年同期增减(%) 2023年
营业收入 100.00 90.00 11.11 80.00
归属于上市公司股东的净利润 30.00 25.00 20.00 20.00
归属于上市公司股东的扣除非经常性损益的净利润 28.00 24.00 16.67 19.00
经营活动产生的现金流量净额 -2.00 20.00 -110.00 18.00
"""


def extract(pages):
    return extract_annual_text(pages, symbol="600900", source_url=URL,
                               disclosed_on="2026-05-18", as_of=AS_OF)


def test_standard_table_has_three_years_and_negative_value():
    result = extract([HEADER, TABLE])
    assert result["status"] == "matched_template"
    values = result["financial_proposals"]
    assert len(values) == 12
    assert all(v["requires_review"] and not v["financial_verified"] for v in values)
    assert {(v["fiscal_year"], v["amount_yuan"]) for v in values if v["metric"] == "operating_cash_flow"} == {(2025, "-2"), (2024, "20"), (2023, "18")}
    assert {v["scope"] for v in values} == {"reported_parent", "consolidated"}
    assert all(v["page_number"] == 2 for v in values)
    assert "profits" not in result and "coverage" not in result


def test_real_adjusted_table_only_current_year():
    pages = Path("tests/resources/radar/cypc-600900-2025-annual-summary.txt").read_text(encoding="utf-8").split("\f")
    result = extract(pages)
    values = {v["metric"]: v["amount_yuan"] for v in result["financial_proposals"]}
    assert values == {"revenue": "86241940222.2", "parent_net_profit": "34502809176.39", "deducted_parent_net_profit": "33445575299.94", "operating_cash_flow": "60562925570.41"}
    assert all(v["fiscal_year"] == 2025 for v in result["financial_proposals"])
    assert result["comparison_requires_review"]


def _midea_pages():
    return Path("tests/resources/radar/cninfo-000333-2025-annual-data.txt").read_text(encoding="utf-8").split("\f")


def _midea_extract(pages):
    return extract_annual_text(pages, symbol="000333", source_url="https://static.cninfo.com.cn/finalpage/2026-03-31/1225065145.PDF",
                               disclosed_on="2026-03-31", as_of=AS_OF)


def test_real_szse_table_has_identity_and_units_but_currency_remains_pending():
    result = _midea_extract(_midea_pages())
    assert result["status"] == "pending_verification"
    assert result["financial_proposals"] == []
    assert any("第9页年度表币种" in reason for reason in result["reasons"])
    assert not any("身份" in reason for reason in result["reasons"])


def _tcl_pages():
    return Path("tests/resources/radar/cninfo-000100-2025-annual-data.txt").read_text(encoding="utf-8").split("\f")


def _tcl_extract(pages):
    return extract_annual_text(pages, symbol="000100", source_url="https://static.cninfo.com.cn/finalpage/2026-03-28/1225045623.PDF",
                               disclosed_on="2026-03-28", as_of=AS_OF)


def test_real_tcl_report_currency_definition_and_provenance():
    result = _tcl_extract(_tcl_pages())
    assert result["status"] == "matched_template", result["reasons"]
    assert len(result["financial_proposals"]) == 12
    values = {p["metric"]: p["amount_yuan"] for p in result["financial_proposals"] if p["fiscal_year"] == 2025}
    assert values == {"revenue": "184063390556", "parent_net_profit": "4516783411",
                      "deducted_parent_net_profit": "2896878481", "operating_cash_flow": "44021698580"}
    for proposal in result["financial_proposals"]:
        assert proposal["page_number"] == 9 and proposal["currency"] == "CNY"
        assert proposal["currency_evidence"][0]["page_number"] == 7
        assert "人民币元" in proposal["currency_evidence"][0]["evidence_excerpt"]
        assert proposal["requires_review"] and not proposal["financial_verified"]


@pytest.mark.parametrize("page_count, expected_count", [(21, 20), (1001, 0)])
def test_archive_verified_bytes_and_page_budget(tmp_path, monkeypatch, page_count, expected_count):
    from radar.stocks import financial_extract

    payload = b"%PDF-controlled"
    name = hashlib.sha256(URL.encode()).hexdigest() + ".pdf"
    path = tmp_path / name
    path.write_bytes(payload)
    calls = []

    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            calls.append(self.text)
            return self.text

    class Reader:
        def __init__(self, stream):
            assert stream.read() == payload
            # 校验后的路径内容变动不能改变解析字节。
            path.write_bytes(b"changed-after-validation")
            self.pages = [Page(HEADER), Page(TABLE)] + [Page("") for _ in range(page_count - 2)]

    monkeypatch.setattr(financial_extract, "PdfReader", Reader)
    item = {"symbol": "600900", "source_url": URL, "disclosed_on": "2026-05-18", "status": "downloaded", "file": name, "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}
    result = extract_archived_financials({"items": [item]}, tmp_path, AS_OF)
    assert len(calls) == expected_count
    if expected_count:
        assert result["items"][0]["file_sha256"] == item["sha256"]
        assert result["items"][0]["parsed_page_count"] == 20
        assert len(result["financial_proposals"]) == 12
    else:
        assert not result["financial_proposals"]
        assert "1000" in result["items"][0]["reasons"][0]


def test_real_financial_explanation_and_quarterly_page_is_not_annual_table():
    pages = Path("tests/resources/radar/cypc-600900-2025-annual-summary.txt").read_text(encoding="utf-8").split("\f")
    assert "报告期末公司前三年主要会计数据和财务指标的说明" in pages[2]
    assert "分季度主要财务数据" in pages[2]
    result = extract(pages)
    assert result["status"] == "matched_template"
    assert not result["reasons"]
    assert len(result["financial_proposals"]) == 4
    assert all(v["page_number"] == 2 and v["requires_review"] for v in result["financial_proposals"])


@pytest.mark.parametrize("second_amount", ["100.00", "200.00"])
def test_multiple_accounting_tables_on_same_page_are_not_selected(second_amount):
    repeated = TABLE.replace("100.00", second_amount)
    result = extract([HEADER, TABLE + "主要财务指标\n" + repeated])
    # 即使两表一致，也不猜测报表类型或合并范围。
    assert result["status"] == "pending_verification"
    assert not result["financial_proposals"]
    assert any("多个" in reason for reason in result["reasons"])
