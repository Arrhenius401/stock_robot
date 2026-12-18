"""批量研究工作流的隔离、续跑和证据边界。"""
import hashlib
import json
from datetime import date

import pytest

from stock_robot.domains.stock.dividend import dividend_workflow as workflow


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    calls = {"extract": 0, "discover": 0, "archive": 0}
    source = tmp_path / "companies.json"
    write(source, {"companies": [{"symbol": "600900"}, {"symbol": "000333"}]})
    def discover(companies, cutoff, cache, **kwargs):
        calls["discover"] += 1
        return {"companies": [{"symbol": c["symbol"], "status": "query_scope_complete"} for c in companies], "documents": []}
    def archive(documents, root, **kwargs):
        calls["archive"] += 1
        root.mkdir(parents=True, exist_ok=True)
        file = root / "sample.pdf"
        if not file.exists():
            file.write_bytes(b"%PDF-original")
        return {"items": [{"symbol": "600900", "status": "cached", "file": file.name, "sha256": hashlib.sha256(b"%PDF-original").hexdigest()}]}
    def extract(archived, root, cutoff):
        calls["extract"] += 1
        return {"items": [{"symbol": "600900", "status": "matched_template", "event_proposals": [{"amount_yuan": "123"}]}], "event_proposals": []}
    monkeypatch.setattr(workflow, "discover_announcements", discover)
    monkeypatch.setattr(workflow, "collect_documents", archive)
    monkeypatch.setattr(workflow, "extract_archived_documents", extract)
    monkeypatch.setattr(workflow, "build_review_packet", lambda companies, extraction, prepared, research, cutoff: {"companies": companies})
    return source, tmp_path / "work", calls


def test_workflow_keeps_every_company_and_never_promotes_proposals(pipeline):
    source, root, calls = pipeline
    result = workflow.run_workflow(source, root, date(2026, 10, 14))
    prepared = json.loads((root / "prepared.json").read_text())
    assert len(prepared["companies"]) == 2
    assert all(c["events"] == [] for c in prepared["companies"])
    assert result["summary"]["research_pending"] == 2
    assert result["rule_enabled"] is False
    assert result["research_only"] is True
    workflow.run_workflow(source, root, date(2026, 10, 14))
    assert calls == {"extract": 1, "discover": 2, "archive": 2}


def test_cache_checks_pdf_bytes_and_result_checksum(pipeline):
    source, root, calls = pipeline
    workflow.run_workflow(source, root, date(2026, 10, 14))
    (root / "pdf-archive" / "sample.pdf").write_bytes(b"%PDF-changed")
    workflow.run_workflow(source, root, date(2026, 10, 14))
    assert calls["extract"] == 2
    write(root / "extracted.json", {"items": []})
    workflow.run_workflow(source, root, date(2026, 10, 14))
    assert calls["extract"] == 3


def test_failed_rerun_replaces_old_success_and_preserves_companies(pipeline, monkeypatch):
    source, root, _ = pipeline
    workflow.run_workflow(source, root, date(2026, 10, 14))
    def failed(*args, **kwargs):
        raise OSError("network unavailable")
    monkeypatch.setattr(workflow, "discover_announcements", failed)
    result = workflow.run_workflow(source, root, date(2026, 10, 14), refresh=True)
    assert result["status"] == "partial"
    assert result["errors"][0]["stage"] == "discovery"
    assert result["summary"]["query_scope_complete"] == 0
    assert len(json.loads((root / "review-packet.json").read_text())["companies"]) == 2
    assert json.loads((root / "summary.json").read_text())["status"] == "partial"


def test_prepared_write_failure_records_failed_checkpoint(pipeline, monkeypatch):
    source, root, _ = pipeline
    original = workflow._write_json
    def write_failed(path, value):
        if path.name == "prepared.json":
            raise OSError("preparation output unavailable")
        original(path, value)
    monkeypatch.setattr(workflow, "_write_json", write_failed)
    with pytest.raises(OSError):
        workflow.run_workflow(source, root, date(2026, 10, 14))
    summary = json.loads((root / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["errors"][0]["stage"] == "preparation"


def test_annual_mode_has_independent_stages_and_never_promotes_financials(pipeline, monkeypatch):
    source, root, _ = pipeline
    modes = []
    original = workflow.discover_announcements
    def discover(*args, **kwargs):
        modes.append(kwargs.get("mode", "dividend"))
        return original(*args, **kwargs)
    monkeypatch.setattr(workflow, "discover_announcements", discover)
    monkeypatch.setattr(workflow, "extract_archived_financials", lambda *_args: {"items": [], "financial_proposals": []})
    result = workflow.run_workflow(source, root, date(2026, 10, 14), annual_reports=True)
    assert modes == ["dividend", "annual_report"]
    assert result["summary"]["financial_companies_with_proposals"] == 0
    assert result["status"] == "partial"
    assert result["stages"]["annual_discovery"]["file"] == "annual-discovery.json"
    prepared = json.loads((root / "prepared.json").read_text())
    assert all(row["profits"] == [] for row in prepared["companies"])


def test_dividend_query_429_stops_annual_query_in_same_workflow(pipeline, monkeypatch):
    source, root, _ = pipeline
    calls = []
    def limited(*args, **kwargs):
        calls.append(kwargs.get("mode", "dividend"))
        return {"companies": [], "documents": [], "source_stopped": True}
    monkeypatch.setattr(workflow, "discover_announcements", limited)
    monkeypatch.setattr(workflow, "extract_archived_financials", lambda *_args: {"items": [], "financial_proposals": []})
    result = workflow.run_workflow(source, root, date(2026, 10, 14), annual_reports=True)
    assert calls == ["dividend"]
    assert result["stages"]["annual_discovery"]["status"] == "failed"
    assert any("429" in error["message"] for error in result["errors"])
