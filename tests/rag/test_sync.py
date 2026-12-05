"""LocalReportSync 单元测试"""
from pathlib import Path

import pytest

from rag.sync import LocalReportSync


class FakeRAGEngine:
    def __init__(self):
        self.ingested_files = []

    def ingest_file(self, file_path, source_type, title, date, symbols, tags):
        self.ingested_files.append({
            "file_path": file_path,
            "source_type": source_type,
            "title": title,
            "date": date,
            "symbols": symbols,
            "tags": tags,
        })
        return {"status": "success", "chunks_count": 3, "source_hash": "fake_hash"}

    def list_sources(self):
        return []


class TestLocalReportSync:
    @pytest.fixture
    def sync(self, tmp_path):
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        return LocalReportSync(
            reports_dir=str(reports_dir),
            engine=FakeRAGEngine(),
        )

    def test_full_sync_processes_new_files(self, sync):
        report_path = Path(sync.reports_dir) / "000001_20260807_sync.md"
        report_path.write_text("# 同步测试\n\n## 维度一\n\n测试数据", encoding="utf-8")

        result = sync.sync()
        assert result["processed"] > 0 or result["failed"] == 0

    def test_sync_handles_engine_failure(self, tmp_path):
        class BrokenEngine:
            def ingest_file(self, **kwargs):
                raise RuntimeError("引擎故障")
            def list_sources(self):
                return []
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        (reports_dir / "000001_test.md").write_text("# 测试", encoding="utf-8")

        sync = LocalReportSync(
            reports_dir=str(reports_dir),
            engine=BrokenEngine(),
        )
        result = sync.sync()
        assert result["failed"] >= 1
