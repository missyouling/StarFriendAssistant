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
    """Gate 22A-fix5：开放注册关闭（邀请注册模式）下，无邀请码注册仍被拒绝。"""
    from sfa_web import system_settings

    system_settings.update({"registration_enabled": False})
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


def test_fixed_code_backdoor_removed(env, monkeypatch, client, helpers):
    """Gate 14B：固定验证码后门（666666）已彻底移除，任何环境变量组合都不再生效。"""
    from sfa_web import codes, config

    monkeypatch.setenv("SFA_DEV_FIXED_CODE_EMAILS", "vip@example.com")
    monkeypatch.setenv("SFA_DEV_FIXED_CODE", "666666")
    config.configure()
    assert not hasattr(config.get(), "dev_fixed_code")
    assert not hasattr(codes, "_fixed_code_for")
    other = client.post("/api/v1/email-code", json={"email": "vip@example.com",
                                                    "purpose": "login"})
    assert other.status_code == 200
    try:
        codes.verify("vip@example.com", "login", "666666")
    except codes.CodeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("固定验证码 666666 不应再被接受")


def test_admin_login_channel_is_isolated_from_regular_login(client, helpers):
    """Gate 14B：管理员账号彻底隔离普通 /login 渠道（不再允许无密码登录/自动晋升）。"""
    response, _ = helpers.register(client, "boss@example.com")
    assert response.status_code == 303
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("boss@example.com",))
    client.post("/logout", follow_redirects=False)
    # 普通 /login 发送登录验证码被拒绝
    sent = client.post("/api/v1/email-code", json={"email": "boss@example.com", "purpose": "login"})
    assert sent.status_code == 403
    assert "管理员账号请通过 /admin 入口登录" in sent.text
    # 普通 /login 提交也被拒绝并提示走 /admin
    login = client.post("/login", data={"email": "boss@example.com", "code": "123456"},
                        follow_redirects=False)
    assert login.status_code == 400
    assert "管理员账号请通过 /admin 入口登录" in login.text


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
