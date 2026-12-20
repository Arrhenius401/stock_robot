"""Agent Memory — 对话记忆与事实持久化"""
import json
import threading
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from stock_robot.ai.agent.tools import model_tool_message
from stock_robot.core.paths import project_state_dir, runtime_path


class MemoryMessage(TypedDict):
    """内存中的消息；持久化消息额外保留数据库 ID。"""

    role: str
    content: str
    message_id: NotRequired[int]


TURN_MESSAGE_LIMIT = 10


class Memory:
    """Agent 记忆 —— 会话消息与持久化 facts"""

    def __init__(self, max_messages: int = 30, facts_path: Path | None = None,
                 session_id: str | None = None, message_store=None):
        self._max_messages = max_messages
        self._state_lock = threading.RLock()
        self._active = True
        self.messages: list[MemoryMessage] = []
        self.facts: dict[str, Any] = {}
        self.session_id = session_id
        self._message_store = message_store
        if facts_path is None:
            facts_path = runtime_path(project_state_dir(), "agent_facts.json")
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
