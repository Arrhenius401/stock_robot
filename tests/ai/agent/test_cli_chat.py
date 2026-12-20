"""CLI chat 命令集成测试"""
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from stock_robot.cli import main


class TestChatCommand:
    @pytest.fixture
    def runner(self):
        return CliRunner()

    def test_chat_ask_single_shot(self, runner, mocker):
        """单次对话模式 —— 验证 --ask 选项被接受"""
        mocker.patch(
            "stock_robot.interfaces.api.bootstrap.build_agent_core",
            return_value=SimpleNamespace(llm=None, registry=object(), model=None),
        )
        mocker.patch("stock_robot.ai.agent.planner.Planner")
        mocker.patch("stock_robot.ai.agent.react.ReActExecutor")
        mocker.patch("stock_robot.ai.agent.chat.ChatResponder")
        mock_run = mocker.patch("stock_robot.cli._run_agent_query")
        result = runner.invoke(main, ["chat", "--ask", "什么是PE"])

        assert result.exit_code == 0
        assert "输入 /help" not in result.output
        mock_run.assert_called_once()

    def test_interactive_startup_distinguishes_chat_and_terminal_help(self, runner, mocker):
        mocker.patch("stock_robot.interfaces.api.bootstrap.build_agent_core",
                     return_value=SimpleNamespace(llm=None, registry=object(), model=None))
        planner = mocker.patch("stock_robot.ai.agent.planner.Planner").return_value
        executor = mocker.patch("stock_robot.ai.agent.react.ReActExecutor").return_value
        responder = mocker.patch("stock_robot.ai.agent.chat.ChatResponder").return_value
        mocker.patch("stock_robot.ai.agent.memory.Memory")
        result = runner.invoke(main, ["chat"], input="/help\n/exit\n")
        assert result.exit_code == 0, result.output
        assert "输入 /help 查看聊天命令" in result.output
        assert "终端命令帮助：stock-robot help" in result.output
        assert "可用快捷指令" in result.output
        planner.plan.assert_not_called()
        executor.run.assert_not_called()
        responder.reply.assert_not_called()

    def test_agent_conversation_preserves_history_and_prints_answers(self, runner, mocker, tmp_path):
        """通过真实 ReAct 工具循环验证两轮终端会话，避免只断言 Mock 调用。"""
        from langchain_core.messages import AIMessage

        from stock_robot.ai.agent.memory import Memory
        from stock_robot.ai.agent.tools import ToolRegistry
        from tests.ai.agent.fake_chat_model import FakeChatModel
        from tests.ai.agent.test_react import EchoTool

        model = FakeChatModel(responses=[
            AIMessage(content="", tool_calls=[
                {"name": "echo", "args": {"text": "第一轮资料"}, "id": "echo-1"}]),
            AIMessage(content="第一轮结果"),
            AIMessage(content="第二轮结果"),
        ])
        registry = ToolRegistry()
        registry.register(EchoTool())
        memory = Memory(facts_path=tmp_path / "facts.json")
        mocker.patch("stock_robot.ai.agent.memory.Memory", return_value=memory)
        mocker.patch("stock_robot.ai.agent.graph.DEFAULT_CHECKPOINT_DIR", tmp_path / "checkpoint.sqlite")
        mocker.patch("stock_robot.interfaces.api.bootstrap.build_agent_core", return_value=SimpleNamespace(
            llm=None, registry=registry, model=model))

        result = runner.invoke(main, ["chat", "--verbose"], input="查一下资料\n继续比较\n/exit\n")

        assert result.exit_code == 0, result.output
        assert "第一轮结果" in result.output and "第二轮结果" in result.output
        assert "调用工具：echo" in result.output
        assert "完成: " not in result.output
        assert [item["content"] for item in memory.messages if item["role"] == "user"] == [
            "查一下资料", "继续比较"]
        assert [item["content"] for item in memory.messages if item["role"] == "assistant"] == [
            "第一轮结果", "第二轮结果"]
        contents = [message.content for message in model.calls[-1]]
        assert contents.count("继续比较") == 1
        assert "第一轮结果" in contents

    def test_agent_failure_is_visible(self, runner, mocker, tmp_path):
        from stock_robot.ai.agent.tools import ToolRegistry

        mocker.patch("stock_robot.ai.agent.graph.DEFAULT_CHECKPOINT_DIR", tmp_path / "checkpoint.sqlite")
        mocker.patch("stock_robot.interfaces.api.bootstrap.build_agent_core", return_value=SimpleNamespace(
            llm=None, registry=ToolRegistry(), model=None))
        result = runner.invoke(main, ["chat", "--ask", "分析一下公司"])
        assert result.exit_code == 0, result.output
        assert "本次回复未完成" in result.output
        assert "完成: " not in result.output
