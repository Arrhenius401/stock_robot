"""旧研究缓存不能自动变成入池或派息证据。"""

import json

from click.testing import CliRunner

from stock_robot.domains.stock.dividend.dividend_materials import (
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
