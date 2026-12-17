"""反代/隧道适配与注册边界：这些是上线后真实暴露过的问题，逐条锁死。"""
from __future__ import annotations

import pytest
from sfa_web import db, security
from starlette.requests import Request


def _request(peer: str, headers: dict[str, str]) -> Request:
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "server": ("127.0.0.1", 8100),
        "client": (peer, 4321),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    })


def test_client_ip_prefers_cf_header_from_loopback(env):
    request = _request("127.0.0.1", {"CF-Connecting-IP": "203.0.113.9",
                                     "X-Forwarded-For": "203.0.113.9"})
    assert security.client_ip(request) == "203.0.113.9"


def test_client_ip_ignores_cf_header_from_public_peer(env):
    request = _request("198.51.100.7", {"CF-Connecting-IP": "203.0.113.9"})
    assert security.client_ip(request) == "198.51.100.7"


def test_client_ip_falls_back_to_peer(env):
    request = _request("127.0.0.1", {})
    assert security.client_ip(request) == "127.0.0.1"


def _strict_plugin(monkeypatch):
    from sfa_web import config

    monkeypatch.setenv("SFA_PLUGIN_ALLOW_ANY", "0")
    config.configure()


def test_plugin_rejects_cloudflare_proxy_headers(client, monkeypatch):
    """cloudflared 与 sfa-web 同机，光看来源 IP 会被绕过，必须看代理头。"""
    _strict_plugin(monkeypatch)
    body = {"op": "Login", "content": {"user": "u1", "metas": {"secret": "x"}}}
    for header in ("CF-Connecting-IP", "CF-Ray", "X-Forwarded-For", "X-Forwarded-Host"):
        response = client.post("/plugin/frps/auth", json=body, headers={header: "anything"})
        assert response.status_code == 404, header


def test_plugin_rejects_public_host_header(client, monkeypatch):
    _strict_plugin(monkeypatch)
    body = {"op": "Login", "content": {}}
    response = client.post("/plugin/frps/auth", json=body,
                           headers={"Host": "sky.mozuiapp.com"})
    assert response.status_code == 404


def test_plugin_accepts_plain_loopback_host(client):
    response = client.post("/plugin/frps/auth", json={"op": "Ping", "content": {}},
                           headers={"Host": "127.0.0.1:8100"})
    assert response.status_code == 200


def test_register_requires_invite(client, helpers):
    code = helpers.code(client, "noinvite@example.com")
    response = client.post("/register",
                           data={"email": "noinvite@example.com", "code": code, "agree": "on"},
                           follow_redirects=False)
    assert response.status_code == 400
    assert "邀请码" in response.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'noinvite@example.com'") is None


def test_register_requires_email_code(client, helpers):
    invite = helpers.invite()
    response = client.post("/register",
                           data={"email": "nocode@example.com", "invite": invite, "agree": "on"},
                           follow_redirects=False)
    assert response.status_code == 400
    assert "验证码" in response.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'nocode@example.com'") is None


def test_login_does_not_need_invite(client, helpers):
    helpers.register(client, "loginonly@example.com")
    client.post("/logout", follow_redirects=False)
    code = helpers.code(client, "loginonly@example.com", "login")
    response = client.post("/login", data={"email": "loginonly@example.com", "code": code},
                           follow_redirects=False)
    assert response.status_code == 303


def test_login_rejects_unregistered_email(client, helpers):
    code = helpers.code(client, "ghost@example.com", "login")
    response = client.post("/login", data={"email": "ghost@example.com", "code": code},
                           follow_redirects=False)
    assert response.status_code == 400
    assert "尚未注册" in response.text


def test_sse_stream_headers_are_cloudflare_friendly():
    """SSE 头与心跳直接决定能否扛住 Cloudflare 100 秒空闲断连。"""
    from sfa_web.routes import v1

    assert "no-cache" in v1.SSE_HEADERS["Cache-Control"]
    assert v1.SSE_HEADERS["X-Accel-Buffering"] == "no"
    assert 0 < v1.HEARTBEAT_SECONDS <= 30


@pytest.mark.parametrize("path", ["/app/recognition", "/app/logs", "/app/download", "/app/connect"])
def test_console_pages_require_session(client, path):
    assert client.get(path, follow_redirects=False).status_code == 303


def test_origin_ok_behind_tunnel_with_https_forwarded(env, monkeypatch):
    """cloudflared 走 ::1 时 uvicorn 可能拿不到 https，校验不能因此失败。"""
    from sfa_web import config

    monkeypatch.setenv("SFA_PUBLIC_URL", "https://sky.mozuiapp.com")
    config.configure()
    request = _request("::1", {
        "Origin": "https://sky.mozuiapp.com",
        "Host": "sky.mozuiapp.com",
        "X-Forwarded-Proto": "https",
    })
    assert security.origin_ok(request) is True


def test_origin_ok_rejects_foreign_host(env, monkeypatch):
    from sfa_web import config

    monkeypatch.setenv("SFA_ENFORCE_ORIGIN", "1")

    monkeypatch.setenv("SFA_PUBLIC_URL", "https://sky.mozuiapp.com")
    monkeypatch.setenv("SFA_ALLOWED_ORIGINS", "")
    config.configure()
    request = _request("::1", {"Origin": "https://evil.example", "Host": "sky.mozuiapp.com"})
    assert security.origin_ok(request) is False


def test_origin_ok_honours_extra_allowlist(env, monkeypatch):
    from sfa_web import config

    monkeypatch.setenv("SFA_ENFORCE_ORIGIN", "1")

    monkeypatch.setenv("SFA_PUBLIC_URL", "https://sky.mozuiapp.com")
    monkeypatch.setenv("SFA_ALLOWED_ORIGINS", "http://129.225.138.42:8100")
    config.configure()
    request = _request("::1", {"Origin": "http://129.225.138.42:8100",
                               "Host": "sky.mozuiapp.com"})
    assert security.origin_ok(request) is True


def test_fixed_code_only_for_listed_emails(env, monkeypatch, client, helpers):
    from sfa_web import config

    monkeypatch.setenv("SFA_DEV_FIXED_CODE_EMAILS", "vip@example.com")
    monkeypatch.setenv("SFA_DEV_FIXED_CODE", "666666")
    config.configure()

    other = client.post("/api/v1/email-code", json={"email": "plain@example.com",
                                                    "purpose": "login"})
    assert other.status_code == 200

    from sfa_web import codes

    codes.verify("vip@example.com", "login", "666666")  # 固定码直接放行（不抛异常）
    try:
        codes.verify("plain@example.com", "login", "666666")
    except codes.CodeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("未列入白名单的邮箱不应接受固定码")


def test_admin_email_is_promoted_on_login(client, helpers, monkeypatch):
    response, _ = helpers.register(client, "boss@example.com")
    assert response.status_code == 303
    from sfa_web import config

    monkeypatch.setenv("SFA_ADMIN_EMAILS", "boss@example.com")
    config.configure()
    client.post("/logout", follow_redirects=False)
    code = helpers.code(client, "boss@example.com", "login")
    login = client.post("/login", data={"email": "boss@example.com", "code": code},
                        follow_redirects=False)
    assert login.status_code == 303
    assert db.q1("SELECT role FROM users WHERE email = 'boss@example.com'")["role"] == "admin"


def test_origin_null_falls_back_to_sec_fetch_site(env, monkeypatch):
    """Chrome 可能发 `Origin: null`，此时以浏览器自己的 Sec-Fetch-Site 为准。"""
    from sfa_web import config

    monkeypatch.setenv("SFA_ENFORCE_ORIGIN", "1")
    monkeypatch.setenv("SFA_PUBLIC_URL", "https://sky.mozuiapp.com")
    config.configure()

    same_origin = _request("::1", {"Origin": "null", "Host": "sky.mozuiapp.com",
                                   "Sec-Fetch-Site": "same-origin"})
    assert security.origin_ok(same_origin) is True

    no_hint = _request("::1", {"Origin": "null", "Host": "sky.mozuiapp.com"})
    assert security.origin_ok(no_hint) is False

    foreign = _request("::1", {"Origin": "https://evil.example",
                               "Host": "sky.mozuiapp.com",
                               "Sec-Fetch-Site": "same-origin"})
    assert security.origin_ok(foreign) is False
