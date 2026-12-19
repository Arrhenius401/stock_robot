"""用一份 ASGI 应用承载本机端口和可选的远程管理入口。"""

from __future__ import annotations

import errno
import logging
import os
import socket
import stat
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from sqlite3 import Error as SQLiteError
from urllib.parse import urlsplit

from filelock import FileLock, Timeout

from stock_robot.interfaces.api.auth_store import AuthStore
from stock_robot.interfaces.api.web_access import ProxyAccess, normalize_ip

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RemoteWebConfig:
    authority: str
    unix_socket: Path | None = None
    tcp_host: str = ""
    tcp_port: int | None = None
    proxy_peer: IPv4Address | IPv6Address | None = None
    direct_http: bool = False

    @classmethod
    def from_environment(cls, env: Mapping[str, str], local_port: int) -> RemoteWebConfig | None:
        # 把环境变量解析为远程监听方案，区分直连 HTTP、Unix 套接字和受信代理转发。
        public = env.get("STOCK_ROBOT_WEB_ORIGIN", "").strip()
        path = env.get("STOCK_ROBOT_WEB_SOCKET", "").strip()
        tcp = env.get("STOCK_ROBOT_WEB_BIND", "").strip()
        forwarder = env.get("STOCK_ROBOT_WEB_PROXY_IP", "").strip()
        direct = env.get("STOCK_ROBOT_WEB_HTTP", "").strip()
        if direct not in {"", "0", "1"}:
            raise ValueError("STOCK_ROBOT_WEB_HTTP 只能为 0 或 1")
        direct_http = direct == "1"
        if not (public or tcp or path or forwarder or direct_http):
            return None
        origin = urlsplit(public)
        if (origin.scheme != ("http" if direct_http else "https") or not origin.hostname or origin.username is not None
                or origin.password is not None or origin.path not in {"", "/"} or origin.query
                or origin.fragment or any(char.isspace() or char in "\\%" for char in origin.netloc)):
            raise ValueError("STOCK_ROBOT_WEB_ORIGIN 须与远程模式匹配，不含路径或凭据")
        port = origin.port  # urlsplit 延迟验证端口。
        if port == 0 or origin.netloc.endswith(":"):
            raise ValueError("STOCK_ROBOT_WEB_ORIGIN 端口无效")
        hostname = f"[{origin.hostname}]" if ":" in origin.hostname else origin.hostname
        authority = f"{hostname}:{port}" if port and port != (80 if direct_http else 443) else hostname
        if direct_http:
            if path or tcp or forwarder:
                raise ValueError("HTTP 直连不能同时配置代理套接字、绑定地址或代理 IP")
            return cls(authority, direct_http=True)
        if path and not tcp and not forwarder:
            socket_path = Path(path)
            if os.name == "nt" or not socket_path.is_absolute():
                raise ValueError("Unix 套接字需要 Unix 系统上的绝对文件路径")
            return cls(authority, unix_socket=socket_path)
        if not tcp or path or not forwarder:
            raise ValueError("请选择 Unix 套接字，或配置 TCP 地址和可信代理 IP")
        endpoint = urlsplit(f"//{tcp}")
        if (not endpoint.hostname or not endpoint.port or endpoint.port == local_port
                or endpoint.path or endpoint.query or endpoint.fragment or endpoint.username is not None):
            raise ValueError("STOCK_ROBOT_WEB_BIND 须使用不同于本机入口端口的 IP:端口")
        address = normalize_ip(endpoint.hostname)
        peer = normalize_ip(forwarder)
        if (not (address.is_loopback or address.is_private or address.is_unspecified)
                or peer.is_unspecified or peer.is_multicast or not peer.is_private
                or address.version != peer.version or address.is_loopback != peer.is_loopback
                and not address.is_unspecified):
            raise ValueError("远程 TCP 入口及可信代理须使用相应的回环或私有网络地址")
        return cls(authority, tcp_host=str(address), tcp_port=endpoint.port, proxy_peer=peer)


def local_loopback(host: str) -> str:
    if host.lower() == "localhost":
        return "127.0.0.1"
    try:
        if normalize_ip(host).is_loopback:
            return str(normalize_ip(host))
    except ValueError:
        logger.debug("本机监听地址不是 IP 字面量：%r", host)
    raise ValueError("本机入口须监听回环地址。请将 --host 或 api.host 改为 127.0.0.1，远程访问另行配置 HTTPS 入口")


def _tcp_socket(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


@contextmanager
def _unix_socket(path: Path) -> Iterator[socket.socket]:
    # 先核对套接字目录和平台支持，再在持锁状态下准备 Unix 监听入口。
    parent = path.parent
    if parent.resolve(strict=True) != parent or parent.stat().st_mode & stat.S_IWOTH:
        raise ValueError("Unix 套接字须位于非符号链接、非全员可写的专用目录")
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        raise ValueError("当前系统不支持 Unix 套接字")
    lock_path = path.with_name(f"{path.name}.lock")
    if lock_path.is_symlink():
        raise ValueError("Unix 套接字锁文件不能是符号链接")
    with FileLock(str(lock_path), timeout=0), socket.socket(family, socket.SOCK_STREAM) as sock:
        if os.path.lexists(path):
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise ValueError("Unix 套接字路径已被其他文件占用")
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                    raise ValueError("Unix 套接字路径仍在使用")
            path.unlink()
        sock.bind(str(path))
        node = path.lstat()
        try:
            path.chmod(0o660)
            yield sock
        finally:
            if os.path.lexists(path) and os.path.samestat(node, path.lstat()):
                path.unlink()


@contextmanager
def listeners(host: str, port: int, state_dir: Path, env: Mapping[str, str]) -> Iterator[
    tuple[list[socket.socket], int, ProxyAccess | None]
]:
    # 准备 Uvicorn 可用的本机和远程监听器，由上下文管理器统一回收套接字。
    # HTTP 直连复用配置端口；先准备认证，成功后才打开公网监听。
    if env.get("STOCK_ROBOT_WEB_HTTP", "").strip() == "1":
        try:
            remote = RemoteWebConfig.from_environment(env, port)
            assert remote is not None
            store = AuthStore(state_dir)
            store.prepare()
        except (OSError, ValueError, SQLiteError, Timeout, subprocess.SubprocessError) as error:
            logger.error("远程 Web 入口已停用，请检查部署配置和状态目录：%s", error)
            with _tcp_socket(host, port) as local:
                yield [local], local.getsockname()[1], None
            return
        with _tcp_socket("::" if ":" in host else "0.0.0.0", port) as shared:
            actual_port = shared.getsockname()[1]
            proxy = ProxyAccess(remote.authority, store, tcp_port=actual_port, direct_http=True)
            logger.warning("HTTP 远程入口已启用：http://%s；连接未加密，密码、会话凭据和业务内容可能被窃听或篡改", remote.authority)
            yield [shared], actual_port, proxy
        return
    with ExitStack() as stack:
        local = stack.enter_context(_tcp_socket(host, port))
        actual_port = local.getsockname()[1]
        try:
            remote = RemoteWebConfig.from_environment(env, actual_port)
            if remote is not None:
                with ExitStack() as candidate:
                    store = AuthStore(state_dir)
                    if remote.unix_socket is not None:
                        proxy_socket = candidate.enter_context(_unix_socket(remote.unix_socket))
                    else:
                        assert remote.tcp_port is not None
                        proxy_socket = candidate.enter_context(_tcp_socket(remote.tcp_host, remote.tcp_port))
                    store.prepare()
                    proxy = ProxyAccess(remote.authority, store, remote.proxy_peer, remote.tcp_port)
                    stack.enter_context(candidate.pop_all())
                    logger.info("远程 Web 入口已配置：https://%s", remote.authority)
                    sockets = [local, proxy_socket]
                yield_remote = (sockets, actual_port, proxy)
            else:
                yield_remote = ([local], actual_port, None)
        except (OSError, ValueError, SQLiteError, Timeout, subprocess.SubprocessError) as error:
            logger.error("远程 Web 入口已停用，请检查部署配置和状态目录：%s", error)
            yield_remote = ([local], actual_port, None)
        yield yield_remote
