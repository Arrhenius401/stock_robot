"""H2 入口隔离、账号恢复和登录限速。"""

import logging
from ipaddress import ip_address

from fastapi.testclient import TestClient

from stock_robot.interfaces.api.app import create_app
from stock_robot.interfaces.api.auth_store import USERNAME, AuthStore
from stock_robot.interfaces.api.login_limit import LoginLimit
from stock_robot.interfaces.api.web_access import ProxyAccess, WebAccess
from stock_robot.interfaces.api.web_listeners import RemoteWebConfig, listeners

_LOCAL = "http://127.0.0.1:18080"
_PUBLIC = "https://example.test:18443"
_HEADERS = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "192.0.2.10", "Origin": _PUBLIC}


def test_web_login_boundaries_and_password_recovery(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    auth = AuthStore(tmp_path)
    with caplog.at_level(logging.INFO):
        auth.prepare()
    initial = auth.startup_log.read_text(encoding="utf-8").splitlines()[1].split(": ", 1)[1]
    assert initial not in caplog.text
    auth.prepare()
    assert initial in auth.startup_log.read_text(encoding="utf-8")
    app = WebAccess(create_app(), 18080, ProxyAccess("example.test:18443", auth, ip_address("127.0.0.1"), 18443))
    local = TestClient(app, base_url=_LOCAL, client=("127.0.0.1", 12345))
    remote = TestClient(app, base_url=_PUBLIC, headers=_HEADERS, client=("127.0.0.1", 12345))
    other = TestClient(app, base_url=_PUBLIC, headers=_HEADERS, client=("127.0.0.1", 12346))
    untrusted = TestClient(app, base_url=_PUBLIC, headers=_HEADERS, client=("192.0.2.20", 12345))

    assert local.get("/health").json()["status"] == "ok"
    assert local.get("/api/v1/config").status_code == 200
    assert local.get("/api/v1/auth/session").status_code == 404
    assert local.get("/health", headers={"Origin": _PUBLIC}).status_code == 403
    assert untrusted.get("/login").status_code == 403
    assert remote.get("/login").status_code == 200
    assert remote.get("/css/login.css").status_code == 200
    assert remote.get("/", follow_redirects=False).headers["location"] == "/login?next=%2F"
    for path in ("/health", "/api/v1/reports", "/api/v1/reports/example/download", "/api/v1/config", "/api/v1/logs"):
        assert remote.get(path).status_code == 401
    assert remote.post("/api/v1/chat/stream", headers={"Origin": ""}, json={"message": "测试"}).status_code == 401

    def login(client, password):
        return client.post("/api/v1/auth/login", json={"username": USERNAME, "password": password})

    response = login(remote, initial)
    assert response.is_success
    cookies = response.headers["Set-Cookie"]
    assert all(part in cookies for part in ("__Host-", "HttpOnly", "Secure", "SameSite=lax", "Max-Age=28800"))
    assert login(other, initial).is_success
    assert remote.get("/").status_code == 200
    config = remote.get("/api/v1/config")
    assert config.json()["remote_web"] is True
    assert config.headers["Cache-Control"] == "private, no-store"
    assert remote.get("/api/v1/config/file").status_code == 403
    assert remote.get("/api/v1/config/credentials/llm.api_key").status_code == 403
    assert remote.post("/api/v1/maintenance/sweep").status_code == 403
    assert remote.post("/api/v1/auth/logout", headers={"Origin": "https://evil.test"}).status_code == 403
    new = "sample-new-password-123"
    assert remote.post("/api/v1/auth/password", json={
        "current_password": initial, "new_password": new, "repeat_password": new,
    }).status_code == 200
    assert not auth.startup_log.exists()
    assert other.get("/api/v1/auth/session").status_code == 401
    assert remote.get("/api/v1/auth/session").status_code == 200
    assert login(other, initial).status_code == 401
    assert login(other, new).is_success
    assert remote.post("/api/v1/auth/logout").status_code == 204
    assert other.get("/api/v1/auth/session").status_code == 200
    AuthStore(tmp_path).reset_password("terminal-reset-password-123")
    assert other.get("/api/v1/auth/session").status_code == 401


def test_login_http_returns_retry_after_and_rejects_cross_origin(tmp_path):
    auth = AuthStore(tmp_path)
    auth.prepare()
    remote = TestClient(WebAccess(create_app(), 18080,
                                  ProxyAccess("example.test:18443", auth, ip_address("127.0.0.1"), 18443)),
                        base_url=_PUBLIC, headers=_HEADERS, client=("127.0.0.1", 12345))
    credentials = {"username": USERNAME, "password": "wrong-password-demo"}
    assert remote.post("/api/v1/auth/login", json=credentials, headers={"Origin": ""}).status_code == 403
    for _ in range(5):
        assert remote.post("/api/v1/auth/login", json=credentials).status_code == 401
    response = remote.post("/api/v1/auth/login", json=credentials)
    assert response.status_code == 429
    assert 895 <= int(response.headers["Retry-After"]) <= 900


def test_login_limit_sliding_windows_and_concurrent_reservations():
    now = [0.0]
    limit = LoginLimit(lambda: now[0])
    for _ in range(5):
        assert limit.reserve("one") == 0
    assert limit.reserve("one") == 1
    for _ in range(5):
        limit.finish("one", success=False)
    assert limit.reserve("one") == 900
    for i in range(55):
        assert limit.reserve(str(i)) == 0
        limit.finish(str(i), success=True)
    assert limit.reserve("another") == 60
    now[0] = 60
    assert limit.reserve("another") == 0
    assert limit.reserve("one") == 840
    now[0] = 900
    assert limit.reserve("one") == 0
    limit.finish("one", success=True)
    assert limit.reserve("one") == 0


def test_invalid_remote_setup_preserves_loopback_listener(tmp_path, caplog):
    with listeners("127.0.0.1", 0, tmp_path, {"STOCK_ROBOT_WEB_ORIGIN": "http://example.test"}) as (sockets, port, proxy):
        assert len(sockets) == 1 and port != 0 and proxy is None
    assert not (tmp_path / "startup.log").exists()
    assert "远程 Web 入口已停用" in caplog.text
    assert RemoteWebConfig.from_environment({}, 25618) is None


def test_direct_http_login_and_loopback_isolation(tmp_path, monkeypatch):
    """HTTP Cookie 须被浏览器接受，伪造本机 Host 或代理头不能绕过认证。"""
    monkeypatch.chdir(tmp_path)
    auth = AuthStore(tmp_path)
    auth.prepare()
    password = auth.startup_log.read_text(encoding="utf-8").splitlines()[1].split(": ", 1)[1]
    public = "http://192.0.2.10:25618"
    app = WebAccess(create_app(), 25618, ProxyAccess("192.0.2.10:25618", auth, tcp_port=25618, direct_http=True))
    remote = TestClient(app, base_url=public, headers={"Origin": public}, client=("192.0.2.20", 12000))
    local = TestClient(app, base_url="http://127.0.0.1:25618", client=("127.0.0.1", 12001))
    assert local.get("/health").status_code == 200
    assert local.get("/api/v1/auth/session").status_code == 404
    assert remote.get("/login").status_code == 200
    assert remote.get("/health").status_code == 401
    assert remote.get("/health", headers={"Host": "127.0.0.1:25618"}).status_code == 403
    assert remote.get("/health", headers={"X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "https"}).status_code == 401
    credentials = {"username": USERNAME, "password": password}
    assert remote.post("/api/v1/auth/login", json=credentials, headers={"Origin": "https://192.0.2.10:25618"}).status_code == 403
    response = remote.post("/api/v1/auth/login", json=credentials)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert "stock-robot-http-session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Secure" not in cookie and "__Host-" not in cookie
    assert remote.get("/health").status_code == 200
    assert remote.get("/api/v1/config/file").status_code == 403
    assert remote.post("/api/v1/auth/password", json={
        "current_password": password, "new_password": "changed-http-password-123", "repeat_password": "changed-http-password-123",
    }).status_code == 200
    assert remote.get("/api/v1/auth/session").status_code == 200
    assert remote.post("/api/v1/auth/logout").status_code == 204
    assert remote.get("/health").status_code == 401


def test_direct_http_listener_requires_explicit_valid_setup(tmp_path, caplog):
    env = {"STOCK_ROBOT_WEB_HTTP": "1", "STOCK_ROBOT_WEB_ORIGIN": "http://192.0.2.10:25618"}
    with listeners("127.0.0.1", 0, tmp_path, env) as (sockets, port, access):
        assert len(sockets) == 1 and sockets[0].getsockname()[0] == "0.0.0.0"
        assert access is not None and access.direct_http and access.tcp_port == port
    assert "连接未加密" in caplog.text
    with listeners("127.0.0.1", 0, tmp_path, env | {"STOCK_ROBOT_WEB_ORIGIN": "https://example.test"}) as (sockets, _, access):
        assert sockets[0].getsockname()[0] == "127.0.0.1" and access is None
    with listeners("127.0.0.1", 0, tmp_path, {"STOCK_ROBOT_WEB_ORIGIN": "http://192.0.2.10:25618"}) as (sockets, _, access):
        assert sockets[0].getsockname()[0] == "127.0.0.1" and access is None
