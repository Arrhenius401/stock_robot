"""离线批量入口与缓存隔离验收。"""

import json
from datetime import date

from click.testing import CliRunner

from stock_robot.cli import main
from stock_robot.domains.stock.dividend.dividend_research import run_batch


def test_cli_no_database_or_network_and_atomic_output(tmp_path):
    source = tmp_path / "input.json"
    output = tmp_path / "output.json"
    source.write_text(json.dumps({"companies": [{"symbol": "600900"}]}), encoding="utf-8")
    result = CliRunner().invoke(main, [
        "radar", "dividend-research", "--input", str(source),
        "--output", str(output), "--as-of", "2026-10-14",
    ])
    assert result.exit_code == 0, result.output
    assert "正式筛选未启用" in result.output
    assert json.loads(output.read_text(encoding="utf-8"))["items"][0]["meets_reference_condition"] is None
    assert sorted(path.name for path in tmp_path.iterdir()) == ["input.json", "output.json"]


def test_official_normalized_fixture_and_batch_isolation(tmp_path):
    from pathlib import Path

    source = Path(__file__).parents[3] / "resources/radar/stock-dividend-evidence.json"
    records = json.loads(source.read_text(encoding="utf-8"))["companies"]
    records.append({"symbol": "000001", "profits": [{"amount_yuan": float("nan")}]})
    result = run_batch(records, date(2026, 10, 14), tmp_path)
    assert result["summary"]["complete"] == 1
    assert result["summary"]["pending_verification"] == 3
    assert result["items"][0]["meets_reference_condition"] is True
    assert result["items"][0]["annual"][0]["dividend_yuan"] == "20063938527.12"
    assert result["items"][-1]["meets_reference_condition"] is None
