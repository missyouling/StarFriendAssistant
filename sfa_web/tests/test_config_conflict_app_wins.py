"""Gate 5：双端配置同步冲突规则「以 App 为准」。

- App 端（source=app 或仅 Bearer 设备令牌）遇 revision 冲突：不 409，自动胜出覆盖，revision 递增；
- Web 端（Cookie / source=web）遇 revision 冲突：仍 409 并带回服务端当前值，由前端提示并刷新；
- 每次写入都追加 config_events，供 Web 端 SSE 立即同步 App 的最新值。
"""
from __future__ import annotations


def _bind(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert payload["ok"] is True, payload
    return payload["device_token"]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_app_conflict_overrides_and_bumps_revision(client, helpers):
    token = _bind(client, helpers, "aw1@example.com")
    h = _bearer(token)
    r0 = client.get("/api/v1/config/farm", headers=h).json()["config"]["revision"]
    # Web 端先写一版（rev+1）
    web = client.put("/api/v1/config/farm", headers=h,
                     json={"value": {"crop": "黄色向日葵", "minutes": 1},
                           "expected_revision": r0, "source": "web"})
    assert web.status_code == 200
    rev1 = web.json()["config"]["revision"]
    assert rev1 == r0 + 1
    # App 端拿着旧 revision 提交：不 409，直接胜出覆盖
    app = client.put("/api/v1/config/farm", headers=h,
                     json={"value": {"crop": "珊瑚星云球", "minutes": 120,
                                     "click_interval_ms": 300},
                           "expected_revision": r0, "source": "app"})
    assert app.status_code == 200, app.text
    body = app.json()
    assert body["ok"] is True
    assert body["config"]["revision"] == rev1 + 1
    assert body["config"]["value"]["crop"] == "珊瑚星云球"
    assert body["config"]["updated_by"] == "app"
    # 再读服务端：App 值生效
    latest = client.get("/api/v1/config/farm", headers=h).json()["config"]
    assert latest["value"]["crop"] == "珊瑚星云球"
    assert latest["revision"] == rev1 + 1


def test_app_conflict_detected_by_bearer_without_source(client, helpers):
    """source 留空时按鉴权方式识别：带设备令牌（Bearer）即 App 端，即使浏览器也带 Cookie。"""
    token = _bind(client, helpers, "aw2@example.com")
    h = _bearer(token)
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "A"}, "expected_revision": 0, "source": "web"})
    # 不传 source，但用设备令牌鉴权
    resp = client.put("/api/v1/config/farm", headers=h,
                      json={"value": {"crop": "B"}, "expected_revision": 0})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"]["value"]["crop"] == "B"
    assert body["config"]["updated_by"] == "app"


def test_web_stale_revision_merges_and_wins_lww(client, helpers):
    """Gate 7B：Web 与 App 平等 —— Web 端旧 revision 也不再 409，字段级合并 + LWW。"""
    token = _bind(client, helpers, "aw3@example.com")
    h = _bearer(token)
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "X", "minutes": 15}, "expected_revision": 0, "source": "web"})
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "Y"}, "expected_revision": 1, "source": "web"})
    stale = client.put("/api/v1/config/farm", headers=h,
                       json={"value": {"crop": "Z"}, "expected_revision": 1, "source": "web"})
    assert stale.status_code == 200
    body = stale.json()
    assert body["ok"] is True
    assert body["config"]["revision"] == 3
    assert body["config"]["value"]["crop"] == "Z"
    assert body["config"]["value"]["minutes"] == 15


def test_app_override_emits_event_for_web_sse(client, helpers):
    """App 覆盖写入必须追加 config_events，Web SSE 才能立即同步。"""
    token = _bind(client, helpers, "aw4@example.com")
    h = _bearer(token)
    first = client.get("/api/v1/config/farm/events?after=0", headers=h).json()
    after = first["latest"]
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "W"}, "expected_revision": 0, "source": "web"})
    client.put("/api/v1/config/farm", headers=h,
               json={"value": {"crop": "APP"}, "expected_revision": 0, "source": "app"})
    events = client.get(f"/api/v1/config/farm/events?after={after}", headers=h).json()["events"]
    assert [e["value"].get("crop") for e in events] == ["W", "APP"]
    assert events[-1]["source"] == "app"


def test_config_store_lww_and_strict_flag(env):
    from sfa_web import config_store, db
    with db.tx() as conn:
        cur = conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (1, "test", "harmony", "th-w", "sh-w", "u-w", 10099, 1),
        )
        device_id = int(cur.lastrowid)

    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    config_store.put(device_id, "farm", {"a": 2}, expected_revision=1)
    # 默认 LWW：旧 revision 不抛错，字段合并
    rec_lww = config_store.put(device_id, "farm", {"b": 9}, expected_revision=1)
    assert rec_lww.revision == 3
    assert rec_lww.value == {"a": 2, "b": 9}
    # 严格模式（win_on_conflict=False）仍抛冲突
    try:
        config_store.put(device_id, "farm", {"a": 3}, expected_revision=1,
                         win_on_conflict=False)
        raise AssertionError("严格模式必须抛 ConfigConflict")
    except config_store.ConfigConflict:
        pass
    rec = config_store.put(device_id, "farm", {"a": 4}, expected_revision=1,
                           source="app", win_on_conflict=True)
    assert rec.revision == 4
    assert rec.value == {"a": 4, "b": 9}
