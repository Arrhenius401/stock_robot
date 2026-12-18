"""CLI rag 命令集成测试

由于本机 chromadb 无法正常运行（hnswlib segfault），所有涉及 RAGEngine
初始化的测试均通过 mock 绕过。
"""
import pytest
from click.testing import CliRunner


@pytest.mark.parametrize("command", ["stats", "clean", "ingest"])
def test_rag_missing_chromadb_has_install_hint(monkeypatch, tmp_path, command):
    import builtins

    from stock_robot.ai.rag.engine import RAGEngine
    from stock_robot.cli import main

    original_import = builtins.__import__

    def import_without_chromadb(name, *args, **kwargs):
        if name == "chromadb":
            raise ModuleNotFoundError("No module named 'chromadb'", name="chromadb")
        return original_import(name, *args, **kwargs)

    # 保留模块可导入，复现构造函数内部缺少可选包的真实失败点。
    assert RAGEngine is not None
    monkeypatch.setattr(builtins, "__import__", import_without_chromadb)
    args = ["rag", command]
    if command == "ingest":
        doc = tmp_path / "sample.md"
        doc.write_text("# 测试报告", encoding="utf-8")
        args += [str(doc), "--source-type", "research_reports"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code != 0
    assert 'pip install -e ".[rag]"' in result.output
