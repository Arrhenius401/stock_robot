"""适配器内部的窄范围历史序列选择，不管理缓存或网络重试。"""
import logging
from collections.abc import Callable, Iterable
from typing import TypeVar

logger = logging.getLogger(__name__)
T = TypeVar("T")


class HistoricalOnlyError(ValueError):
    """请求成功但只有旧行情，不能把这一类切源原因写成网络失败。"""


def select_history(
    sources: Iterable[tuple[str, Callable[[], list[T]]]],
    on_error: Callable[[str, Exception], None],
    minimum: int = 60,
    *,
    validate: Callable[[list[T]], bool] | None = None,
    current: Callable[[list[T]], bool] | None = None,
) -> list[T]:
    """先比时效，再比覆盖。仅当没有近期序列时才返回过期整段，供历史参考。"""
    best: list[T] = []
    historical: list[T] = []
    for label, fetch in sources:
        try:
            rows = fetch()
            if rows and validate is not None and not validate(rows):
                raise ValueError("行情截止日期早于已知成功历史，不能作为本次有效数据")
            if rows and current is not None and not current(rows):
                if len(rows) >= len(historical):
                    historical = rows
                on_error(label, HistoricalOnlyError("行情已过期，继续尝试其他来源"))
                continue
        except Exception as error:  # noqa: BLE001 — 第三方来源隔离，保留诊断后切换
            logger.warning("%s获取失败: %s", label, error)
            on_error(label, error)
            continue
        if len(rows) >= minimum:
            return rows
        if len(rows) >= len(best):
            best = rows
        logger.warning("%s仅返回 %s 条合法行情（不足 %s）", label, len(rows), minimum)
        if not rows:
            on_error(label, ValueError("没有合法行情"))
    return best or historical
