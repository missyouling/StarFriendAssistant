"""模块配置 API 与实时指标的集成测试（走真实 HTTP 栈）。"""
from __future__ import annotations


def _bind(client, helpers, email: str) -> str:
    """注册 + 领票 + 兑换，返回 device_token。"""
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert payload["ok"] is True, payload
    return payload["device_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_get_farm_config_returns_defaults(client, helpers):
    token = _bind(client, helpers, "cfg1@example.com")
    resp = client.get("/api/v1/config/farm", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["config"]["revision"] == 0
    value = body["config"]["value"]
    # 字段与 main 分支 farm_ui.json 对齐，不再是自造的 enabled/maturity_minutes
    assert value["crop"] == ""
    assert value["click_interval_ms"] == 600
    assert value["seedbar_scroll_speed"] == 600
    assert value["order_scroll_speed"] == 500
    assert value["device_batch"] is True
    assert value["auto_open"] is True
    assert value["auto_recover"] is True


def test_put_config_creates_revision(client, helpers):
    token = _bind(client, helpers, "cfg2@example.com")
    resp = client.put("/api/v1/config/farm", headers=_auth(token),
                      json={"value": {"enabled": True, "crop": "向日葵"},
                            "expected_revision": 0, "source": "web"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"]["revision"] == 1
    assert body["config"]["updated_by"] == "web"


def test_put_stale_revision_returns_409_with_current(client, helpers):
    # Gate 5：冲突规则改为「以 App 为准」——仅 Web 端（source=web）冲突仍返回 409；
    # App 端（source=app 或 Bearer 设备令牌）冲突会胜出覆盖，见 test_config_conflict_app_wins.py。
    token = _bind(client, helpers, "cfg3@example.com")
    client.put("/api/v1/config/farm", headers=_auth(token),
               json={"value": {"enabled": True}, "expected_revision": 0, "source": "web"})
    client.put("/api/v1/config/farm", headers=_auth(token),
               json={"value": {"enabled": False}, "expected_revision": 1, "source": "web"})
    stale = client.put("/api/v1/config/farm", headers=_auth(token),
                       json={"value": {"enabled": True}, "expected_revision": 1, "source": "web"})
    assert stale.status_code == 409
    body = stale.json()
    assert body["ok"] is False
    assert body["current_revision"] == 2
    assert body["current"]["enabled"] is False


def test_events_endpoint_for_app_polling(client, helpers):
    """App 端用 /events 按需同步，不维持 SSE。"""
    token = _bind(client, helpers, "cfg4@example.com")
    client.put("/api/v1/config/farm", headers=_auth(token),
               json={"value": {"enabled": True}, "expected_revision": 0, "source": "app"})
    resp = client.get("/api/v1/config/farm/events?after=0", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["events"]) == 1
    assert body["events"][0]["source"] == "app"
    assert body["events"][0]["revision"] == 1
    assert body["latest"] >= body["events"][0]["id"]

    # 用游标再取应拿到空列表
    after = body["events"][0]["id"]
    resp2 = client.get(f"/api/v1/config/farm/events?after={after}", headers=_auth(token))
    assert resp2.json()["events"] == []


def test_metrics_endpoint(client, helpers):
    token = _bind(client, helpers, "cfg5@example.com")
    resp = client.get("/api/v1/metrics", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    for key in ("tunnel_online", "online_devices", "parallel",
                "parallel_max", "current_action", "farm_enabled", "farm_revision"):
        assert key in body, f"缺少指标 {key}"
    assert body["farm_enabled"] is False
    assert body["farm_revision"] == 0


def test_metrics_reflects_config_change(client, helpers):
    token = _bind(client, helpers, "cfg6@example.com")
    # 真实字段是 running（main 分支 farm_ui.json），不是已废弃的 enabled
    client.put("/api/v1/config/farm", headers=_auth(token),
               json={"value": {"running": True}, "expected_revision": 0})
    body = client.get("/api/v1/metrics", headers=_auth(token)).json()
    assert body["farm_enabled"] is True
    assert body["farm_revision"] == 1


def test_read_without_device_returns_defaults(client, helpers):
    """未绑定设备时读配置返回默认值（无副作用，便于 Web 首次渲染）。"""
    helpers.register(client, "cfg7@example.com")
    resp = client.get("/api/v1/config/farm")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"]["revision"] == 0
    assert body["config"]["value"]["click_interval_ms"] == 600


def test_anonymous_write_is_rejected(client):
    """未登录的匿名请求必须被拒，不能写任何配置。"""
    resp = client.put("/api/v1/config/farm",
                      json={"value": {"enabled": True}, "expected_revision": 0})
    assert resp.status_code == 401, resp.text


def test_invalid_bearer_is_rejected(client):
    """伪造 Bearer 令牌必须被拒。"""
    resp = client.put("/api/v1/config/farm",
                      headers={"Authorization": "Bearer dev_forged_token_value"},
                      json={"value": {"enabled": True}, "expected_revision": 0})
    assert resp.status_code == 401, resp.text
