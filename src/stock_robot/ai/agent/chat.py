"""ChatResponder — 闲聊的普通 AI 会话回复（LangChain 模型，无工具绑定）"""
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any

from stock_robot.ai.agent.memory import TURN_MESSAGE_LIMIT, Memory, MemoryMessage
from stock_robot.interfaces.api.message_content import (
    normalize_message_content,
    normalize_model_message,
)

logger = logging.getLogger(__name__)

MODEL_NOT_CONFIGURED_REPLY = "AI 对话未启用：请在配置中设置 llm.api_key"
LLM_ERROR_REPLY = "（AI 回复暂时不可用：{error}，请检查 API 配置）"

CHAT_SYSTEM_PROMPT = """你是一个友好、专业的股票投研助手。
当用户闲聊（问候、道谢、日常话题）时，自然地进行普通对话；
当用户提出投研相关问题时，简短回答并建议使用分析功能。"""


def _extract_text(content: Any) -> str:
    """从模型响应 content 提取用户可见文本

    LangChain AIMessage.content 两种形态：OpenAI 风格为 str 原样返回；
    Anthropic 风格为内容块列表（含 thinking 块），只拼接 type == "text"
    的块文本，thinking/signature 不展示给用户。
    """
    if not isinstance(content, (str, list, dict)):
        return ""
    if isinstance(content, list) and not all(isinstance(block, dict) for block in content):
        content = [block for block in content if isinstance(block, dict)]
    return normalize_message_content(content)["text"]


class ChatResponder:
    """普通会话回复 — 保持多轮上下文，失败降级为可诊断提示"""

    def __init__(self, model=None):
        self._model = model

    @staticmethod
    def _messages_for_reply(user_input: str, history: Sequence[MemoryMessage]) -> list[dict[str, str]]:
        messages = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}]
        for msg in history:
            if msg["role"] not in ("user", "assistant"):
                continue
            content = msg["content"]
            if msg["role"] == "assistant":
                content = normalize_message_content(content)["text"]
            messages.append({"role": msg["role"], "content": content})
        messages.append({"role": "user", "content": user_input})
        return messages

    async def stream_reply_content(
            self, user_input: str, memory: Memory, *, history: Sequence[MemoryMessage] | None = None,
            strict: bool = False,
    ) -> AsyncIterator[dict[str, str]]:
        """逐块产出普通会话正文，供 SSE 在模型生成期间即时转发。"""
        if self._model is None:
            if strict:
                raise RuntimeError(MODEL_NOT_CONFIGURED_REPLY)
            yield {"text": MODEL_NOT_CONFIGURED_REPLY}
            return
        emitted_text = False
        try:
            if history is None:
                history = memory.get_context_window(n=TURN_MESSAGE_LIMIT - 1)
            async for response in self._model.astream(
                    self._messages_for_reply(user_input, history)):
                content = normalize_model_message(response)
                if not content["text"] and not content.get("thinking"):
                    continue
                emitted_text = emitted_text or bool(content["text"])
                yield content
            if not emitted_text:
                if strict:
                    raise RuntimeError("模型未返回有效回复")
                yield {"text": LLM_ERROR_REPLY.format(error="模型未返回有效回复")}
        except Exception as e:
            logger.error("闲聊流式回复失败: %s", e)
            if strict:
                raise
            yield {"text": LLM_ERROR_REPLY.format(error=e)}

    async def reply_content(
        self, user_input: str, memory: Memory, *, history: Sequence[MemoryMessage] | None = None,
        strict: bool = False,
    ) -> dict[str, str]:
        """回复独立传入的本轮消息，history 只包含此前消息。"""
        if self._model is None:
            if strict:
                raise RuntimeError(MODEL_NOT_CONFIGURED_REPLY)
            return {"text": MODEL_NOT_CONFIGURED_REPLY}
        try:
            if history is None:
                history = memory.get_context_window(n=TURN_MESSAGE_LIMIT - 1)
            response = await self._model.ainvoke(
                self._messages_for_reply(user_input, history))
            content = normalize_model_message(response)
            if not content["text"]:
                if strict:
                    raise RuntimeError("模型未返回有效回复")
                return {"text": LLM_ERROR_REPLY.format(error="模型未返回有效回复")}
            return content
        except Exception as e:
            logger.error("闲聊回复失败: %s", e)
            if strict:
                raise
            return {"text": LLM_ERROR_REPLY.format(error=e)}

    async def reply(
        self, user_input: str, memory: Memory, *, history: Sequence[MemoryMessage] | None = None,
    ) -> str:
        return (await self.reply_content(user_input, memory, history=history))["text"]
