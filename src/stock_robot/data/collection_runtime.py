"""统一取数契约下的执行工具；不管理数据缓存、重试或业务状态。"""
from __future__ import annotations

import copy
import logging
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from functools import wraps
from threading import Condition, Lock, local
from typing import Any, TypeVar
from urllib.parse import urlsplit

import requests

from stock_robot.data.cache.manager import CacheManager

logger = logging.getLogger(__name__)
API_VERSION = 1
T = TypeVar("T")
R = TypeVar("R")


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("采集总时间预算已耗尽")
    return remaining


class SourceRequests:
    """请求开始间隔和在途上限；等待也计入调用方预算。"""

    def __init__(self, interval: float, max_active: int = 8):
        if interval < 0 or max_active < 1:
            raise ValueError("请求间隔须非负，并发须大于零")
        self.interval = interval
        self.max_active = max_active
        self._condition = Condition()
        self._next_start = 0.0
        self._active = self._peak = self._requests = self._failures = 0
        self._wait_seconds = self._request_seconds = 0.0
        self._closed = False

    @contextmanager
    def request(self, deadline: float | None = None):
        # 在来源并发条件下申请请求槽位，将排队时间计入本次采集耗时。
        entered = time.monotonic()
        with self._condition:
            while True:
                if self._closed:
                    raise RuntimeError("采集执行器已关闭")
                remaining = _remaining(deadline)
                delay = max(0.0, self._next_start - time.monotonic())
                if self._active < self.max_active and delay == 0:
                    break
                pause = delay if self._active < self.max_active else remaining
                if remaining is not None:
                    pause = min(pause, remaining) if pause is not None else remaining
                self._condition.wait(pause)
            started = time.monotonic()
            self._next_start = started + self.interval
            self._active += 1
            self._requests += 1
            self._peak = max(self._peak, self._active)
            self._wait_seconds += started - entered
        try:
            yield
        except BaseException:
            with self._condition:
                self._failures += 1
            raise
        finally:
            with self._condition:
                self._active -= 1
                self._request_seconds += time.monotonic() - started
                self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def summary(self) -> dict[str, Any]:
        with self._condition:
            return {"requests": self._requests, "peak": self._peak, "failures": self._failures,
                        "active": self._active, "throttle_seconds": self._wait_seconds,
                        "request_seconds": self._request_seconds}


@dataclass
class _Scope:
    runtime: CollectionRuntime
    cache: CacheManager | None = None
    refresh: bool = False
    lock: Any = field(default_factory=Lock)
    memo: dict[Any, Future] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    reused: int = 0
    cache_hits: int = 0


_scope: ContextVar[_Scope | None] = ContextVar("collection_scope", default=None)
_deadline: ContextVar[float | None] = ContextVar("collection_deadline", default=None)


def current_runtime() -> CollectionRuntime | None:
    scope = _scope.get()
    return scope.runtime if scope is not None else None


@contextmanager
def collection_scope(*, refresh: bool = False):
    """让独立采集入口获得执行器，组合调用沿用上层作用域。"""
    if current_runtime() is not None:
        yield
    else:
        with CollectionRuntime() as runtime, runtime.scope(refresh=refresh):
            yield


def request_timeout(timeout: float) -> float:
    """把可终止进程等专用边界的超时限制到上层剩余预算。"""
    remaining = _remaining(_deadline.get())
    return min(timeout, remaining) if remaining is not None else timeout


def current_cache() -> CacheManager | None:
    scope = _scope.get()
    return scope.cache if scope is not None else None


def refresh_requested() -> bool:
    scope = _scope.get()
    return scope.refresh if scope is not None else False


def check_deadline() -> None:
    _remaining(_deadline.get())


def memoized(key: Any, loader: Callable[[], T]) -> T:
    """仅合并同一次分析的完整请求；失败不缓存，结果独立复制。"""
    scope = _scope.get()
    if scope is None:
        return loader()
    with scope.lock:
        future = scope.memo.get(key)
        owner = future is None
        if owner:
            future = Future()
            scope.memo[key] = future
        else:
            scope.reused += 1
    assert future is not None
    if owner:
        try:
            future.set_result(loader())
        except BaseException as exc:
            future.set_exception(exc)
            with scope.lock:
                scope.memo.pop(key, None)
            raise
    return copy.deepcopy(future.result())


def cache_hit() -> None:
    scope = _scope.get()
    if scope is not None:
        with scope.lock:
            scope.cache_hits += 1


@contextmanager
def source_request(source: str):
    """只在真正调用适配器时错峰，缓存读取不进入请求限流。"""
    runtime = current_runtime()
    if runtime is None:
        yield
    else:
        with runtime.source(source).request(_deadline.get()):
            yield


@contextmanager
def stage(name: str):
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed = time.monotonic() - started
        scope = _scope.get()
        if scope is not None:
            with scope.lock:
                scope.timings[name] = scope.timings.get(name, 0) + elapsed
        logger.info("采集阶段 stage=%s elapsed=%.3fs", name, elapsed)


def timed(name: str):
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            with stage(name):
                return fn(*args, **kwargs)
        return run
    return decorate


@contextmanager
def request_deadline(deadline: float | None):
    """让当前请求及其子任务共同遵守更早的截止时间。"""
    previous = _deadline.get()
    limit = min(previous, deadline) if previous is not None and deadline is not None else (previous or deadline)
    token = _deadline.set(limit)
    try:
        _remaining(limit)
        yield
    finally:
        _deadline.reset(token)


def _invoke(fn, deadline, args, kwargs):
    with request_deadline(deadline):
        return fn(*args, **kwargs)


class CollectionRuntime:
    """运行入口持有的有界采集池，线程内同步请求不向本池递归提交。"""

    def __init__(self, max_workers: int = 5, interval: float = .15):
        if max_workers < 1 or interval < 0:
            raise ValueError("工作线程须大于零，请求间隔须非负")
        self.max_workers, self.interval = max_workers, interval
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="collection")
        self._blocking_pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="collection-http")
        self._condition = Condition()
        self._local = local()
        self._pending: set[Future] = set()
        self._blocking_pending: set[Future] = set()
        self._sessions: list[requests.Session] = []
        self._sources: dict[str, SourceRequests] = {}
        self._active_requests = 0
        self._closed = False
        self._queue_seconds = 0.0
        self._timeouts = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        # 已超时的底层任务自行退出，完成回调负责最终清理。
        self.close(wait=False)

    def source(self, name: str) -> SourceRequests:
        with self._condition:
            if self._closed:
                raise RuntimeError("采集执行器已关闭")
            return self._sources.setdefault(name, SourceRequests(self.interval, self.max_workers))

    @contextmanager
    def scope(self, *, cache: CacheManager | None = None, refresh: bool = False):
        scope = _Scope(self, cache=cache, refresh=refresh)
        token = _scope.set(scope)
        try:
            with stage("total"):
                yield scope
        finally:
            _scope.reset(token)
            logger.info("分析耗时 timings=%s cache_hits=%d reused=%d execution=%s",
                        scope.timings, scope.cache_hits, scope.reused, self.summary())

    def submit(self, fn: Callable[..., T], *args: Any, deadline: float | None = None, **kwargs: Any) -> Future[T]:
        # 提交任务时保留调用方的采集上下文和计时信息。工作线程内的嵌套任务走就地执行路径，避免占满线程后互相等待。
        if getattr(self._local, "worker", False):
            raise RuntimeError("禁止在采集池工作线程中嵌套提交并等待同池任务")
        entered = time.monotonic()
        context = copy_context()

        def run():
            self._local.worker = True
            with self._condition:
                self._queue_seconds += time.monotonic() - entered
            _remaining(deadline)
            return context.run(_invoke, fn, deadline, args, kwargs)

        with self._condition:
            while len(self._pending) >= 2 * self.max_workers and not self._closed:
                self._condition.wait(_remaining(deadline))
            if self._closed:
                raise RuntimeError("采集执行器已关闭")
            _remaining(deadline)
            future = self._pool.submit(run)
            self._pending.add(future)
        future.add_done_callback(self._finished)
        return future

    def _finished(self, future: Future) -> None:
        with self._condition:
            self._pending.discard(future)
            self._blocking_pending.discard(future)
            self._condition.notify_all()
            self._close_idle_sessions()

    def call_bounded(self, fn: Callable[[], T], deadline: float) -> T:
        """复用独立 HTTP 等待池，替代逐次新建超时线程；迟到只返回响应。"""
        context = copy_context()
        with self._condition:
            while len(self._blocking_pending) >= 2 * self.max_workers and not self._closed:
                self._condition.wait(_remaining(deadline))
            if self._closed:
                raise RuntimeError("采集执行器已关闭")
            _remaining(deadline)
            future = self._blocking_pool.submit(context.run, _invoke, fn, deadline, (), {})
            self._blocking_pending.add(future)
        future.add_done_callback(self._finished)
        try:
            value = future.result(timeout=_remaining(deadline))
            _remaining(deadline)
            return value
        except TimeoutError:
            with self._condition:
                self._timeouts += 1
            raise
        finally:
            future.cancel()

    def map_completed(self, fn: Callable[[T], R], items: Iterable[T], *,
                      max_inflight: int | None = None, deadline: float | None = None) -> Iterator[R]:
        # 限制同时在途的采集任务数，按完成顺序产出结果，再继续消费输入。
        iterator = iter(items)
        count = max_inflight if max_inflight is not None else 2 * self.max_workers
        if count < 1:
            raise ValueError("在途任务数须大于零")
        pending: set[Future] = set()
        exhausted = False
        try:
            while pending or not exhausted:
                while not exhausted and len(pending) < count:
                    _remaining(deadline)
                    try:
                        item = next(iterator)
                    except StopIteration:
                        exhausted = True
                        break
                    pending.add(self.submit(fn, item, deadline=deadline))
                if pending:
                    done, _ = wait(pending, timeout=_remaining(deadline), return_when=FIRST_COMPLETED)
                    _remaining(deadline)
                    for future in done:
                        pending.remove(future)
                        yield future.result()
        except TimeoutError:
            with self._condition:
                self._timeouts += 1
            raise
        finally:
            for future in pending:
                future.cancel()

    def get(self, url: str, *, source: str | None = None, deadline: float | None = None,
            session_key: str = "public", transport: Callable[..., Any] | None = None,
            **kwargs: Any) -> requests.Response:
        return self._request("get", url, source=source, deadline=deadline, session_key=session_key,
                             transport=transport, **kwargs)

    def post(self, url: str, *, source: str | None = None, deadline: float | None = None,
             session_key: str = "public", transport: Callable[..., Any] | None = None,
             **kwargs: Any) -> requests.Response:
        return self._request("post", url, source=source, deadline=deadline, session_key=session_key,
                             transport=transport, **kwargs)

    def _request(self, method: str, url: str, *, source: str | None, deadline: float | None,
                 session_key: str, transport: Callable[..., Any] | None = None, **kwargs: Any) -> requests.Response:
        # 将单次请求纳入当前采集任务的截止时间，并按来源管理并发和连接复用。
        inherited = _deadline.get()
        if inherited is not None:
            deadline = inherited if deadline is None else min(inherited, deadline)
        if kwargs.get("stream"):
            raise ValueError("公共采集请求须完整读取响应，不支持流式响应")
        host = urlsplit(url).hostname or "unknown"
        name = source or ("eastmoney" if host.endswith(".eastmoney.com") else host)
        with self._condition:
            if self._closed:
                raise RuntimeError("采集执行器已关闭")
            gate = self._sources.setdefault(name, SourceRequests(self.interval, self.max_workers))
            self._active_requests += 1
        try:
            with gate.request(deadline):
                remaining = _remaining(deadline)
                timeout = kwargs.get("timeout")
                if timeout is None:
                    raise ValueError("采集请求必须显式设置超时")
                if remaining is not None:
                    kwargs["timeout"] = tuple(min(float(v), remaining) for v in timeout) if isinstance(timeout, tuple) else min(float(timeout), remaining)
                if transport is not None:
                    response = transport(url, **kwargs)
                    response.raise_for_status()
                    _remaining(deadline)
                    return response
                sessions = getattr(self._local, "sessions", None)
                if sessions is None:
                    sessions = self._local.sessions = {}
                if session_key not in sessions:
                    session = requests.Session()
                    sessions[session_key] = session
                    with self._condition:
                        self._sessions.append(session)
                session = sessions[session_key]
                try:
                    send = session.get if method == "get" else session.post
                    response = send(url, **kwargs)
                    response.raise_for_status()
                    _remaining(deadline)
                    return response
                finally:
                    # 公共行情请求不保留服务端 cookie，认证会话须使用独立键。
                    session.cookies.clear()
        except (TimeoutError, requests.Timeout):
            with self._condition:
                self._timeouts += 1
            raise
        finally:
            with self._condition:
                self._active_requests -= 1
                self._condition.notify_all()
                self._close_idle_sessions()

    def _close_idle_sessions(self) -> None:
        if self._closed and not self._pending and not self._blocking_pending and self._active_requests == 0:
            for session in self._sessions:
                session.close()
            self._sessions.clear()

    def close(self, *, wait: bool = True) -> None:
        with self._condition:
            self._closed = True
            for gate in self._sources.values():
                gate.close()
            self._condition.notify_all()
        self._pool.shutdown(wait=wait, cancel_futures=True)
        self._blocking_pool.shutdown(wait=wait, cancel_futures=True)
        with self._condition:
            while wait and self._active_requests:
                self._condition.wait()
            self._close_idle_sessions()

    def summary(self) -> dict[str, Any]:
        with self._condition:
            sources = {name: gate.summary() for name, gate in self._sources.items()}
            actual = {name: value for name, value in sources.items() if not name.startswith("adapter:")}
            return {"requests": sum(v["requests"] for v in actual.values()),
                        "failures": sum(v["failures"] for v in actual.values()),
                        "peak": max((v["peak"] for v in actual.values()), default=0),
                        "active": self._active_requests, "pending": len(self._pending),
                        "queue_seconds": self._queue_seconds, "timeout_events": self._timeouts,
                        "sources": sources, "version": API_VERSION}


def get(url: str, *, transport: Callable[..., Any] | None = None, **kwargs: Any) -> requests.Response:
    """适配器在分析作用域内复用连接，独立调用保持原请求边界。"""
    runtime = current_runtime()
    if runtime is None:
        return (transport or requests.get)(url, **kwargs)
    if transport is None:
        return runtime.get(url, **kwargs)
    return runtime.get(url, transport=transport, **kwargs)


def post(url: str, *, transport: Callable[..., Any] | None = None, **kwargs: Any) -> requests.Response:
    """传递只读查询的请求体，重试仍由调用方决定。"""
    runtime = current_runtime()
    if runtime is None:
        return (transport or requests.post)(url, **kwargs)
    if transport is None:
        return runtime.post(url, **kwargs)
    return runtime.post(url, transport=transport, **kwargs)
