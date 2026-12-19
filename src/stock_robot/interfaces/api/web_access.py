"""在路由分发之前区分本地监听和远程管理监听。"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from urllib.parse import quote

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from stock_robot.interfaces.api.auth_store import (
    SESSION_SECONDS,
    USERNAME,
    AuthStore,
    valid_password_length,
)
from stock_robot.interfaces.api.login_limit import LoginLimit

logger = logging.getLogger(__name__)
_COOKIE = "__Host-stock-robot-session"
_HTTP_COOKIE = "stock-robot-http-session"
_STATIC = Path(__file__).with_name("static")
_PUBLIC = frozenset({"/login", "/css/login.css", "/css/app.css", "/js/login.js", "/logo.png"})
_READ_METHODS = frozenset({"GET", "HEAD"})
_AUTH_PREFIX = "/api/v1/auth/"
_NO_STORE = {"Cache-Control": "no-store"}


def normalize_ip(value: str) -> IPv4Address | IPv6Address:
    address = ip_address(value)
    if isinstance(address, IPv6Address):
        if address.scope_id:
            raise ValueError("IP 地址不能带作用域")
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
    return address


def _single_header(request: Request, key: str) -> str:
    values = request.headers.getlist(key)
    return values[0] if len(values) == 1 else ""


def _json_error(status: int, message: str, *, retry_after: int = 0) -> Response:
    headers = dict(_NO_STORE)
    if retry_after:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse({"detail": message}, status_code=status, headers=headers)


async def _credentials(request: Request, *fields: str) -> tuple[str, ...]:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 8192:
            raise ValueError("登录请求过大")
        data.extend(chunk)
    value = json.loads(data)
    if not isinstance(value, dict) or any(not isinstance(value.get(key), str) for key in fields):
        raise ValueError("请求格式无效")
    items = tuple(value[key] for key in fields)
    for item in items:
        item.encode("utf-8")  # 拒绝 JSON 中无法编码的代理码位。
    return items


@dataclass(frozen=True)
class WebSession:
    store: AuthStore
    token: str

    async def is_valid(self) -> bool:
        return await asyncio.to_thread(self.store.is_valid_session, self.token)


@dataclass(frozen=True)
class ProxyAccess:
    authority: str
    store: AuthStore
    tcp_peer: IPv4Address | IPv6Address | None = None
    tcp_port: int | None = None
    direct_http: bool = False

    @property
    def scheme(self) -> str:
        return "http" if self.direct_http else "https"

    @property
    def cookie(self) -> str:
        return _HTTP_COOKIE if self.direct_http else _COOKIE

    def source(self, request: Request) -> str | None:
        # 根据监听入口和配置的代理方式识别请求来源，认可来源后才交给远程处理。
        server = request.scope.get("server")
        port = server[1] if server is not None else None
        if self.direct_http:
            if port != self.tcp_port or request.client is None:
                return None
            if _single_header(request, "host").lower() != self.authority:
                return None
            try:
                return str(normalize_ip(request.client.host))
            except ValueError:
                return None
        if self.tcp_port is None:
            if port is not None:
                return None
        else:
            if port != self.tcp_port or request.client is None:
                return None
            try:
                if normalize_ip(request.client.host) != self.tcp_peer:
                    return None
            except ValueError:
                return None
        if (_single_header(request, "host").lower() != self.authority
                or _single_header(request, "x-forwarded-proto") != "https"):
            return None
        try:
            return str(normalize_ip(_single_header(request, "x-forwarded-for")))
        except ValueError:
            return None


class WebAccess:
    def __init__(self, app: ASGIApp, local_port: int, proxy: ProxyAccess | None = None) -> None:
        self.app = app
        self.local_port = local_port
        self.proxy = proxy
        self._limit = LoginLimit()
        self._password_slots = asyncio.Semaphore(1)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # 按 ASGI 请求类型与监听入口选择处理路径，分别处理本机和远程访问。
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope, receive)
        server = scope.get("server")
        local = server is not None and server[1] == self.local_port
        if local and self.proxy is not None and self.proxy.direct_http:
            try:
                local = bool(request.client and normalize_ip(request.client.host).is_loopback
                             and server and normalize_ip(server[0]).is_loopback
                             and _single_header(request, "host").lower() != self.proxy.authority)
            except ValueError:
                local = False
        if local:
            response = self._local_response(request)
        else:
            response = await self._remote_response(request)
        if response is not None:
            await response(scope, receive, send)
        elif getattr(request.state, "web_session", None) is not None:
            async def send_private(message: Message) -> None:
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
                await send(message)

            await self.app(scope, receive, send_private)
        else:
            await self.app(scope, receive, send)

    @staticmethod
    def _local_response(request: Request) -> Response | None:
        if request.url.path == "/login" or request.url.path.startswith(_AUTH_PREFIX):
            return _json_error(404, "此入口未启用远程登录")
        host = _single_header(request, "host")
        try:
            hostname = request.url.hostname
            loopback_host = hostname == "localhost" or bool(hostname and normalize_ip(hostname).is_loopback)
            loopback_client = request.client is not None and normalize_ip(request.client.host).is_loopback
        except ValueError:
            return _json_error(403, "仅允许本机访问")
        if not host or not loopback_host or not loopback_client:
            return _json_error(403, "仅允许本机访问")
        origin = request.headers.getlist("origin")
        if origin and origin != [f"http://{host}"]:
            return _json_error(403, "请求来源不匹配")
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            return _json_error(403, "请求来源不匹配")
        return None

    async def _remote_response(self, request: Request) -> Response | None:
        # 执行远程入口的来源、会话和写请求同源检查，通过后才将请求交给相应路由。
        proxy = self.proxy
        source = proxy.source(request) if proxy else None
        if proxy is None or source is None:
            return _json_error(403, "请通过配置的远程入口访问")
        request.scope["scheme"] = proxy.scheme
        request.state.remote_web = True
        # URL 在重设 scheme 后构造，避免应用生成内部 HTTP 重定向。
        path = request.url.path
        own_origin = _single_header(request, "origin") == f"{proxy.scheme}://{proxy.authority}"
        if path == f"{_AUTH_PREFIX}login" and request.method == "POST":
            if not own_origin:
                return _json_error(403, "请求来源不匹配")
            return await self._login(request, proxy.store, source)
        if path in _PUBLIC and request.method in _READ_METHODS:
            if path == "/login":
                return FileResponse(_STATIC / "login.html", headers=_NO_STORE)
            return None
        token = request.cookies.get(proxy.cookie, "")
        session = WebSession(proxy.store, token)
        if not token or len(token) != 43 or not await session.is_valid():
            if (request.method in _READ_METHODS and not path.startswith(("/api", "/health"))
                    and (path == "/" or request.headers.get("sec-fetch-mode") == "navigate"
                         or "text/html" in request.headers.get("accept", ""))):
                target = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(f"/login?next={quote(target, safe='')}", 303, headers=_NO_STORE)
            response = _json_error(401, "请先登录")
            response.headers["X-Stock-Robot-Login"] = "required"
            return response
        if request.method not in _READ_METHODS and not own_origin:
            return _json_error(403, "请求来源不匹配")
        request.state.web_session = session
        if path.startswith(_AUTH_PREFIX):
            return await self._manage_session(request, session, source)
        return None

    @staticmethod
    def _session_response(result: tuple[str, float], payload: dict[str, str], *, secure: bool = True) -> Response:
        response = JSONResponse(payload, headers=_NO_STORE)
        response.set_cookie(_COOKIE if secure else _HTTP_COOKIE, result[0], max_age=SESSION_SECONDS, secure=secure,
                            httponly=True, samesite="lax", path="/")
        return response

    async def _login(self, request: Request, store: AuthStore, source: str) -> Response:
        try:
            username, password = await _credentials(request, "username", "password")
        except (ValueError, TypeError):
            return _json_error(400, "登录请求格式无效")
        wait = self._limit.reserve(source)
        if wait:
            return _json_error(429, "登录尝试过多，请稍后重试", retry_after=wait)
        success = None
        try:
            async with self._password_slots:
                result = await asyncio.to_thread(store.login, username, password)
            success = result is not None
        finally:
            self._limit.finish(source, success=success)
        if result is None:
            return _json_error(401, "账号或密码不正确")
        return self._session_response(result, {"username": USERNAME}, secure=request.scope["scheme"] == "https")

    async def _manage_session(self, request: Request, session: WebSession, source: str) -> Response:
        # 从已校验的会话处理状态查询、退出和改密，并及时更新会话状态。
        path = request.url.path.removeprefix(_AUTH_PREFIX)
        if path == "session" and request.method == "GET":
            return JSONResponse({"username": USERNAME}, headers=_NO_STORE)
        if path == "logout" and request.method == "POST":
            await asyncio.to_thread(session.store.logout, session.token)
            response = Response(status_code=204, headers=_NO_STORE)
            secure = request.scope["scheme"] == "https"
            response.delete_cookie(_COOKIE if secure else _HTTP_COOKIE, secure=secure, httponly=True, samesite="lax")
            return response
        if path != "password" or request.method != "POST":
            return _json_error(404, "接口不存在")
        try:
            current, new, repeated = await _credentials(request, "current_password", "new_password", "repeat_password")
            if new != repeated:
                return _json_error(400, "两次输入的密码不一致")
            if current == new or not valid_password_length(new):
                return _json_error(400, "新密码须为 16～128 个字符，并与当前密码不同")
            if self._password_slots.locked():
                return _json_error(429, "密码校验繁忙，请稍后重试", retry_after=1)
            async with self._password_slots:
                result = await asyncio.to_thread(session.store.change_password, session.token, current, new)
        except (ValueError, TypeError):
            return _json_error(400, "修改密码请求格式无效")
        if result is None:
            return _json_error(403, "当前密码不正确或登录已过期")
        logger.info("账号 %s 从 %s 更新了 Web 密码", USERNAME, source)
        return self._session_response(result, {"message": "密码已更新"}, secure=request.scope["scheme"] == "https")
