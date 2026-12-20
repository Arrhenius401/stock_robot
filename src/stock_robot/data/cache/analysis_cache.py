"""在现有缓存中保存通过业务校验的值，不管理来源重试或结果状态。"""
import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar

from stock_robot.data.cache.manager import CacheEntry, CacheManager
from stock_robot.data.collection_runtime import cache_hit, check_deadline

logger = logging.getLogger(__name__)
T = TypeVar("T")
_observations: ContextVar[list[dict[str, Any]] | None] = ContextVar("cache_observations", default=None)


@dataclass(frozen=True)
class CachedResult(Generic[T]):
    value: T
    collected_at: float
    cache_status: Literal["live", "cache"]


@contextmanager
def capture_cache_observations():
    records: list[dict[str, Any]] = []
    token = _observations.set(records)
    try:
        yield records
    finally:
        _observations.reset(token)


def observe_statement(result: CachedResult, symbol: str, statement: str, *, source: str = "东方财富美股F10") -> None:
    records = _observations.get()
    if records is not None:
        records.append({"source": source, "symbol": symbol, "report": statement,
                        "collected_at": result.collected_at, "cache_status": result.cache_status})

def observe_statement_failure(
    symbol: str, statement: str, reason: str, *, source: str = "东方财富美股F10",
) -> None:
    records = _observations.get()
    if records is not None:
        records.append({"source": source, "symbol": symbol, "report": statement,
                        "status": "failed", "error": reason})


def _saved(entry: CacheEntry | None, identity: dict[str, Any], validate: Callable[[Any], bool]) -> dict | None:
    if entry is not None:
        try:
            saved = json.loads(entry.value)
            if (isinstance(saved, dict) and saved.get("identity") == identity
                    and saved.get("version") == 1 and validate(saved.get("value"))):
                return saved
        except (ValueError, TypeError, KeyError):
            logger.warning("成功缓存内容损坏，重新取得")
    return None


def cache_key(identity: dict[str, Any]) -> str:
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def cached_value(cache: CacheManager | None, kind: str, symbol: str,
                 identity: dict[str, Any], ttl: int, loader: Callable[[], T],
                 validate: Callable[[Any], bool], *, refresh: bool = False) -> T:
    return cached_result(cache, kind, symbol, identity, ttl, loader, validate, refresh=refresh).value


def cached_result(cache: CacheManager | None, kind: str, symbol: str,
                  identity: dict[str, Any], ttl: int, loader: Callable[[], T],
                  validate: Callable[[Any], bool], *, refresh: bool = False,
                  order_key: Callable[[Any], str] | None = None) -> CachedResult[T]:
    # 先按采集身份查找已验证的成功结果。重新采集后仅在结果满足校验且时限未过时写回。
    key = cache_key(identity)
    baseline = None
    if cache is not None:
        try:
            baseline = cache.get_entry(kind, symbol, key)
        except (sqlite3.Error, OSError):
            logger.warning("成功缓存读取失败，重新取得 kind=%s symbol=%s", kind, symbol)
    if cache is not None and not refresh:
        try:
            entry = baseline
            if entry is not None and 0 <= time.time() - entry.created_at < ttl and entry.ttl_seconds == ttl:
                saved = _saved(entry, identity, validate)
                if saved is not None:
                    cache_hit()
                    logger.info("成功缓存命中 kind=%s symbol=%s", kind, symbol)
                    return CachedResult(saved["value"], entry.created_at, "cache")
                logger.warning("成功缓存未通过内容校验 kind=%s symbol=%s", kind, symbol)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            logger.warning("成功缓存读取失败，重新取得 kind=%s symbol=%s", kind, symbol)
    logger.info("成功缓存未命中 kind=%s symbol=%s refresh=%s", kind, symbol, refresh)
    value = loader()
    check_deadline()
    collected_at = time.time()
    if cache is not None and validate(value):
        try:
            payload = json.dumps({"version": 1, "identity": identity, "value": value},
                                 ensure_ascii=False, allow_nan=False)
            for _ in range(3):
                entry = cache.get_entry(kind, symbol, key)
                saved = _saved(entry, identity, validate)
                if saved is not None:
                    previous = order_key(saved["value"]) if order_key is not None else ""
                    incoming = order_key(value) if order_key is not None else ""
                    if incoming < previous:
                        raise RegressedSourceError("本次来源报表期早于已保存成功事实")
                    # 同期并发已有成功发布时保留它；不依赖墙钟精度或时钟先后。
                    if incoming == previous and entry != baseline:
                        logger.info("保留同期并发成功缓存 kind=%s symbol=%s", kind, symbol)
                        break
                if cache.put_if_current(kind, symbol, key, entry, payload, collected_at, ttl):
                    break
            else:
                logger.warning("并发发布持续变化，跳过本次缓存写入 kind=%s symbol=%s", kind, symbol)
        except RegressedSourceError:
            raise
        except (sqlite3.Error, OSError, ValueError, TypeError):
            logger.warning("成功缓存保存失败，仍采用本次有效结果 kind=%s symbol=%s", kind, symbol)
    return CachedResult(value, collected_at, "live")


class RegressedSourceError(ValueError):
    """来源返回已知倒退的报表，不把它发布成当前成功事实。"""
