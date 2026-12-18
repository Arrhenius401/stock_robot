"""审核资料包保留缺口与建议来源，不自动填入规范证据。"""

from copy import deepcopy
from datetime import date
from typing import Any

from stock_robot.domains.stock.dividend.dividend_review import build_review_packet

CUTOFF = date(2026, 10, 14)


def inputs() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any], dict[str, Any]]:
    companies = [{"symbol": "600900", "name": "长江电力"}, {"symbol": "000333", "name": "美的集团"}]
    proposal = {"symbol": "600900", "source_url": "https://static.cninfo.com.cn/a.pdf",
                "disclosed_on": "2026-07-01", "fiscal_year": 2025, "amount_yuan": "100",
                "share_class": "A", "status": "matched_template", "requires_review": True}
    item = {"symbol": "600900", "source_url": proposal["source_url"], "disclosed_on": proposal["disclosed_on"],
            "file_sha256": "a" * 64, "text_sha256": "b" * 64, "status": "matched_template",
            "event_proposals": [proposal], "reasons": []}
    return companies, {"items": [item], "event_proposals": [proposal]}, {"companies": []}, {"items": []}


def test_proposal_ids_are_stable_deduplicate_exact_proposals_and_bind_original():
    companies, extraction, prepared, research = inputs()
    original = build_review_packet(companies, extraction, prepared, research, CUTOFF)
    extraction["items"].append(deepcopy(extraction["items"][0]))
    repeated = build_review_packet(companies[::-1], extraction, prepared, research, CUTOFF)
    proposal = next(row for row in repeated["companies"] if row["symbol"] == "600900")["proposals"]
    assert len(proposal) == 1
    assert proposal[0]["proposal_id"] == original["companies"][0]["proposals"][0]["proposal_id"]
    extraction["items"][0]["file_sha256"] = "c" * 64
    changed = build_review_packet(companies, extraction, prepared, research, CUTOFF)
    assert len(changed["companies"][0]["proposals"]) == 2
    assert changed["revision_sha256"] != original["revision_sha256"]


def test_untrusted_suggestion_cannot_mark_itself_verified():
    args = inputs()
    args[1]["items"][0]["event_proposals"][0].update(requires_review=False, financial_verified=True, rule_enabled=True)
    proposal = build_review_packet(*args, CUTOFF)["companies"][0]["proposals"][0]
    assert proposal["requires_review"] is proposal["fields"]["requires_review"] is True
    assert proposal["financial_verified"] is proposal["fields"]["financial_verified"] is False
    assert proposal["fields"]["rule_enabled"] is False


def test_financial_suggestions_are_traced_and_do_not_fill_profits():
    args = inputs()
    financial = deepcopy(args[1])
    for item in financial["items"]:
        item["financial_proposals"] = item.pop("event_proposals")
        item["financial_proposals"][0].update(metric="parent_net_profit", scope="reported_parent")
    packet = build_review_packet(*args, CUTOFF, financial_extraction=financial)
    first = packet["companies"][0]
    assert len(first["financial_proposals"]) == 1
    assert first["financial_proposals"][0]["fields"]["scope"] == "reported_parent"
    assert first["financial_proposals"][0]["origin"]["file_sha256"] == "a" * 64
    assert first["evidence"]["profits"] == []
    assert first["research_status"] == "pending_verification"
