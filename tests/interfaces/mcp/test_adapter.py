"""MCPAdapter 单元测试"""
import pytest

from stock_robot.interfaces.mcp.adapter import MCPAdapter
from stock_robot.interfaces.mcp.schemas import MCPToolCallResult, MCPToolDefinition


class TestMCPAdapterToolToProtocol:
    @pytest.mark.asyncio
    async def test_mcp_tool_protocol_execute_success(self):
        mcp_tool = MCPToolDefinition(name="test_tool", description="测试",
                                     input_schema={"type": "object", "properties": {}})

        class FakeCaller:
            async def call_tool(self, name, arguments):
                return MCPToolCallResult(content=[{"type": "text", "text": "执行结果"}], is_error=False)

        adapter = MCPAdapter(caller=FakeCaller())
        tool = adapter.tool_to_protocol(mcp_tool, source="mcp_internal")
        result = await tool.execute(param1="value1")
        assert result.status == "success"
        assert "执行结果" in str(result.data)

    @pytest.mark.asyncio
    async def test_mcp_tool_protocol_execute_error(self):
        mcp_tool = MCPToolDefinition(name="broken_tool", description="故障工具",
                                     input_schema={"type": "object", "properties": {}})

        class FakeCaller:
            async def call_tool(self, name, arguments):
                return MCPToolCallResult(content=[{"type": "text", "text": "超时错误"}], is_error=True)

        adapter = MCPAdapter(caller=FakeCaller())
        tool = adapter.tool_to_protocol(mcp_tool, source="mcp_internal")
        result = await tool.execute()
        assert result.status == "error"
