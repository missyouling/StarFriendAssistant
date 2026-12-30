"""机器接口、页面可达性与健康检查。"""
from __future__ import annotations


def test_login_page_and_guards(client):
    # Gate 13B：未登录访问根路径 / 统一 302 跳转到 /login
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 302 and root.headers["location"] == "/login"
    assert client.get("/login").status_code == 200
    assert client.get("/register").status_code == 200
    assert client.get("/disclaimer").status_code == 200
    assert client.get("/app/connect", follow_redirects=False).status_code == 303


def test_healthz_light(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["tunnel_mode"] == "plugin"
    assert body["mail_mode"] == "console"


def test_healthz_deep_loads_upstream_core(client):
    response = client.get("/healthz?deep=1")
    body = response.json()
    assert body["core"]["ok"] is True, body["core"]
    # 真实源码已移植到 sfa_web/farm_core/，模块名带前缀
    assert "sfa_web.farm_core.farm" in body["core"]["loaded"]
    # screen_awake / scheduling 也是真实移植模块（息屏保活与调度）
    assert "sfa_web.farm_core.screen_awake" in body["core"]["loaded"]
    assert "app" not in body["core"]["loaded"]


def test_healthz_deep_reports_tools(client):
    body = client.get("/healthz?deep=1").json()
    assert set(body["tools"]) == {"hdc", "tesseract", "rapidocr", "ocr"}
    assert "ready_for_task" in body
    assert isinstance(body["tools"]["hdc"]["ok"], bool)


def test_meta_reports_email_only_notifications(client):
    body = client.get("/api/v1/meta").json()
    assert body["notify_channels"] == ["email"]
    assert body["tunnel_mode"] == "plugin"
    assert body["mail_ready"] is True


def test_link_status_requires_credentials(client):
    assert client.get("/api/v1/link/status").status_code == 401
    assert client.post("/api/v1/link/ping").status_code == 401


def test_device_token_can_poll_status(client, helpers):
    helpers.register(client, "api@example.com")
    token = client.post("/api/v1/bind/claim",
                        json={"ticket": helpers.ticket("api@example.com")}).json()["device_token"]

    headers = {"Authorization": f"Bearer {token}"}
    status = client.get("/api/v1/link/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["device"] is not None

    ping = client.post("/api/v1/link/ping", headers=headers)
    assert ping.status_code == 200
    assert ping.json()["ok"] is True


def test_browser_session_can_poll_status(client, helpers):
    helpers.register(client, "browser@example.com")
    response = client.get("/api/v1/link/status")
    assert response.status_code == 200
    assert response.json()["state"] in {"online", "waiting"}


def test_email_code_requires_valid_email(client):
    response = client.post("/api/v1/email-code", json={"email": "bad", "purpose": "register"})
    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_no_caching_on_app_pages(client, helpers):
    helpers.register(client, "cache@example.com")
    response = client.get("/app/connect")
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("x-frame-options") == "DENY"