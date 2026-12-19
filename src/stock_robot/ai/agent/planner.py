"""Planner — 会话分类，投研交给 agent，闲聊交给 chat。"""
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from stock_robot.ai.agent.memory import Memory, MemoryMessage

logger = logging.getLogger(__name__)


@dataclass
class ConversationRoute:
    """分类结果，不包含固定执行步骤。"""
    goal: str
    mode: Literal["agent", "chat"] = "agent"
    context_summary: str = ""


SIMPLE_QUERY_PREFIXES = [
    "什么是", "最近", "最新", "当前", "现在", "今天",
    "怎么", "如何", "为什么", "解释",
]

# 纯客套短语（快路径：整条消息由这些短语拼接而成才判定为闲聊；
# 宁可漏判多花一次 LLM 调用，不可误判吞掉业务请求）
CHAT_PHRASES = {
    "谢谢", "谢谢你", "感谢", "辛苦了", "好的", "明白了", "了解",
    "你好", "您好", "嗨", "哈喽", "hello", "hi", "hey",
    "再见", "拜拜", "bye",
    "你是谁", "你能做什么", "你会什么", "介绍一下你自己",
}

_CHAT_PHRASE_PATTERN = re.compile(
    "(?:" + "|".join(re.escape(p) for p in sorted(CHAT_PHRASES, key=len, reverse=True)) + ")+"
)
_PUNCTUATION = "，。！？,．.!?~～、… \t\n"

PLANNER_SYSTEM_PROMPT = """你是一个股票投研会话分类器。根据当前问题和历史判断会话类型。

## 规则
1. 所有投资研究问题（结构化分析、探索式/对比、简单查询）→ agent；
   仅当与投资研究完全无关（问候、道谢、闲聊、非金融话题）→ chat。
2. 不生成执行步骤；工具选择与多步执行由 agent 自主完成。

## 可用能力概览
{capabilities}

## 输出格式
严格输出 JSON，不要包含其他文字:
```json
{{
  "goal": "用户目标的简洁概括",
  "mode": "agent|chat"
}}
```
""".strip()


class Planner:
    """会话分类器，保留 plan 方法名供调用方迁移。"""

    def __init__(self, llm=None, registry=None, memory=None):
        self._llm = llm
        self._registry = registry
        self._memory = memory or Memory()

    def plan(self, user_input: str, *, history: Sequence[MemoryMessage] | None = None) -> ConversationRoute:
        """根据用户输入和历史选择会话类型。"""
        context = self._memory.get_context_window(n=10) if history is None else history
        facts = self._memory.facts

        # 硬编码纯客套快路径 —— 闲聊直接 chat 模式，零成本
        if self._is_chat_message(user_input):
            return ConversationRoute(goal=user_input.strip(), mode="chat",
                        context_summary="闲聊，普通会话")

        # 硬编码前缀拦截 —— 简单查询免 LLM 规划，直接 agent 自主执行（产出正文）
        if self._is_simple_query(user_input):
            return ConversationRoute(goal=user_input.strip(), mode="agent",
                        context_summary="简单查询，agent 自主执行")

        # 构建上下文摘要
        context_summary = ""
        if facts:
            fact_lines = [f"  {k}: {v}" for k, v in facts.items()]
            if fact_lines:
                context_summary = "用户偏好:\n" + "\n".join(fact_lines)

        # LLM 规划
        if self._llm is None:
            return self._fallback_plan(user_input, context_summary)

        try:
            system_prompt = self._build_system_prompt()
            prompt = self._build_plan_prompt(user_input, context)
            response = self._llm.generate(prompt, system=system_prompt)

            plan = self._parse_response(response, user_input)
            plan.context_summary = context_summary
            return plan
        except Exception as e:  # noqa: BLE001 — 分类模型调用失败，仍交给 agent 处理
            logger.warning("会话分类失败，交给 agent 处理: %s", e)
            return self._fallback_plan(user_input, context_summary)

    def _is_chat_message(self, text: str) -> bool:
        """纯客套快路径：整条消息去掉标点后完全由客套短语拼接而成"""
        stripped = text.strip()
        if len(stripped) > 10:
            return False
        if any(ch.isdigit() for ch in stripped):
            return False
        cleaned = "".join(ch for ch in stripped.lower() if ch not in _PUNCTUATION)
        if not cleaned:
            return False
        return _CHAT_PHRASE_PATTERN.fullmatch(cleaned) is not None

    def _is_simple_query(self, text: str) -> bool:
        """硬编码前缀拦截：匹配前缀 → 直接单步"""
        text_stripped = text.strip()
        if len(text_stripped) > 50:
            return False
        return any(text_stripped.startswith(prefix) for prefix in SIMPLE_QUERY_PREFIXES)

    def _build_system_prompt(self) -> str:
        if self._registry is None:
            capabilities = "无可用工具"
        else:
            capabilities = json.dumps(
                self._registry.list_all_summary(), ensure_ascii=False
            )
        return PLANNER_SYSTEM_PROMPT.format(capabilities=capabilities)

    def _build_plan_prompt(self, user_input: str,
                           context: Sequence[MemoryMessage]) -> str:
        parts = []
        if context:
            recent = context[-4:]
            parts.append("## 最近对话")
            for msg in recent:
                parts.append(f"[{msg['role']}]: {msg['content']}")
        parts.append(f"\n## 当前任务\n{user_input}")
        return "\n".join(parts)

    def _parse_response(self, response: str, fallback_goal: str) -> ConversationRoute:
        # 把模型返回的规划文本还原成受支持的路由模式，解析失败时交还给调用方的默认路由。
        response = response.strip()
        if "```" in response:
            lines = response.split("\n")
            json_lines = []
            in_block = False
            for line in lines:
                if line.strip().startswith("```"):
                    in_block = not in_block
                    continue
                if in_block:
                    json_lines.append(line)
            if json_lines:
                response = "\n".join(json_lines)

        try:
            data = json.loads(response)
        except json.JSONDecodeError:
            return self._fallback_plan(fallback_goal, "")

        if not isinstance(data, dict):
            return self._fallback_plan(fallback_goal, "")
        mode = data.get("mode", "agent")
        if mode == "chat":
            return ConversationRoute(goal=data.get("goal", fallback_goal),                         mode="chat")
        if mode == "agent":
            return ConversationRoute(goal=data.get("goal", fallback_goal),                         mode="agent")

        # 旧模型仍可能返回 plan 或步骤；不再启动旧执行链。
        return self._fallback_plan(fallback_goal, "")

    def _fallback_plan(self, goal: str, context_summary: str) -> ConversationRoute:
        """降级方案：agent 自主循环兜底（模型自主决定工具调用并产出正文）"""
        return ConversationRoute(
            goal=goal,
                        mode="agent",
            context_summary=context_summary,
        )
