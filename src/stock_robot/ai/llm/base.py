import hashlib
import logging
import time
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import urlsplit

from stock_robot.ai.llm.transport import request_deadline

logger = logging.getLogger(__name__)


class LLMBackend(ABC):
    """LLM 后端抽象接口 — 所有模型适配器需实现此接口"""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """模型名称"""
        ...

    @abstractmethod
    def generate(self, prompt: str, **kwargs) -> str:
        """生成回复"""
        ...

    def cache_identity(self) -> dict[str, Any] | None:
        """未声明完整配置的后端不使用持久标注缓存。"""
        return None

    def _cache_identity(self, protocol: str, endpoint: str, **parameters: Any) -> dict[str, Any] | None:
        address = urlsplit(endpoint)
        if (address.scheme not in {"http", "https"} or not address.netloc
                or address.username or address.password or address.query or address.fragment):
            return None
        return {"protocol": protocol, "endpoint": hashlib.sha256(endpoint.encode()).hexdigest(), "model": self.model_name,
                "parameters": parameters}

    def _call_with_retry(self, fn, retry_times: int = 2, base_delay: float = 1.0,
                         deadline: float | None = None):
        """调用 fn，失败时指数退避重试；重试耗尽后抛出最后一次异常"""
        retry_times = max(0, retry_times)  # 钳制负数，保证至少执行一次且断言不失效
        last_exc: Exception | None = None
        for attempt in range(retry_times + 1):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("模型生成总时间预算已耗尽")
            try:
                token = request_deadline.set(deadline)
                try:
                    result = fn()
                finally:
                    request_deadline.reset(token)
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("模型生成总时间预算已耗尽")
                return result
            except Exception as e:
                last_exc = e
                if attempt < retry_times:
                    delay = base_delay * (2 ** attempt)
                    if deadline is not None and time.monotonic() + delay >= deadline:
                        raise TimeoutError("模型生成总时间预算不足以重试") from e
                    logger.warning("LLM 调用失败（第 %d/%d 次），%.0fs 后重试: %s",
                                   attempt + 1, retry_times, delay, e)
                    time.sleep(delay)
        assert last_exc is not None
        raise last_exc
