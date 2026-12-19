"""保存在实例目录中的 Web 账号与会话。"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from filelock import FileLock

from stock_robot.core.paths import runtime_path

USERNAME = "stock-robot"
SESSION_SECONDS = 8 * 60 * 60
_MIN_PASSWORD_LENGTH = 16
_MAX_PASSWORD_LENGTH = 128

logger = logging.getLogger(__name__)


def valid_password_length(password: str) -> bool:
    return _MIN_PASSWORD_LENGTH <= len(password) <= _MAX_PASSWORD_LENGTH


def _password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1,
                          maxmem=192 * 1024**2, dklen=32)


def _session_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _private_windows_file(path: Path) -> None:
    """空文件先移除继承权限，再写入凭据。"""
    who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                         capture_output=True, check=True, timeout=10)
    sid = re.search(rb'"(S-1-[0-9-]+)"', who.stdout)
    if sid is None:
        raise OSError("无法识别运行账号的 Windows SID")
    subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                    f"*{sid[1].decode('ascii')}:(F)"],
                   capture_output=True, check=True, timeout=10)


def _write_private_file(path: Path, content: bytes) -> None:
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".auth-")
    temp_path = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as target:
            if os.name == "nt":
                _private_windows_file(temp_path)
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


class AuthStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = runtime_path(state_dir, "web-auth.db")
        self.startup_log = runtime_path(state_dir, "startup.log")
        self._setup_lock = FileLock(str(self.path) + ".lock", timeout=10)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            yield connection

    def prepare(self, *, initialize: bool = True) -> None:
        """首次启动创建账号，重启只读取已有密码记录。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._setup_lock:
            if not self.path.exists():
                _write_private_file(self.path, b"")
            with self._connect() as connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS credential (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    salt BLOB NOT NULL, digest BLOB NOT NULL, initial INTEGER NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS web_session (
                    digest BLOB PRIMARY KEY, created_at REAL NOT NULL, expires_at REAL NOT NULL
                )""")
                row = connection.execute("SELECT initial FROM credential WHERE id = 1").fetchone()
                if row is not None:
                    if row[0] and self.startup_log.is_file():
                        logger.info("首次登录账号和密码见 %s", self.startup_log)
                    elif row[0]:
                        logger.warning("找不到初始密码文件 %s。可在实例目录运行 stock-robot admin set-password 重置。",
                                       self.startup_log)
                    elif not row[0]:
                        self._clear_startup_log()
                    return
                if not initialize:
                    return
                password = secrets.token_urlsafe(24)
                salt = secrets.token_bytes(16)
                digest = _password_hash(password, salt)
                content = f"用户名: {USERNAME}\n初始密码: {password}\n"
                self.startup_log.parent.mkdir(parents=True, exist_ok=True)
                _write_private_file(self.startup_log, content.encode())
                connection.execute("INSERT INTO credential VALUES (1, ?, ?, 1)", (salt, digest))
            logger.info("首次登录账号和密码见 %s", self.startup_log)

    def _clear_startup_log(self) -> None:
        try:
            self.startup_log.unlink(missing_ok=True)
        except OSError:
            logger.warning("旧密码已失效，请手动删除初始化文件 %s", self.startup_log)

    @staticmethod
    def _new_session(connection: sqlite3.Connection) -> tuple[str, float]:
        token = secrets.token_urlsafe(32)
        now = time.time()
        end = now + SESSION_SECONDS
        connection.execute("DELETE FROM web_session WHERE expires_at <= ?", (now,))
        connection.execute("INSERT INTO web_session VALUES (?, ?, ?)",
                           (_session_digest(token), now, end))
        return token, end

    def _credential_matches(self, password: str) -> bytes | None:
        if not valid_password_length(password):
            return None
        with self._connect() as connection:
            row = connection.execute("SELECT salt, digest FROM credential WHERE id = 1").fetchone()
        if row is None or not hmac.compare_digest(_password_hash(password, row[0]), row[1]):
            return None
        return row[1]

    def login(self, username: str, password: str) -> tuple[str, float] | None:
        digest = self._credential_matches(password)
        if username != USERNAME or digest is None:
            return None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # 密码校验在写事务外完成，发放会话前再确认凭据没有被并发更换。
            if not connection.execute("SELECT 1 FROM credential WHERE digest = ?", (digest,)).fetchone():
                return None
            return self._new_session(connection)

    def is_valid_session(self, token: str) -> bool:
        with self._connect() as connection:
            return connection.execute("SELECT 1 FROM web_session WHERE digest = ? AND expires_at > ?",
                                      (_session_digest(token), time.time())).fetchone() is not None

    def logout(self, token: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM web_session WHERE digest = ?", (_session_digest(token),))

    def change_password(self, token: str, current: str, new: str) -> tuple[str, float] | None:
        # 校验当前密码后在事务内确认会话并写入新凭据，避免并发改密产生不一致状态。
        if not valid_password_length(new) or current == new:
            raise ValueError("新密码须为 16～128 个字符，并与当前密码不同")
        digest = self._credential_matches(current)
        if digest is None:
            return None
        salt = secrets.token_bytes(16)
        new_digest = _password_hash(new, salt)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._setup_lock:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if not connection.execute("SELECT 1 FROM web_session WHERE digest = ? AND expires_at > ?",
                                          (_session_digest(token), time.time())).fetchone():
                    return None
                if not connection.execute("UPDATE credential SET salt = ?, digest = ?, initial = 0 WHERE digest = ?",
                                          (salt, new_digest, digest)).rowcount:
                    return None
                # 改密与撤销旧会话一起提交，并仅给本次改密请求签发新会话。
                connection.execute("DELETE FROM web_session")
                session = self._new_session(connection)
            self._clear_startup_log()
            return session

    def reset_password(self, password: str) -> None:
        if not valid_password_length(password):
            raise ValueError("密码须为 16～128 个字符")
        self.prepare(initialize=False)
        salt = secrets.token_bytes(16)
        digest = _password_hash(password, salt)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._setup_lock:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("INSERT OR REPLACE INTO credential VALUES (1, ?, ?, 0)", (salt, digest))
                connection.execute("DELETE FROM web_session")
            self._clear_startup_log()
