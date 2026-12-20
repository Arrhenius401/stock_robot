"""会话轮次快照：内容持久化与流式转发共用同一份汇总。"""
import logging
import sqlite3

from stock_robot.ai.agent.memory import Memory
from stock_robot.interfaces.api.sessions import RunStatus, SessionManager

logger = logging.getLogger(__name__)


class ChatRun:
    def __init__(self, manager: SessionManager, record: dict, memory: Memory):
        self.manager = manager
        self.record = record
        self.memory = memory
        self.content = ""
        self.thinking = ""
        self.terminal = False

    def event(self, event: dict) -> None:
        if self.terminal:
            return
        kind = event.get("type")
        if kind == "text_delta":
            self.content += event.get("content", "")
        elif kind == "thinking":
            self.thinking += event.get("content", "")
        elif kind == "text":
            # 最终事件携带完整内容，覆盖先前累积的片段，避免正文重复。
            self.content = event.get("content", self.content)
            self.thinking = event.get("thinking", self.thinking)
        else:
            return
        self.manager.update_run(self.record, self.memory, content=self.content, thinking=self.thinking)

    def finish(self, status: RunStatus, error: str = "", assistant_message_id: int | None = None) -> None:
        if self.terminal:
            return
        self.manager.update_run(
            self.record, self.memory, content=self.content, thinking=self.thinking,
            status=status, error=error, assistant_message_id=assistant_message_id)
        self.terminal = True

    def fail(self, error: str, status: RunStatus = "failed") -> None:
        """保存失败不能阻止 HTTP/SSE 发送错误与关闭信号。"""
        try:
            self.finish(status, error)
        except (sqlite3.Error, OSError) as exc:
            self.terminal = True
            logger.error("轮次失败状态未能保存，保留原未完成记录: %s", exc)
