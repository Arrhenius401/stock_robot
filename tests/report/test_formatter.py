from datetime import datetime

from stock_robot.report.formatter import ReportFormatter


class TestReportFormatter:
    def test_save_groups_stock_reports_by_category_symbol_and_year_month(self, tmp_path, monkeypatch):
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 8, 26, 9, 30, tzinfo=tz)

        monkeypatch.setattr("stock_robot.report.formatter.datetime", FixedDatetime)
        saved_path = ReportFormatter.save("# 测试报告", "000001", output_dir=tmp_path)

        assert saved_path == (tmp_path / "stock" / "000001" / "2026-08"
                              / "000001_20260826_093000.md")

    def test_save_groups_index_reports_by_category_symbol_and_year_month(self, tmp_path, monkeypatch):
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 8, 26, 9, 30, tzinfo=tz)

        monkeypatch.setattr("stock_robot.report.formatter.datetime", FixedDatetime)
        saved_path = ReportFormatter.save(
            "# 测试报告", "000300", output_dir=tmp_path, category="index"
        )

        assert saved_path == (tmp_path / "index" / "000300" / "2026-08"
                              / "000300_20260826_093000.md")
