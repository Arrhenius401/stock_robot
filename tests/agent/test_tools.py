"""ToolResult / ToolProtocol / ToolRegistry 单元测试"""

import pytest

from agent.tools import ToolResult


class FakeTool:
    def __init__(self, name, description, parameters=None, tags=None,
                 source="pipeline", return_data=None):
        self.name = name
        self.description = description
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.tags = tags or []
        self.source = source
        self._return = return_data

    async def execute(self, **kwargs):
        return ToolResult(status="success", data=self._return)


class TestToolRegistry:
    @pytest.fixture
    def registry(self):
        from agent.tools import ToolRegistry
        return ToolRegistry()

    @pytest.fixture
    def sample_tools(self):
        return [
            FakeTool("analyze_stock", "分析单只股票的基本面和技术面，需要 stock_code 参数",
                     tags=["pipeline", "stock", "analysis"]),
            FakeTool("analyze_index", "分析指数，需要 index_code 参数",
                     tags=["pipeline", "index", "analysis"]),
            FakeTool("rag_search", "搜索知识库获取研报观点",
                     tags=["rag", "knowledge"]),
        ]

    def test_match_filters_by_tags(self, registry, sample_tools):
        for t in sample_tools:
            registry.register(t)

        results = registry.match("分析", tags=["pipeline"])
        names = [t.name for t in results]
        assert "analyze_stock" in names
        assert "analyze_index" in names
        assert "rag_search" not in names

    def test_match_without_tags_returns_all_with_similar_description(self, registry, sample_tools):
        for t in sample_tools:
            registry.register(t)

        results = registry.match("搜索")
        names = [t.name for t in results]
        assert "rag_search" in names

    def test_match_returns_empty_for_no_match(self, registry, sample_tools):
        for t in sample_tools:
            registry.register(t)

        results = registry.match("翻译文档", tags=["mcp_external"])
        assert results == []

    def test_match_without_tags_only_returns_score_above_zero(self, registry):
        """无 tag 过滤时，只返回描述包含关键词的工具（score > 0）"""
        tool = FakeTool("no_match_tool", "无关描述", tags=["test"])
        registry.register(tool)

        results = registry.match("xyzabc")
        assert len(results) == 0

    def test_match_falls_back_to_cjk_bigrams(self, registry):
        """无空格中文输入按字符二元组回退匹配工具名/描述"""
        tool = FakeTool("demo_analysis", "对股票进行全面分析，返回报告",
                        tags=["demo"], source="test")
        registry.register(tool)

        candidates = registry.match("帮我分析平安银行")

        assert [t.name for t in candidates] == ["demo_analysis"]

    def test_register_duplicate_name_updates_tag_index(self, registry):
        tool1 = FakeTool("t1", "desc", tags=["pipeline"])
        tool2 = FakeTool("t1", "desc", tags=["rag"])
        registry.register(tool1)
        registry.register(tool2)

        assert len(registry.match("desc", tags=["pipeline"])) == 0
        assert len(registry.match("desc", tags=["rag"])) == 1
