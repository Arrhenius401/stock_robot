"""雷达回测报告库发现测试。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from stock_robot.interfaces.api.report_library import get_report_detail, list_reports


def test_report_library_discovers_complete_radar_backtest():
    with TemporaryDirectory(dir=Path.cwd()) as tmp_dir:
        run_dir = Path(tmp_dir) / "radar_backtests" / "etf" / "core_rotation_v1" / "cn_hk_etf" / "2026-09" / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "report.md").write_text("# 回测\n", encoding="utf-8")
        (run_dir / "summary.json").write_text("{}", encoding="utf-8")
        (run_dir / "manifest.json").write_text('{"universe_id":"cn_hk_etf","strategy_id":"core_rotation_v1"}', encoding="utf-8")
        reports = list_reports(Path(tmp_dir), report_type="backtest")

        assert len(reports) == 1
        assert reports[0].symbol == "cn_hk_etf"
        assert get_report_detail(Path(tmp_dir), reports[0].id).report.id == reports[0].id


def test_mixed_layout_preserves_old_links(tmp_path):
    old = ""
    for folder in ("radar_backtests", "radar/backtests"):
        run = tmp_path / folder / "etf/strategy/pool/2026-12/run"
        run.mkdir(parents=True)
        (run / "report.md").write_text("# ETF", encoding="utf-8")
        (run / "summary.json").write_text("{}", encoding="utf-8")
        if folder == "radar_backtests":
            old = list_reports(tmp_path)[0].id
    reports = list_reports(tmp_path)
    assert len(reports) == 1 and reports[0].path.startswith("radar/backtests/")
    assert get_report_detail(tmp_path, old).report.symbol == "pool"
    name = "600519-2026-12-17-latest.md"
    (tmp_path / name).write_text("# A", encoding="utf-8")
    (tmp_path / "stock").mkdir()
    (tmp_path / "stock" / name).write_text("# B", encoding="utf-8")
    stock, = list_reports(tmp_path, "stock")
    assert get_report_detail(tmp_path, stock.id).report.symbol == "600519"
