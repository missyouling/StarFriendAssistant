"""Gate 20I-Hotfix：三页在线状态单一数据源 + 阿里云 CDT 测试连接即时刷新快照。

覆盖：
  1. presence 统一口径：tunnel_online / web_online / is_online（并集），并给出 counts()；
  2. 服务状态「在线人数」/ 用户管理「当前在线 + 状态胶囊」/ 聊天绿点三页完全一致：
     用户 A 隧道在线、用户 B 仅网页（聊天）在线、用户 C 离线 → 2 / 2（含隧道 1）/ 网页在线 / 聊天含 A+B；
  3. 用户管理筛选 status=online 与统一口径一致；
  4. relay_guard.test_connection() 成功后立即写入快照，/api/monitor/cf 立刻切到 aliyun_cdt 最新读数
     （不等 10 分钟轮询，也不被 30 秒监控缓存旧的 monitor 口径拖住）；
  5. 管理员保存 relay_guard_enabled=True 且已配 AK/SK 时触发一次异步即时刷新；
  6. 前端契约：用户管理三种状态胶囊（隧道在线 / 网页在线 / 离线）与副标题，零硬编码 hex。
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import cf_monitor, chat, config, db, nicknames, relay_guard, security, system_settings
from sfa_web.services import presence

ROOT = Path(__file__).resolve().parents[2]
MONITOR_BASE = "https://monitor.example.test"
ORIGIN_ID = "11111111-1111-1111-1111-111111111111"
RELAY_ID = "22222222-2222-2222-2222-222222222222"


# ================================================================ 测试夹具
def _insert_user(email: str, *, role: str = "user") -> int:
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    nick = nicknames.ADMIN_NICKNAME if role == "admin" else nicknames.pick_nickname(email, taken)
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, status, nickname, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, active_channel, allowed_channel, created_at)"
        " VALUES (?, ?, 'active', ?, ?, ?, ?, '', 'any', ?)",
        (email, role, nick, version, stamp, stamp, stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    client = TestClient(app)
    client.cookies.set('sfa_session', security.issue_session(int(row["id"]), int(row["session_ver"])))
    return client


def _cf_server() -> dict:
    return {
        "id": ORIGIN_ID, "name": "Oracle-ARM-OSAKA", "cpu": 20.0, "cpu_cores": 2,
        "arch": "arm64", "load_avg": "0.1 0.2 0.3", "ping_ct": 180, "ping_cu": 120,
        "ping_cm": 300, "ping_bd": 8, "loss_ct": 0, "loss_cu": 0, "loss_cm": 0,
        "loss_bd": 0, "last_updated": 1798280742623,
    }


def _cf_relay() -> dict:
    return {
        "id": RELAY_ID, "name": "阿里云-CDT-ECS", "cpu": 1.5, "cpu_cores": 2,
        "arch": "amd64", "load_avg": "0.2 0.1 0.1", "ping_ct": 210, "ping_cu": 140,
        "ping_cm": 70, "ping_bd": 2, "loss_ct": 0, "loss_cu": 0, "loss_cm": 0,
        "loss_bd": 0, "net_rx_monthly": 45000000000, "net_tx_monthly": 3000000000,
        "traffic_limit": "200.0", "traffic_calc_type": "dl", "reset_day": 1,
        "last_updated": 1798280775612,
    }


def _monitor_fetch(url, **kwargs):
    if "/api/server" in url:
        return _cf_server() if ORIGIN_ID in url else _cf_relay()
    if ORIGIN_ID in url:
        return [{"timestamp": 1798280000000, "cpu": 20.0, "load_avg": "0.1 0.2 0.3",
                 "ping_ct": 180, "ping_cu": 120, "ping_cm": 300, "ping_bd": 8}]
    return [{"timestamp": 1798280000000, "cpu": 1.5, "load_avg": "0.2 0.1 0.1",
             "ping_ct": 210, "ping_cu": 140, "ping_cm": 70, "ping_bd": 2}]


def _set_guard(**values):
    base = {
        "relay_guard_enabled": True,
        "relay_guard_dry_run": True,
        "relay_guard_aliyun_ak": "test-ak",
        "relay_guard_aliyun_sk": "test-sk-secret",
        "relay_guard_aliyun_region": "ap-northeast-1",
        "relay_guard_ecs_instance_id": "i-test12345",
        "relay_guard_threshold_gb": 190.0,
        "relay_guard_recovery_gb": 20.0,
        "relay_guard_poll_minutes": 10,
        "relay_guard_cf_token": "",
        "relay_guard_cf_zone_id": "",
        "relay_guard_web_domain": "sky.mozuiapp.com",
        "relay_guard_origin_cname": "67edc7ad.d52523.alidns.io",
        "relay_guard_relay_ip": "8.211.128.11",
    }
    base.update(values)
    system_settings.update(base)


def _reset_state():
    path = relay_guard._state_path()
    try:
        path.unlink()
    except OSError:
        pass
    relay_guard.clear_runtime_cache()


# ================================================================ 1) 三页在线状态统一口径
def test_presence_single_source_across_status_users_and_chat(env, client, monkeypatch):
    admin_id = _insert_user("g20ihf-admin@example.com", role="admin")
    a_id = _insert_user("g20ihf-a@example.com")
    b_id = _insert_user("g20ihf-b@example.com")
    c_id = _insert_user("g20ihf-c@example.com")
    # 用户 A：隧道在线；用户 B：仅网页 / 聊天在线；用户 C：离线
    monkeypatch.setattr(presence, "tunnel_online_user_ids", lambda: {a_id})
    monkeypatch.setattr(chat, "online_ids", lambda: {b_id})

    # 统一口径 helper
    assert presence.online_user_ids() == {a_id, b_id}
    assert presence.is_online(a_id) is True
    assert presence.is_online(b_id) is True
    assert presence.is_online(c_id) is False
    counts = presence.counts()
    assert counts["online_count"] == 2
    assert counts["tunnel_online_count"] == 1
    assert counts["web_online_count"] == 1
    assert presence.online_state(a_id) == "tunnel"
    assert presence.online_state(b_id) == "web"
    assert presence.online_state(c_id) == "offline"

    admin = _client_as(client.app, admin_id)

    # ① 服务状态页：在线人数 = sum(is_online) = 2，并保留 tunnel_online_count
    metrics = admin.get("/api/v1/metrics").json()
    assert metrics["online_devices"] == 2
    assert metrics["tunnel_online_count"] == 1

    # ② 用户管理页：当前在线 = 2，副标题口径含隧道在线 1；状态列三态精准
    users = admin.get("/api/v1/admin/users").json()
    assert users["summary"]["online"] == 2
    assert users["summary"]["tunnel_online_count"] == 1
    items = {int(it["id"]): it for it in users["items"]}
    assert items[a_id]["online"] is True and items[a_id]["online_state"] == "tunnel"
    assert items[a_id]["tunnel_online"] is True and items[a_id]["web_online"] is False
    assert items[b_id]["online"] is True and items[b_id]["online_state"] == "web"
    assert items[b_id]["tunnel_online"] is False and items[b_id]["web_online"] is True
    assert items[c_id]["online"] is False and items[c_id]["online_state"] == "offline"
    filtered = admin.get("/api/v1/admin/users?status=online").json()
    assert {int(it["id"]) for it in filtered["items"]} == {a_id, b_id}
    detail_b = admin.get(f"/api/v1/admin/users/{b_id}").json()
    assert detail_b["online"] is True and detail_b["online_state"] == "web"
    assert detail_b["tunnel_online"] is False and detail_b["web_online"] is True
    tree = admin.get("/api/v1/admin/users/tree").json()

    def _flatten(nodes):
        out = {}
        for node in nodes:
            out[int(node["user_id"])] = node
            out.update(_flatten(node.get("children") or []))
        return out

    nodes = _flatten(tree["tree"])
    assert nodes[a_id]["online_state"] == "tunnel"
    assert nodes[b_id]["online_state"] == "web"
    assert nodes[c_id]["online_state"] == "offline"

    # ③ 聊天页：私聊在线绿点 / 群成员在线 / 名片 online 与统一口径一致
    rooms = admin.get("/api/v1/chat/rooms").json()
    dms = {int(r["peer_id"]): r for r in rooms["rooms"] if r.get("kind") == "dm"}
    assert dms[a_id]["online"] is True and dms[a_id]["is_online"] is True
    assert dms[b_id]["online"] is True and dms[b_id]["is_online"] is True
    assert dms[c_id]["online"] is False and dms[c_id]["is_online"] is False
    members = admin.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/members").json()
    by_id = {int(m["user_id"]): m for m in members["members"] if not m.get("is_bot")}
    assert by_id[a_id]["online"] is True and by_id[b_id]["online"] is True
    assert by_id[c_id]["online"] is False
    card_a = admin.get(f"/api/v1/chat/member-card/{a_id}").json()["card"]
    card_b = admin.get(f"/api/v1/chat/member-card/{b_id}").json()["card"]
    assert card_a["online"] is True and card_a["tunnel_online"] is True
    assert card_b["online"] is True and card_b["tunnel_online"] is False


def test_chat_green_dot_uses_unified_presence_not_only_ws(env, client, monkeypatch):
    """仅隧道在线的用户，在聊天列表 / 成员列表同样亮绿点（三页口径一致）。"""
    admin_id = _insert_user("g20ihf-admin2@example.com", role="admin")
    tunnel_only = _insert_user("g20ihf-tunnel@example.com")
    monkeypatch.setattr(presence, "tunnel_online_user_ids", lambda: {tunnel_only})
    monkeypatch.setattr(chat, "online_ids", lambda: set())
    admin = _client_as(client.app, admin_id)
    rooms = admin.get("/api/v1/chat/rooms").json()
    dms = {int(r["peer_id"]): r for r in rooms["rooms"] if r.get("kind") == "dm"}
    assert dms[tunnel_only]["online"] is True and dms[tunnel_only]["is_online"] is True
    members = admin.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/members").json()
    by_id = {int(m["user_id"]): m for m in members["members"] if not m.get("is_bot")}
    assert by_id[tunnel_only]["online"] is True


# ================================================================ 2) CDT 测试连接即时刷新
def test_test_connection_updates_snapshot_immediately_for_monitor_cf(env, client, monkeypatch):
    _reset_state()
    _set_guard(relay_guard_enabled=False)
    system_settings.update({
        "cf_monitor_enabled": True, "cf_monitor_base_url": MONITOR_BASE,
        "cf_monitor_server_id": ORIGIN_ID, "cf_monitor_relay_server_id": RELAY_ID,
    })
    monkeypatch.setattr(cf_monitor, "_fetch_json", _monitor_fetch)
    cf_monitor.clear_cache()
    viewer_id = _insert_user("g20ihf-cf@example.com")
    viewer = _client_as(client.app, viewer_id)

    # 初始：未启用守护 → monitor 口径（并写入 30s 缓存）
    before = viewer.get("/api/monitor/cf").json()
    assert before["relay"]["traffic_source"] == "monitor"

    # 管理员启用守护并保存凭据（dry_run 演练即可）
    _set_guard(relay_guard_enabled=True, relay_guard_dry_run=True)
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 47.5)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")

    result = relay_guard.test_connection()
    assert result["ok"] is True and result["aliyun"]["ok"] is True
    assert abs(result["aliyun"]["traffic_gb"] - 47.5) < 0.01
    state = relay_guard._load_state()
    assert abs(float(state["last_traffic_gb"]) - 47.5) < 0.01
    assert state["ecs_status"] == "Running"
    assert int(state["last_check_at"]) > 0

    # 不等待 10 分钟轮询、也不清监控缓存：状态页立刻返回阿里云 CDT 官方读数
    after = viewer.get("/api/monitor/cf").json()
    relay = after["relay"]
    assert relay["traffic_source"] == "aliyun_cdt"
    assert abs(relay["traffic_used_gb"] - 47.5) < 0.02
    assert relay["ecs_status"] == "Running"
    assert relay["guard_state"] == "dry_run"
    assert "test-sk-secret" not in str(after)


def test_test_connection_does_not_write_snapshot_when_guard_disabled(env, monkeypatch):
    _reset_state()
    _set_guard(relay_guard_enabled=False)
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 88.8)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    result = relay_guard.test_connection()
    assert result["aliyun"]["ok"] is True
    assert relay_guard._load_state().get("last_traffic_gb") is None


def test_saving_enabled_guard_schedules_immediate_refresh(env, client, monkeypatch):
    _reset_state()
    _set_guard(relay_guard_enabled=False)
    admin_id = _insert_user("g20ihf-admin3@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    calls: list[int] = []
    monkeypatch.setattr(relay_guard, "schedule_refresh",
                        lambda: calls.append(1) or True)
    response = admin.patch("/api/v1/admin/settings",
                           json={"relay_guard_enabled": True})
    assert response.status_code == 200, response.text
    assert calls == [1]

    # 仅改无关字段不触发
    calls.clear()
    response = admin.patch("/api/v1/admin/settings",
                           json={"relay_guard_poll_minutes": 15})
    assert response.status_code == 200, response.text
    assert calls == []


def test_refresh_snapshot_updates_state_lightweight(env, monkeypatch):
    _reset_state()
    _set_guard(relay_guard_enabled=True, relay_guard_dry_run=True)
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 51.25)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    out = relay_guard.refresh_snapshot()
    assert out["ok"] is True
    assert abs(float(relay_guard._load_state()["last_traffic_gb"]) - 51.25) < 0.01
    ctx = relay_guard.traffic_context()
    assert ctx["traffic_source"] == "aliyun_cdt"
    assert abs(float(ctx["official_traffic_gb"]) - 51.25) < 0.01


# ================================================================ 3) 前端与测试契约
def test_frontend_three_state_badges_and_subtitle_contract():
    html = (ROOT / "sfa_web" / "templates" / "users.html").read_text(encoding="utf-8")
    js = (ROOT / "sfa_web" / "static" / "user-admin.js").read_text(encoding="utf-8")
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")
    # 副标题改为动态口径（含隧道在线 N 人）
    assert 'id="userSumOnlineSub"' in html
    assert "含隧道在线" in html
    assert "含隧道在线" in js and "tunnel_online_count" in js
    # 用户管理三种状态胶囊
    assert "隧道在线" in js and "网页在线" in js and "离线" in js
    assert "online_state" in js
    # 网页在线用语义令牌（禁止硬编码 hex）
    match = re.search(r"\.badge\.web\s*\{([^}]*)\}", css)
    assert match, "缺少 .badge.web 样式"
    body = match.group(1)
    assert "var(--accent" in body
    assert not re.search(r"#[0-9a-fA-F]{3,8}", body)
    # 状态页模板展示在线人数保留 id；聊天绿点由服务端 online 驱动
    status = (ROOT / "sfa_web" / "templates" / "status.html").read_text(encoding="utf-8")
    assert 'id="monOnline"' in status
