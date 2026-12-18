"""登录入口的进程内滑动窗口。"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable

_IP_WINDOW = 15 * 60
_IP_FAILURES = 5
_INSTANCE_WINDOW = 60
_INSTANCE_ATTEMPTS = 60


class LoginLimit:
    """每次校验先占位，再按结果结算，避免并发越过失败上限。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._attempts: deque[float] = deque()
        self._failures: dict[str, deque[float]] = {}
        self._pending: dict[str, int] = {}
        self._last_cleanup = clock()

    @staticmethod
    def _expire(entries: deque[float], cutoff: float) -> None:
        while entries and entries[0] <= cutoff:
            entries.popleft()

    def reserve(self, source: str) -> int:
        """返回建议等待秒数，零表示已取得一次校验额度。"""
        now = self._clock()
        self._expire(self._attempts, now - _INSTANCE_WINDOW)
        if now - self._last_cleanup >= _INSTANCE_WINDOW:
            for ip, entries in list(self._failures.items()):
                self._expire(entries, now - _IP_WINDOW)
                if not entries:
                    del self._failures[ip]
            self._last_cleanup = now
        failures = self._failures.get(source)
        if failures is not None:
            self._expire(failures, now - _IP_WINDOW)
        wait = 0.0
        if len(self._attempts) >= _INSTANCE_ATTEMPTS:
            wait = self._attempts[0] + _INSTANCE_WINDOW - now
        if failures and len(failures) >= _IP_FAILURES:
            wait = max(wait, failures[0] + _IP_WINDOW - now)
        # 尚未完成的校验也先占额度，防止并发请求在失败计数更新前一起通过。
        elif len(failures or ()) + self._pending.get(source, 0) >= _IP_FAILURES:
            wait = max(wait, 1)
        if wait > 0:
            return math.ceil(wait)
        self._attempts.append(now)
        self._pending[source] = self._pending.get(source, 0) + 1
        return 0

    def finish(self, source: str, *, success: bool | None) -> None:
        pending = self._pending[source] - 1
        if pending:
            self._pending[source] = pending
        else:
            del self._pending[source]
        if success is True:
            self._failures.pop(source, None)
        elif success is False:
            self._failures.setdefault(source, deque()).append(self._clock())
