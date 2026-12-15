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


@pytest.mark.parametrize("path", ["/app/config", "/app/download", "/app/connect"])
def test_console_pages_require_session(client, path):
    assert client.get(path, follow_redirects=False).status_code == 303