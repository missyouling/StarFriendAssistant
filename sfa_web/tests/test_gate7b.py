"""Gate 7B：Web ↔ App 平等双向实时同步 + frps 独立鉴权 + 单设备顶号。

覆盖：
  1. 字段级局部合并 + LWW（Web/App 平等，旧 revision 不 409；不同字段保留、同字段后者胜）；
  2. 事件总线：config 写入广播 {type, module, revision, value, source, origin_client_id}；
  3. SSE `/api/v1/events/stream`：鉴权、收到 config 事件；
  4. 长轮询 `/api/v1/events/poll`：since_rev 落后立即返回 changed=true；
     since_rev 等于当前挂起后被写入毫秒级唤醒；超时 changed=false；
  5. 防回声：事件带 origin_client_id；客户端静态断言忽略自身；
  6. frps 独立鉴权：Login 用 tunnel_token（或旧 secret）、IP 连续失败限流、
     NewProxy 只允许 tcp + 本账号端口；/internal/frp-auth 路径可用；
  7. 重置隧道凭证 /api/v1/link/reset-token + 每日频控；
  8. 单设备顶号：新扫码吊销旧设备并标 KICKED_OUT，旧 token 401 且 code=KICKED_OUT；
  9. 鸿蒙源码静态校验：长轮询受 AppLifecycle 控制、KICKED_OUT 弹窗、client_id、上报 metadatas。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from sfa_web import config_store, db, events, security

ROOT = Path(__file__).resolve().parents[2]


def _bind(client, helpers, email: str) -> dict:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert payload["ok"] is True, payload
    return payload


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _new_user(email: str) -> int:
    return int(db.ex("INSERT INTO users(email, created_at) VALUES (?, ?)", (email, db.now())))


# ---------------------------------------------------------------- 1) 字段级合并 + LWW
def test_field_merge_keeps_other_fields_and_lww_same_field(client, helpers):
    token = _bind(client, helpers, "lww1@example.com")["device_token"]
    h = _bearer(token)
    # Web 改 crop；App 改 click_interval_ms（不同字段，均应保留）
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "黄色向日葵", "minutes": 1}, "expected_revision": 0,
                     "source": "web", "client_id": "web-1"})
    app = client.put("/api/v1/config/farm", headers=h,
                     json={"value": {"click_interval_ms": 300}, "expected_revision": 0,
                           "source": "app", "client_id": "app-1"})
    assert app.status_code == 200
    value = app.json()["config"]["value"]
    assert value["crop"] == "黄色向日葵" and value["minutes"] == 1
    assert value["click_interval_ms"] == 300
    assert app.json()["config"]["revision"] == 2
    # 同一字段：后写者胜（Web 再改 crop）
    web = client.put("/api/v1/config/farm", headers=h,
                     json={"value": {"crop": "彩色向日葵"}, "expected_revision": 1,
                           "source": "web", "client_id": "web-1"})
    assert web.json()["config"]["value"]["crop"] == "彩色向日葵"
    assert web.json()["config"]["value"]["click_interval_ms"] == 300
    assert web.json()["config"]["updated_by"] == "web"


def test_updated_by_and_origin_client_id_recorded(client, helpers):
    token = _bind(client, helpers, "lww2@example.com")["device_token"]
    h = _bearer(token)
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "黄色向日葵"}, "source": "app", "client_id": "cid-app-9"})
    device = db.q1("SELECT id FROM devices ORDER BY id DESC LIMIT 1")
    rec = config_store.get(device["id"], "farm")
    assert rec.updated_by == "app"
    evts = config_store.events_since(device["id"], 0)
    assert evts[-1]["origin_client_id"] == "cid-app-9"


# ---------------------------------------------------------------- 2) 事件总线
def test_events_bus_publish_and_subscribe_in_loop(env):
    import asyncio

    async def run():
        events.reset()
        q = await events.subscribe(42)
        events.publish(42, {"type": "config", "revision": 3})
        item = await asyncio.wait_for(q.get(), timeout=1.0)
        assert item["type"] == "config" and item["revision"] == 3
        assert item["seq"] == 1 and "at" in item
        events.unsubscribe(42, q)
        events.reset()

    asyncio.run(run())


def test_events_stream_requires_session_and_route_registered(client, helpers):
    """SSE 端点：匿名 401；登录后路由存在（不消费无限流，避免测试挂起）。"""
    assert client.get("/api/v1/events/stream").status_code == 401
    from sfa_web.routes import v1

    routes = {getattr(r, "path", ""): r for r in v1.router.routes}
    assert "/api/v1/events/stream" in routes
    assert "/api/v1/events/poll" in routes
    # 设备令牌可访问长轮询（Web 会话仅用于 SSE 页面，不在此消费无限流）
    token = _bind(client, helpers, "sse-poll@example.com")["device_token"]
    assert client.get("/api/v1/events/poll?since_rev=0&timeout=1",
                      headers=_bearer(token)).status_code == 200


def test_sse_delivers_config_event_published_by_other_client(client, helpers):
    """用真实事件总线验证：写配置后订阅队列能拿到完整事件结构。"""
    import asyncio

    token = _bind(client, helpers, "sse2@example.com")["device_token"]
    h = _bearer(token)
    user = db.q1("SELECT id FROM users WHERE email = 'sse2@example.com'")

    async def run():
        events.reset()
        q = await events.subscribe(user["id"])

        def writer():
            time.sleep(0.05)
            client.put("/api/v1/config/farm", headers=h,
                       json={"value": {"crop": "黄色向日葵"}, "source": "web",
                             "client_id": "web-x"})

        thread = threading.Thread(target=writer)
        thread.start()
        item = await asyncio.wait_for(q.get(), timeout=3.0)
        thread.join()
        events.unsubscribe(user["id"], q)
        events.reset()
        return item

    item = asyncio.run(run())
    assert item["type"] == "config"
    assert item["module"] == "farm"
    assert item["revision"] == 1
    assert item["value"]["crop"] == "黄色向日葵"
    assert item["source"] == "web"
    assert item["origin_client_id"] == "web-x"


# ---------------------------------------------------------------- 3) 长轮询
def test_events_poll_requires_device_token(client):
    assert client.get("/api/v1/events/poll?since_rev=0").status_code == 401


def test_events_poll_returns_immediately_when_revision_newer(client, helpers):
    token = _bind(client, helpers, "poll1@example.com")["device_token"]
    h = _bearer(token)
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "黄色向日葵"}, "source": "web"})
    body = client.get("/api/v1/events/poll?since_rev=0&timeout=5", headers=h).json()
    assert body["ok"] is True
    assert body["changed"] is True
    assert body["revision"] == 1
    assert body["value"]["crop"] == "黄色向日葵"


def test_events_poll_times_out_when_no_change(client, helpers):
    token = _bind(client, helpers, "poll2@example.com")["device_token"]
    h = _bearer(token)
    started = time.monotonic()
    body = client.get("/api/v1/events/poll?since_rev=0&timeout=1", headers=h).json()
    elapsed = time.monotonic() - started
    assert body["changed"] is False
    assert elapsed >= 0.8


def test_events_poll_wakes_on_write(client, helpers):
    """长轮询挂起期间另一端写入：应在毫秒级被唤醒并返回 changed=true。"""
    token = _bind(client, helpers, "poll3@example.com")["device_token"]
    h = _bearer(token)
    # 先写一版让 revision=1
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "黄色向日葵"}, "source": "web"})
    result: dict = {}

    def poller():
        t0 = time.monotonic()
        resp = client.get("/api/v1/events/poll?since_rev=1&timeout=8", headers=h)
        result["body"] = resp.json()
        result["elapsed"] = time.monotonic() - t0

    thread = threading.Thread(target=poller)
    thread.start()
    time.sleep(0.4)
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"minutes": 3}, "source": "app"})
    thread.join(timeout=10)
    assert result["body"]["changed"] is True
    assert result["body"]["revision"] == 2
    assert result["body"]["value"]["minutes"] == 3
    assert result["elapsed"] < 5.0, f"长轮询未被及时唤醒: {result['elapsed']:.2f}s"


# ---------------------------------------------------------------- 4) frps 独立鉴权
def test_login_accepts_tunnel_token_only(client, helpers):
    """只传 metas.token（每设备独立隧道令牌）即可通过 Login。"""
    data = _bind(client, helpers, "frp-tok1@example.com")
    token = data["tunnel"]["tunnel_token"]
    assert token and token.startswith("sfat_")
    resp = client.post("/internal/frp-auth", json={
        "op": "Login",
        "content": {"user": data["tunnel"]["user"], "metas": {"token": token},
                    "client_address": "10.0.0.11"},
    })
    assert resp.status_code == 200
    assert resp.json()["reject"] is False


def test_login_rejects_wrong_tunnel_token(client, helpers):
    data = _bind(client, helpers, "frp-tok2@example.com")
    resp = client.post("/internal/frp-auth", json={
        "op": "Login",
        "content": {"user": data["tunnel"]["user"], "metas": {"token": "sfat_wrong"},
                    "client_address": "10.0.0.12"},
    })
    assert resp.json()["reject"] is True


def test_login_ip_rate_limit_after_failures(client, helpers):
    data = _bind(client, helpers, "frp-tok3@example.com")
    ip = "10.9.9.9"
    for _ in range(5):
        resp = client.post("/internal/frp-auth", json={
            "op": "Login",
            "content": {"user": data["tunnel"]["user"], "metas": {"token": "sfat_bad"},
                        "client_address": ip},
        })
        assert resp.json()["reject"] is True
    blocked = client.post("/internal/frp-auth", json={
        "op": "Login",
        "content": {"user": data["tunnel"]["user"], "metas": {"token": "sfat_bad"},
                    "client_address": ip},
    })
    assert blocked.json()["reject"] is True
    assert "频繁" in blocked.json()["reject_reason"]


def test_new_proxy_requires_tcp_and_own_port(client, helpers):
    data = _bind(client, helpers, "frp-tok4@example.com")
    user = data["tunnel"]["user"]
    port = data["tunnel"]["remote_port"]
    token = data["tunnel"]["tunnel_token"]
    ok = client.post("/internal/frp-auth", json={
        "op": "NewProxy",
        "content": {"user": user, "proxy_name": "sfa-phone", "proxy_type": "tcp",
                    "remote_port": port, "metas": {"user": user, "token": token}},
    })
    assert ok.json()["reject"] is False
    # 非 TCP 协议拒绝
    udp = client.post("/internal/frp-auth", json={
        "op": "NewProxy",
        "content": {"user": user, "proxy_name": "sfa-phone", "proxy_type": "udp",
                    "remote_port": port, "metas": {"user": user, "token": token}},
    })
    assert udp.json()["reject"] is True
    assert "TCP" in udp.json()["reject_reason"]
    # 越权端口拒绝
    foreign = client.post("/internal/frp-auth", json={
        "op": "NewProxy",
        "content": {"user": user, "proxy_name": "sfa-phone", "proxy_type": "tcp",
                    "remote_port": port + 1, "metas": {"user": user, "token": token}},
    })
    assert foreign.json()["reject"] is True
    assert "端口" in foreign.json()["reject_reason"]


# ---------------------------------------------------------------- 5) 重置凭证 + 频控
def test_reset_tunnel_token_invalidates_old_and_limits_daily(client, helpers):
    data = _bind(client, helpers, "reset1@example.com")
    user = data["tunnel"]["user"]
    old_token = data["tunnel"]["tunnel_token"]
    # 登录（使用旧 token）
    resp = client.post("/api/v1/link/reset-token", headers=_bearer(data["device_token"]))
    assert resp.status_code == 200, resp.text
    new_token = resp.json()["tunnel_token"]
    assert new_token and new_token != old_token
    # 旧 token 立即失效
    old_login = client.post("/internal/frp-auth", json={
        "op": "Login", "content": {"user": user, "metas": {"token": old_token},
                                   "client_address": "10.1.1.1"}})
    assert old_login.json()["reject"] is True
    # 新 token 可用
    new_login = client.post("/internal/frp-auth", json={
        "op": "Login", "content": {"user": user, "metas": {"token": new_token},
                                   "client_address": "10.1.1.2"}})
    assert new_login.json()["reject"] is False
    # 每日上限 5 次（claim 已计 1 次）：首次 reset 已成功，再 3 次成功，第 5 次 reset 拒绝（429）
    headers = _bearer(data["device_token"])
    for _ in range(3):
        assert client.post("/api/v1/link/reset-token", headers=headers).status_code == 200
    limited = client.post("/api/v1/link/reset-token", headers=headers)
    assert limited.status_code == 429
    assert "次数过多" in limited.json()["msg"]


def test_reset_tunnel_token_requires_auth(client):
    assert client.post("/api/v1/link/reset-token").status_code == 401


# ---------------------------------------------------------------- 6) 单设备顶号
def test_rebind_kicks_old_device_with_kicked_out_code(client, helpers):
    first = _bind(client, helpers, "kick1@example.com")
    old_token = first["device_token"]
    old_tunnel = first["tunnel"]["tunnel_token"]
    # 同一账号再次扫码换票 → 旧 device_token / tunnel_token 立即失效
    ticket = helpers.ticket("kick1@example.com")
    second = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert second["ok"] is True
    new_token = second["device_token"]
    assert new_token != old_token
    # 旧 token 访问受保护接口：清掉浏览器会话 Cookie 后用纯 Bearer 验证 → 401 KICKED_OUT
    client.cookies.clear()
    resp = client.get("/api/v1/metrics", headers=_bearer(old_token))
    assert resp.status_code == 401, resp.text
    detail = resp.json().get("detail")
    assert isinstance(detail, dict) and detail.get("code") == "KICKED_OUT"
    assert "重新绑定" in detail.get("msg", "")
    # 旧隧道令牌也不能再登录 frps
    login = client.post("/internal/frp-auth", json={
        "op": "Login",
        "content": {"user": first["tunnel"]["user"], "metas": {"token": old_tunnel},
                    "client_address": "10.2.2.2"},
    })
    assert login.json()["reject"] is True
    # 新 token 正常（同一账号重新登录）
    assert client.get("/api/v1/metrics", headers=_bearer(new_token)).status_code == 200
    kicked = db.q1("SELECT reason FROM kicked_tokens WHERE token_hash = ?",
                   (security.digest(old_token),))
    assert kicked and kicked["reason"] == "KICKED_OUT"


# ---------------------------------------------------------------- 7) 前端/App 静态校验
def test_web_farm_js_uses_events_stream_and_client_id():
    js = (ROOT / "sfa_web" / "static" / "farm.js").read_text(encoding="utf-8")
    for token in ("client_id", "/api/v1/events/stream", "origin_client_id",
                  "已同步手机端最新设置", "EventSource"):
        assert token in js, f"farm.js 缺少 {token}"
    assert "Math.random" not in js or "crypto" in js


def test_harmony_uses_long_poll_client_id_and_kicked_out():
    ets = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
    api = (ets / "service" / "ApiClient.ets").read_text(encoding="utf-8")
    assert "events/poll" in api and "client_id" in api
    assert "KICKED_OUT" in api or "kicked" in api.lower()
    tab = (ets / "view" / "FarmTab.ets").read_text(encoding="utf-8")
    # Gate 24：App 种植 Tab 轻量化——取消 events 长轮询（改消费共享快照），顶号熔断保留
    assert "pollEvents(" not in tab and "events/poll" not in tab
    assert "AppLifecycle" in tab
    assert "TunnelWatchdog.onDetectedRevoke(code)" in tab
    connect = (ets / "view" / "ConnectTab.ets").read_text(encoding="utf-8")
    assert "KICKED_OUT" in connect or "kicked" in connect.lower()
    models = (ets / "model" / "Models.ets").read_text(encoding="utf-8")
    assert "tunnel_token" in models
    assert "class EventPollResponse" in models or "EventPoll" in models


def test_frps_config_template_documents_http_plugins():
    template = ROOT / "deploy" / "frps.toml.example"
    assert template.is_file(), "缺少 deploy/frps.toml.example"
    text = template.read_text(encoding="utf-8")
    for token in ("httpPlugins", "/internal/frp-auth", "proxyBindAddr", "transport.tls"):
        assert token in text, f"frps 配置模板缺少 {token}"
    # 纯插件鉴权：不得残留旧全局静态 token（两端 auth.token 必须同时为空）
    assert '\nauth.token' not in text and '\nauth.method' not in text
    assert '\naddr = "http://127.0.0.1:8100"' in text
    assert '\npath = "/internal/frp-auth"' in text
