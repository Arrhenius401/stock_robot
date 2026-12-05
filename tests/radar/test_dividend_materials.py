"""旧研究缓存不能自动变成入池或派息证据。"""

import json
from pathlib import Path

from click.testing import CliRunner

from stock_robot.dividend_materials import (
    archive_dividends,
    prepare_dividends,
)


def test_prepare_cli_preserves_sources_and_blocks_input_overwrite(tmp_path):
    source = tmp_path / "candidates.json"
    output = tmp_path / "prepared.json"
    source.write_text(json.dumps([{"symbol": "600900", "name": "长江"}]), encoding="utf-8")
    result = CliRunner().invoke(prepare_dividends, ["--candidates", str(source), "--output", str(output)])
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    assert len(data["input_sources"][0]["sha256"]) == 64
    assert "正式筛选未启用" in result.output
    blocked = CliRunner().invoke(prepare_dividends, ["--candidates", str(source), "--output", str(source)])
    assert blocked.exit_code != 0
    assert json.loads(source.read_text(encoding="utf-8"))[0]["symbol"] == "600900"


def test_archive_input_inside_raw_directory_is_rejected(tmp_path):
    archive = tmp_path / 'archive'
    archive.mkdir()
    source = archive / 'manifest.json'
    source.write_text('{"documents": []}', encoding='utf-8')
    result = CliRunner().invoke(archive_dividends, ['--input', str(source), '--archive-dir', str(archive),
                                                  '--output', str(tmp_path / 'result.json')])
    assert result.exit_code != 0
    assert '归档目录之外' in result.output
    assert source.read_text(encoding='utf-8') == '{"documents": []}'


def test_archive_cli_uses_collector_without_financial_verdict(tmp_path, monkeypatch):
    import stock_robot.dividend_materials as module

    source = Path(__file__).parents[1] / "resources/radar/stock-dividend-documents.json"
    output = tmp_path / "result.json"

    def collect(documents, _archive_dir, **_options):
        return {"items": [{"symbol": item["symbol"], "fiscal_year": item["fiscal_year"]} for item in documents]}

    monkeypatch.setattr(module, "collect_documents", collect)
    result = CliRunner().invoke(archive_dividends, ["--input", str(source), "--archive-dir", str(tmp_path / "archive"), "--output", str(output)])
    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert [item["fiscal_year"] for item in payload["items"]] == [2023, 2024, 2025]
    assert payload["financial_verified"] is False
    assert payload["rule_enabled"] is False
