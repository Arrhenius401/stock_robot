"""Agent Memory — 对话记忆、计划历史、事实持久化"""
import json
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

from agent.tools import model_tool_message
from utils.paths import project_state_dir


class MemoryMessage(TypedDict):
    """内存中的消息；持久化消息额外保留数据库 ID。"""

    role: str
    content: str
    message_id: NotRequired[int]


TURN_MESSAGE_LIMIT = 10


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class TaskStep:
    id: str                           # 如 "step-1"
    description: str                  # 如 "筛选新能源龙头股"
    tool_name: str | None = None      # 计划阶段可为空，执行时由 Executor 匹配填充
    tool_args: dict | None = None
    depends_on: list[str] = field(default_factory=list)
    status: TaskStatus = TaskStatus.PENDING


@dataclass
class Plan:
    goal: str                          # 原始用户意图
    steps: list[TaskStep]
    context_summary: str = ""          # 从 Memory 提取的相关历史摘要
    mode: Literal["plan", "agent", "chat"] = "plan"  # plan=拆计划执行；agent=自主循环；chat=普通会话

    def get_pending_steps(self) -> list[TaskStep]:
        """返回当前可执行的步骤（依赖已满足且状态为 pending）"""
        done_or_skipped = {
            s.id for s in self.steps
            if s.status in (TaskStatus.DONE, TaskStatus.SKIPPED)
        }
        ready = []
        for s in self.steps:
            if s.status != TaskStatus.PENDING:
                continue
            if all(dep in done_or_skipped for dep in s.depends_on):
                ready.append(s)
        return ready

    def mark_dependents_skipped(self, failed_step_id: str) -> None:
        """将依赖失败步骤的所有步骤标记为 skipped"""
        for s in self.steps:
            if s.status != TaskStatus.PENDING:
                continue
            if failed_step_id in s.depends_on:
                s.status = TaskStatus.SKIPPED
                # 递归标记间接依赖
                self.mark_dependents_skipped(s.id)

    def all_done(self) -> bool:
        """所有步骤是否已终态（done/skipped/failed）"""
        return all(
            s.status in (TaskStatus.DONE, TaskStatus.SKIPPED, TaskStatus.FAILED)
            for s in self.steps
        )


class Memory:
    """Agent 记忆 —— 三层存储：会话消息 / 计划历史 / 持久化 facts"""

    def __init__(self, max_messages: int = 30, facts_path: Path | None = None,
                 session_id: str | None = None, message_store=None):
        self._max_messages = max_messages
        self._state_lock = threading.RLock()
        self._active = True
        self.messages: list[MemoryMessage] = []
        self.plan_history: list[Plan] = []
        self.facts: dict[str, Any] = {}
        self.session_id = session_id
        self._message_store = message_store
        if facts_path is None:
            facts_path = project_state_dir() / "agent_facts.json"
        self._facts_path = Path(facts_path)
        self._load_facts()

    def add_message(self, role: str, content: str) -> int | None:
        with self._state_lock:
            if not self._active:
                return None
            message: MemoryMessage = {"role": role, "content": content}
            self.messages.append(message)
            if len(self.messages) > self._max_messages:
                self.messages = self.messages[-self._max_messages:]
            if self._message_store is not None and self.session_id:
                message_id = self._message_store.append_message(
                    self.session_id, role, content)
                message["message_id"] = message_id
                return message_id
            return None

    def invalidate(self) -> None:
        """停用旧执行持有的 Memory，阻止 clear/delete 后迟到写入。"""
        with self._state_lock:
            self._active = False

    def begin_user_turn(self, content: str) -> list[MemoryMessage]:
        """保存本轮消息，并返回写入前的历史副本。"""
        with self._state_lock:
            limit = min(TURN_MESSAGE_LIMIT, self._max_messages) - 1
            history = self.get_context_window(limit) if limit > 0 else []
            self.add_message("user", content)
            return history

    def discard_tool_messages(self, message_ids: set[int]) -> None:
        """从上下文移除失败工具轮次写入的消息。"""
        with self._state_lock:
            self.messages = [
                message for message in self.messages
                if message["role"] != "tool" or message.get("message_id") not in message_ids
            ]

    @property
    def active(self) -> bool:
        """返回当前 Memory 是否仍允许持久化本轮执行结果。"""
        with self._state_lock:
            return self._active

    def add_plan(self, plan: Plan) -> None:
        self.plan_history.append(plan)

    def get_last_plan(self) -> Plan | None:
        return self.plan_history[-1] if self.plan_history else None

    def get_context_window(self, n: int = 20) -> list[MemoryMessage]:
        """返回最近 N 轮对话，供 Planner 使用"""
        with self._state_lock:
            window = [message.copy() for message in self.messages[-n:]] if n > 0 else []
        return [{**message, "content": model_tool_message(message["content"])}
                if message["role"] == "tool" else message for message in window]

    def set_fact(self, key: str, value: Any) -> None:
        self.facts[key] = value
        self._persist_facts()

    def get_fact(self, key: str) -> Any | None:
        return self.facts.get(key)

    def clear_session(self) -> None:
        """清空会话上下文，保留 facts"""
        with self._state_lock:
            self.messages = []
            self.plan_history = []

    def _load_facts(self) -> None:
        if self._facts_path.exists():
            try:
                self.facts = json.loads(self._facts_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.facts = {}

    def _persist_facts(self) -> None:
        self._facts_path.parent.mkdir(parents=True, exist_ok=True)
        self._facts_path.write_text(
            json.dumps(self.facts, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
