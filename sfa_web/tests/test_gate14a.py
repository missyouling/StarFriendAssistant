"""Gate 14A：用户管理工作台（用户详情 + 邀请码 + 封禁动态页 + AI 异常标签）+ 管理员系统状态看板。

覆盖：
  1. 离线古诗文匿名昵称生成唯一性与格式；存量用户迁移自动补齐（管理员默认「星空管理员」）；
  2. 封禁（1 天 / 3 天 / 30 天 / 永久）即时停止任务、清除期望状态、封禁用户访问 /app/* 展示
     封禁动态页且业务 API 返回 403、过期自动解封、管理员手动启封、禁止封禁管理员自身；
  3. 一级规则异常标签计算 + 二级 AI 异常诊断 mock 落库与缓存（未配置大模型优雅提示）；
  4. 「用户管理」Tab 权限保护与列表 / 裂变树数据返回；
  5. 「系统状态」看板仅管理员可见（普通用户 403）、资源异常阈值判定与降级行为。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sfa_web import (
    admin,
    anomaly,
    cf_monitor,
    cloud_vlm,
    db,
    desired_state,
    moderation,
    nicknames,
    security,
    sys_status,
    system_settings,
    user_admin,
)

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


def _make_admin(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    # 与线上晋升路径一致：管理员昵称统一为「星空管理员」
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any', nickname = ? WHERE id = ?",
          (nicknames.ADMIN_NICKNAME, row["id"]))
    return int(row["id"])


# ================================================================ 1) 古诗文昵称与 DB v11
def test_nickname_library_unique_format_and_backfill(env, client, helpers):
    # 词库规模：支持上万种不重复 4 字雅名
    assert nicknames.total_combinations() >= 10000
    seen: set[str] = set()
    for i in range(200):
        name = nicknames.pick_nickname(f"seed-{i}", seen)
        assert len(name) == 4 and not any(ch.isspace() for ch in name)
        assert name not in seen
        seen.add(name)
    # 同一种子可复现；已占用时线性探测避让
    first = nicknames.pick_nickname("same-seed")
    assert nicknames.pick_nickname("same-seed") == first
    second = nicknames.pick_nickname("same-seed", {first})
    assert second != first

    # 新用户注册自动生成唯一古诗昵称（管理员固定「星空管理员」）
    _register(client, helpers, "g14a-nick1@example.com")
    _register(client, helpers, "g14a-nick2@example.com")
    _register(client, helpers, "g14a-nick-admin@example.com")
    admin_id = _make_admin("g14a-nick-admin@example.com")
    rows = db.q("SELECT id, email, role, nickname FROM users ORDER BY id")
    names = [r["nickname"] for r in rows]
    assert len(set(names)) == len(names), "古诗昵称必须唯一"
    for row in rows:
        if str(row["role"]) == "admin":
            assert row["nickname"] == nicknames.ADMIN_NICKNAME
        else:
            assert len(row["nickname"]) == 4 and not any(ch.isspace() for ch in row["nickname"])
    admin_row = next(r for r in rows if int(r["id"]) == admin_id)
    assert admin_row["nickname"] == nicknames.ADMIN_NICKNAME

    # DB v11 字段与表
    assert db.SCHEMA_VERSION == 12
    user_cols = {r["name"] for r in db.q("PRAGMA table_info(users)")}
    assert {"nickname", "banned_until", "ban_reason", "banned_at", "banned_by",
            "ai_tags_json"} <= user_cols
    tables = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "ban_logs" in tables


def test_legacy_v10_users_backfilled_with_nicknames(tmp_path, monkeypatch):
    """存量 v10 库（users 无 nickname 列）升级后自动补齐唯一古诗昵称，不丢任何记录。"""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'active',
            session_ver INTEGER NOT NULL DEFAULT 1,
            disclaimer_version TEXT NOT NULL DEFAULT '',
            disclaimer_at INTEGER NOT NULL DEFAULT 0,
            disclaimer_accepted_at INTEGER NOT NULL DEFAULT 0,
            active_channel TEXT NOT NULL DEFAULT '',
            allowed_channel TEXT NOT NULL DEFAULT 'any',
            password_hash TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            last_login_at INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO users(email, role, created_at) VALUES
            ('legacy-admin@example.com', 'admin', 1700000000),
            ('legacy-a@example.com', 'user', 1700000001),
            ('legacy-b@example.com', 'user', 1700000002);
        PRAGMA user_version = 10;
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("SFA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SFA_DB", str(db_path))
    monkeypatch.setenv("SFA_SECRET_KEY", "test-secret-key")
    from sfa_web import config

    config.configure()
    db.init()
    assert db.q1("PRAGMA user_version")["user_version"] == 12
    rows = db.q("SELECT email, role, nickname, banned_until FROM users ORDER BY id")
    assert len(rows) == 3
    assert rows[0]["nickname"] == nicknames.ADMIN_NICKNAME
    for row in rows[1:]:
        assert len(row["nickname"]) == 4
        assert row["banned_until"] == 0
    assert len({r["nickname"] for r in rows}) == 3


# ================================================================ 2) 封禁 / 启封 / 自动解封
def test_ban_immediately_stops_task_clears_desired_and_blocks_access(env, client, helpers, monkeypatch):
    token = _register(client, helpers, "g14a-victim@example.com", bind=True)
    uid = helpers.user_id("g14a-victim@example.com")
    _register(client, helpers, "g14a-admin@example.com")
    _make_admin("g14a-admin@example.com")
    # 模拟该用户正在运行种植任务
    desired_state.set_desired(uid, True, {"crop": "黄色向日葵"})
    stopped: list[int] = []

    class _FakeTasks:
        def stop(self, user_id, wait=15.0):
            stopped.append(int(user_id))
            return {"stopped": True}

        def capacity(self):
            return {"max": 4, "running": 0, "left": 4}

    monkeypatch.setattr("sfa_web.app.current_tasks", lambda: _FakeTasks())

    # 管理员封禁 3 天
    resp = client.post(f"/api/v1/admin/users/{uid}/ban",
                       json={"days": 3, "reason": "流量用量异常过大"})
    assert resp.status_code == 200 and resp.json()["ok"] is True, resp.text
    body = resp.json()
    assert body["task_stopped"] is True
    assert stopped == [uid]
    assert desired_state.get(uid)["desired_running"] is False
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["banned_until"] > db.now() + 2 * 86400
    assert row["ban_reason"] == "流量用量异常过大"
    assert row["banned_at"] > 0 and row["banned_by"] > 0
    # ban_logs 审计记录
    logs = db.q("SELECT * FROM ban_logs WHERE user_id = ? ORDER BY id DESC", (uid,))
    assert logs and logs[0]["action"] == "ban" and logs[0]["days"] == 3

    # 被封禁用户（另一客户端保留 Cookie）访问 /app/* → 独立封禁动态页，无侧边栏
    victim = TestClient(client.app)
    victim.cookies.set("sfa_session", client.cookies.get("sfa_session") or "")
    # 先以被封禁用户身份登录（直接给受害者客户端签发会话 Cookie）
    victim_cookie = security.issue_session(uid, int(row["session_ver"]))
    victim.cookies.set("sfa_session", victim_cookie)
    page = victim.get("/app/status")
    assert page.status_code == 403
    html = page.text
    assert "bannedCard" in html and "当前账号已被暂停使用" in html
    assert "流量用量异常过大" in html
    assert '<aside class="rail"' not in html and "rail-nav" not in html
    assert 'id="bannedCosmos"' in html and "/static/banned.js?v=" in html
    # 业务 API 返回 403（code=BANNED）
    api_resp = victim.get("/api/v1/metrics")
    assert api_resp.status_code == 403
    assert "BANNED" in api_resp.text
    # 设备令牌同样被拦截
    dev_resp = victim.get("/api/v1/task", headers={"Authorization": f"Bearer {token}"})
    assert dev_resp.status_code == 403 and "BANNED" in dev_resp.text
    # 被封禁用户登录：返回封禁动态页
    victim.cookies.clear()
    login_code = helpers.code(victim, "g14a-victim@example.com", "login")
    login_resp = victim.post("/login", data={"email": "g14a-victim@example.com", "code": login_code},
                             follow_redirects=False)
    assert login_resp.status_code == 403
    assert "bannedCard" in login_resp.text and "当前账号已被暂停使用" in login_resp.text
    # 封禁页模板零内联脚本（严格 CSP）
    tpl = _template("banned.html")
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", tpl) == []

    # 管理员手动启封
    unban = client.post(f"/api/v1/admin/users/{uid}/unban", json={})
    assert unban.status_code == 200 and unban.json()["unbanned"] is True
    row2 = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    assert row2["banned_until"] == 0 and row2["ban_reason"] == ""
    logs = db.q("SELECT * FROM ban_logs WHERE user_id = ? ORDER BY id DESC", (uid,))
    assert logs[0]["action"] == "unban"
    # 启封后可正常访问
    assert victim.get("/api/v1/metrics").status_code == 200


def test_ban_durations_permanent_and_expiry_auto_unban(env, client, helpers, monkeypatch):
    _register(client, helpers, "g14a-dur-admin@example.com")
    _make_admin("g14a-dur-admin@example.com")
    _register(client, helpers, "g14a-dur-user@example.com")
    uid = helpers.user_id("g14a-dur-user@example.com")
    # 注册会切换当前会话为子账号：重新以管理员登录（Gate 14B：管理员走 /admin，测试直接签发会话）
    client.post("/logout", follow_redirects=False)
    helpers.login_as(client, "g14a-dur-admin@example.com")

    class _NoTasks:
        def stop(self, user_id, wait=15.0):
            return {"stopped": False}

    monkeypatch.setattr("sfa_web.app.current_tasks", lambda: _NoTasks())

    # 1 天 / 30 天 / 永久（0）与非法时长
    for days in (1, 30, 0):
        resp = client.post(f"/api/v1/admin/users/{uid}/ban",
                           json={"days": days, "reason": "账号违规共享或滥用"})
        assert resp.status_code == 200, resp.text
        row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
        if days == 0:
            assert row["banned_until"] == moderation.PERMANENT
        else:
            assert db.now() < row["banned_until"] <= db.now() + days * 86400 + 5
        client.post(f"/api/v1/admin/users/{uid}/unban", json={})
    bad_days = client.post(f"/api/v1/admin/users/{uid}/ban",
                           json={"days": 7, "reason": "x"})
    assert bad_days.status_code == 400
    empty_reason = client.post(f"/api/v1/admin/users/{uid}/ban",
                               json={"days": 1, "reason": "   "})
    assert empty_reason.status_code == 400

    # 过期自动解封：把到期时间改到过去后访问页面 / 接口自动清除封禁并写 auto_unban
    client.post(f"/api/v1/admin/users/{uid}/ban", json={"days": 1, "reason": "频繁异常触发风控"})
    db.ex("UPDATE users SET banned_until = ? WHERE id = ?", (db.now() - 10, uid))
    user_client = TestClient(client.app)
    ver = int(db.q1("SELECT session_ver FROM users WHERE id = ?", (uid,))["session_ver"])
    user_client.cookies.set("sfa_session", security.issue_session(uid, ver))
    assert user_client.get("/api/v1/metrics").status_code == 200
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["banned_until"] == 0
    logs = db.q("SELECT * FROM ban_logs WHERE user_id = ? ORDER BY id DESC", (uid,))
    assert logs[0]["action"] == "auto_unban"

    # 禁止封禁管理员自身 / 其他管理员
    admin_id = helpers.user_id("g14a-dur-admin@example.com")
    self_ban = client.post(f"/api/v1/admin/users/{admin_id}/ban",
                           json={"days": 1, "reason": "x"})
    assert self_ban.status_code == 400 and "管理员" in self_ban.json()["msg"]
    with pytest.raises(ValueError):
        moderation.ban_user(admin_id, days=1, reason="x")
    # 普通用户无权调用封禁 / 用户管理接口
    normal = TestClient(client.app)
    ver = int(db.q1("SELECT session_ver FROM users WHERE id = ?", (uid,))["session_ver"])
    normal.cookies.set("sfa_session", security.issue_session(uid, ver))
    assert normal.post(f"/api/v1/admin/users/{uid}/ban",
                       json={"days": 1, "reason": "x"}).status_code == 403
    assert normal.get("/api/v1/admin/users").status_code == 403
    assert normal.post(f"/api/v1/admin/users/{uid}/unban", json={}).status_code == 403


# ================================================================ 3) 异常标签 + AI 诊断
def test_rule_anomaly_tags_and_ai_diagnose_cache(env, client, helpers, monkeypatch):
    _register(client, helpers, "g14a-anomaly@example.com")
    _register(client, helpers, "g14a-anomaly-admin@example.com")
    _make_admin("g14a-anomaly-admin@example.com")
    uid = helpers.user_id("g14a-anomaly@example.com")
    # 设备：累计流量 6GB 触发「高流量」
    db.ex("UPDATE devices SET total_down_bytes = ? WHERE user_id = ?", (6 * 1024 ** 3, uid))
    now = db.now()
    # 近 24h 8 次 frp.login → 频繁断连
    for _ in range(8):
        db.ex("INSERT INTO audit_log(actor_type, actor_id, action, target, detail, created_at)"
              " VALUES ('device', 0, 'frp.login', ?, 'allowed', ?)", (f"u{uid}", now - 60))
    # 近 24h 3 次任务异常 → 持续报错
    for _ in range(3):
        db.ex("INSERT INTO audit_log(actor_type, actor_id, action, target, detail, created_at)"
              " VALUES ('system', ?, 'notify.sent', 'x@example.com', 'task_error', ?)",
              (uid, now - 60))
    # 近 24h 5 个直邀 → 裂变异常
    for i in range(5):
        db.ex("INSERT INTO invite_codes(code, max_uses, used_count, expires_at, created_by,"
              " owner_user_id, used_by_user_id, used_at, source, created_at)"
              " VALUES (?, 1, 1, 0, ?, ?, ?, ?, 'user_personal', ?)",
              (f"G14A-TEST-{i:04d}", uid, uid, uid, now - 30, now - 100))
    tags = anomaly.rule_tags(uid, now=now)
    keys = {t["key"] for t in tags}
    assert {"high_traffic", "frequent_disconnect", "continuous_error", "fission_burst"} <= keys
    labels = {t["label"] for t in tags}
    assert {"高流量", "频繁断连", "持续报错", "裂变异常"} <= labels

    # 未配置大模型：优雅提示（configured=False），不影响一级规则标签
    system_settings.update({"vlm_enabled": False})
    for key in ("SFA_VLM_BASE_URL", "SFA_VLM_API_KEY", "SFA_VLM_MODEL"):
        monkeypatch.delenv(key, raising=False)
    resp = client.post(f"/api/v1/admin/users/{uid}/ai-diagnose", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["configured"] is False and body["tags"] == []
    assert "尚未配置" in body["msg"]

    # 配置大模型并 mock：结果落库缓存，重复调用不再请求模型
    system_settings.update({
        "vlm_enabled": True, "vlm_base_url": "https://vlm.example.test/v1",
        "vlm_api_key": "sk-test-key", "vlm_model": "mock-vlm",
    })
    calls = {"n": 0}

    def fake_chat(endpoint, body, timeout=None):
        calls["n"] += 1
        assert endpoint["model"] == "mock-vlm"
        content = json.dumps({"tags": ["高频断连", "流量异常"], "advice": "建议核查隧道稳定性并提醒用户控制流量。"},
                             ensure_ascii=False)
        return {"choices": [{"message": {"content": "```json\n" + content + "\n```"}}],
                "model": "mock-vlm"}

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake_chat)
    first = client.post(f"/api/v1/admin/users/{uid}/ai-diagnose", json={}).json()
    assert first["ok"] is True and first["configured"] is True and first["cached"] is False
    assert first["tags"] == ["高频断连", "流量异常"]
    assert "核查隧道" in first["advice"]
    assert calls["n"] == 1
    stored = db.q1("SELECT ai_tags_json FROM users WHERE id = ?", (uid,))
    assert "高频断连" in stored["ai_tags_json"]
    # 再次调用命中缓存（TTL 内不重复请求模型）
    second = client.post(f"/api/v1/admin/users/{uid}/ai-diagnose", json={}).json()
    assert second["cached"] is True and calls["n"] == 1
    # force=1 强制重新诊断
    third = client.post(f"/api/v1/admin/users/{uid}/ai-diagnose?force=1", json={}).json()
    assert third["cached"] is False and calls["n"] == 2

    # 用户详情包含规则标签、AI 结果与封禁历史
    detail = client.get(f"/api/v1/admin/users/{uid}").json()
    assert detail["ok"] is True
    assert {t["key"] for t in detail["tags"]} >= {"high_traffic", "frequent_disconnect"}
    assert detail["ai"]["tags"] == ["高频断连", "流量异常"]
    assert detail["ban"]["banned"] is False
    assert "ban_history" in detail and "downstream" in detail


# ================================================================ 4) 用户管理 Tab 与列表 / 裂变树
def test_user_management_tab_permissions_list_and_tree(client, helpers):
    _register(client, helpers, "g14a-um-admin@example.com")
    _make_admin("g14a-um-admin@example.com")
    owner_id = helpers.user_id("g14a-um-admin@example.com")
    invite = admin.personal_invite(owner_id)["code"]
    child = "g14a-um-child@example.com"
    code = helpers.code(client, child, "register")
    client.post("/register", data={"email": child, "code": code, "invite": invite,
                                   "agree": "on"}, follow_redirects=False)
    child_id = helpers.user_id(child)
    # 注册后会话切到子账号：重新以管理员登录（Gate 14B：管理员走 /admin，测试直接签发会话）
    client.post("/logout", follow_redirects=False)
    helpers.login_as(client, "g14a-um-admin@example.com")

    # Gate 14B：设置页拆分为 4 个独立 Tab（用户设置 | 系统设置 | 用户管理 | 邀请码管理）
    html = client.get("/app/settings").text
    assert 'data-settings-tab="users">用户管理</button>' in html
    assert 'data-settings-tab="invites">邀请码管理</button>' in html
    assert "邀请码管理" in html and "用户详情" in html
    for marker in ('id="userModuleCard"', 'id="userSumTotal"', 'id="userSumOnline"',
                   'id="userSumAnomaly"', 'id="userSumBanned"', 'id="btnUserViewList"',
                   'id="btnUserViewTree"', 'id="usersTable"', 'id="fissionTree"',
                   'id="userDrawer"', 'id="banModal"', 'id="banReasonTags"',
                   'data-user-filter="online"', 'data-user-filter="anomaly"',
                   'data-user-filter="banned"', 'data-user-filter="app"',
                   'data-user-filter="frp"', '/static/user-admin.js?v='):
        assert marker in html, f"用户管理页面缺少 {marker}"
    for label in ("列表视图", "裂变树视图", "总用户数", "当前在线", "异常待关注", "封禁中",
                  "1 天", "3 天", "1 个月（30 天）", "永久", "流量用量异常过大",
                  "账号违规共享或滥用", "频繁异常触发风控", "违反免责声明条款"):
        assert label in html, f"用户管理页面缺少文案 {label}"
    # 普通用户设置页无用户管理 Tab
    normal = TestClient(client.app)
    normal.cookies.clear()
    ncode = helpers.code(client, child, "login")
    normal.post("/login", data={"email": child, "code": ncode}, follow_redirects=False)
    n_html = normal.get("/app/settings").text
    assert 'data-settings-tab="users"' not in n_html and 'id="panelUsers"' not in n_html
    assert 'data-settings-tab="invites"' not in n_html and 'id="panelInvites"' not in n_html
    assert "用户详情" not in n_html

    # 列表接口：KPI 汇总 + 用户字段 + 搜索 / 状态筛选
    listing = client.get("/api/v1/admin/users").json()
    assert listing["ok"] is True
    assert listing["summary"]["total"] >= 2
    assert listing["summary"]["banned"] == 0
    items = {it["id"]: it for it in listing["items"]}
    assert owner_id in items and child_id in items
    owner_item = items[owner_id]
    assert owner_item["is_admin"] is True
    assert owner_item["nickname"] == nicknames.ADMIN_NICKNAME
    assert owner_item["downstream_count"] >= 1
    child_item = items[child_id]
    assert child_item["email"] == child and len(child_item["nickname"]) == 4
    for field in ("online", "banned", "tags", "session_seconds", "total_seconds",
                  "total_down_bytes", "created_at", "client_label", "client_kind"):
        assert field in child_item
    # 搜索（邮箱 / 昵称）
    found = client.get("/api/v1/admin/users?q=g14a-um-child").json()
    assert [it["id"] for it in found["items"]] == [child_id]
    by_nick = client.get(f"/api/v1/admin/users?q={child_item['nickname']}").json()
    assert any(it["id"] == child_id for it in by_nick["items"])
    # 状态筛选：已封禁 / 在线 / FRP助手
    assert client.get("/api/v1/admin/users?status=banned").json()["items"] == []
    # 客户端类型筛选：把子账号标为 FRP 通道后命中 frp 筛选
    db.ex("UPDATE users SET active_channel = 'frp' WHERE id = ?", (child_id,))
    frp_items = client.get("/api/v1/admin/users?status=frp").json()["items"]
    assert [it["id"] for it in frp_items] == [child_id]
    assert frp_items[0]["client_kind"] == "frp" and frp_items[0]["client_label"] == "FRP助手"

    # 裂变树接口：管理员根节点 → 被邀请子节点，带客户端徽章、昵称、封禁标记
    tree = client.get("/api/v1/admin/users/tree").json()
    assert tree["ok"] is True and tree["total"] >= 2
    root = next(n for n in tree["tree"] if n["user_id"] == owner_id)
    assert root["nickname"] == nicknames.ADMIN_NICKNAME
    child_node = next(n for n in root["children"] if n["user_id"] == child_id)
    assert child_node["client_label"] in ("未绑定", "FRP助手", "星空助手")
    assert child_node["banned"] is False
    # 封禁后裂变树节点带封禁标记
    db.ex("UPDATE users SET banned_until = -1, ban_reason = '违规' WHERE id = ?", (child_id,))
    tree2 = client.get("/api/v1/admin/users/tree").json()
    root2 = next(n for n in tree2["tree"] if n["user_id"] == owner_id)
    assert next(n for n in root2["children"] if n["user_id"] == child_id)["banned"] is True
    # 聚合层函数直接调用（状态筛选白名单 + 详情不存在返回 None）
    assert user_admin.list_users(status="bogus")["status"] == "all"
    assert user_admin.user_detail(999999) is None
    # 前端脚本关键钩子
    js = _static("user-admin.js")
    for token in ("/api/v1/admin/users", "data-user-detail", "data-user-ban",
                  "data-user-unban", "data-user-view", "setView", "userDrawer", "banModal",
                  "ai-diagnose", "openDrawer", "openBanModal", "window.SfaConfirm.open"):
        assert token in js, f"user-admin.js 缺少 {token}"


# ================================================================ 5) 系统状态看板
def test_system_status_page_and_api_admin_only(client, helpers):
    _register(client, helpers, "g14a-sys-normal@example.com")
    # 普通用户：页面 403（不渲染看板），接口 403，侧边栏无「系统状态」
    page = client.get("/app/sys-status")
    assert page.status_code == 403
    assert "sysStatusRoot" not in page.text
    assert "无权访问" in page.text
    assert client.get("/api/v1/admin/system-status").status_code == 403
    normal_html = client.get("/app/status").text
    assert 'href="/app/sys-status"' not in normal_html
    # 未登录 401
    client.cookies.clear()
    assert client.get("/api/v1/admin/system-status").status_code == 401

    # 管理员：侧边栏「服务状态」下方出现「系统状态」，页面 200，接口返回聚合数据
    _register(client, helpers, "g14a-sys-admin@example.com")
    _make_admin("g14a-sys-admin@example.com")
    admin_html = client.get("/app/status").text
    rail = admin_html[admin_html.index('<aside class="rail"'):admin_html.index("</aside>")]
    assert 'href="/app/sys-status"' in rail
    assert rail.index('href="/app/status"') < rail.index('href="/app/sys-status"') < rail.index('href="/app/farm"')
    # Gate 14B：聊天交流菜单位于自动种植之后（普通用户 7 项 + 管理员系统状态 = 8 项）
    assert rail.index('href="/app/farm"') < rail.index('href="/app/chat"') < rail.index('href="/app/collect"')
    assert "系统状态" in rail
    page2 = client.get("/app/sys-status")
    assert page2.status_code == 200
    body = page2.text
    for marker in ('id="sysStatusRoot"', 'id="healthBanner"', 'id="sysCpuCard"',
                   'id="sysMemCard"', 'id="sysDiskCard"', 'id="sysTrafficCard"',
                   'id="sysLoadCard"', 'id="sysNetCard"', 'id="sysCpuMemCanvas"',
                   'id="sysNetCanvas"', 'id="sysLoadCanvas"', 'id="sysPingCanvas"',
                   'id="btnSysRefresh"', '/static/sys-status.js?v='):
        assert marker in body, f"系统状态页缺少 {marker}"
    assert body.count('<div class="topbar-title"') == 1
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body) == []

    sys_status.clear_cache()
    cf_monitor.clear_cache()
    resp = client.get("/api/v1/admin/system-status").json()
    assert resp["ok"] is True
    assert resp["source"] == "local" and resp["cf_configured"] is False
    assert resp["snapshot"]["cpu_cores"] >= 1
    assert resp["storage"]["data_total_bytes"] >= 0
    assert resp["storage"]["sqlite_bytes"] > 0
    assert "queue" in resp and "health" in resp
    assert resp["health"]["level"] in ("ok", "warn", "danger")
    # 未配置 CF 时降级提示
    js = _static("sys-status.js")
    for token in ("/api/v1/admin/system-status", "healthBanner", "paintCards",
                  "drawGeneric", "drawPing", "data-sys-hours", "sfa-theme-change",
                  "mousemove", "click", "refresh=1"):
        assert token in js, f"sys-status.js 缺少 {token}"


def test_system_status_health_thresholds_and_degrade(env, client, helpers, monkeypatch):
    _register(client, helpers, "g14a-sys-th@example.com")
    _make_admin("g14a-sys-th@example.com")
    # 阈值引擎：磁盘 ≥90、流量 ≥95、负载比 ≥1.0、Swap 高、丢包 ≥10、延迟飙升、WAL、队列
    payload = {
        "resources": {
            "cpu_pct": 88.0, "cpu_cores": 2, "load": [3.2, 2.1, 1.0],
            "mem_used": 1950 * 1048576, "mem_total": 2048 * 1048576,
            "swap_used": 900 * 1048576, "swap_total": 1024 * 1048576,
            "disk_used": 92, "disk_total": 100,
            "traffic_used": 960, "traffic_limit": 1000, "traffic_reset": 1,
            "loss": {"ct": 12.5, "cu": 0, "cm": None, "bd": 2},
            "ping": {"ct": {"enabled": True, "value": 480}, "cu": {"enabled": True, "value": 60}},
        },
        "storage": {"sqlite_wal_bytes": 80 * 1024 * 1024},
        "queue": {"max": 4, "running": 4, "queued": 6},
    }
    health = sys_status.evaluate_health(payload)
    assert health["level"] == "danger"
    keys = {i["key"] for i in health["issues"]}
    assert {"disk", "traffic", "load", "swap", "loss_ct", "ping_ct", "sqlite_wal",
            "task_queue", "memory"} <= keys
    labels = " ".join(i["label"] for i in health["issues"])
    for label in ("磁盘预警", "流量超限预警", "服务器阻塞 / 过载预警", "网络质量异常预警",
                  "I/O 状态提示", "任务队列拥堵"):
        assert label in labels, f"体检结果缺少 {label}"
    # 关注级（80%~90%）→ warn，而非 danger
    warn_payload = {
        "resources": {"cpu_cores": 2, "load": [0.5, 0.4, 0.3],
                      "disk_used": 82, "disk_total": 100,
                      "traffic_used": 85, "traffic_limit": 100,
                      "mem_used": 500, "mem_total": 2048},
        "storage": {}, "queue": {"max": 4, "running": 0, "queued": 0},
    }
    health_warn = sys_status.evaluate_health(warn_payload)
    assert health_warn["level"] == "warn"
    assert {i["key"] for i in health_warn["issues"]} == {"disk", "traffic"}
    # 全绿
    ok_health = sys_status.evaluate_health({
        "resources": {"cpu_cores": 2, "load": [0.2, 0.2, 0.2], "disk_used": 30,
                      "disk_total": 100, "traffic_used": 10, "traffic_limit": 1000},
        "storage": {}, "queue": {"max": 4, "running": 0, "queued": 0},
    })
    assert ok_health["level"] == "ok" and ok_health["issues"] == []

    # CF 已配置：聚合 CF 扩展字段（内存 / 磁盘 / 流量 / 进程 / 连接数）并命中 30 秒缓存
    sys_status.clear_cache()
    cf_monitor.clear_cache()
    system_settings.update({
        "cf_monitor_enabled": True, "cf_monitor_base_url": "https://monitor.example.test",
        "cf_monitor_server_id": "node-1", "cf_monitor_default_hours": "0.5",
    })
    server_raw = {
        "name": "Edge-1", "cpu": 41.0, "cpu_cores": 2, "arch": "arm64",
        "load_avg": "0.80 0.60 0.50", "net_in_speed": 2048, "net_out_speed": 1024,
        "net_rx": 1000000, "net_tx": 500000, "ping_ct": 60, "ping_cu": 70,
        "ping_cm": 80, "ping_bd": 90, "loss_ct": 0, "loss_cu": 1, "loss_cm": 0,
        "loss_bd": 0, "last_updated": 1737638400000,
        "mem_total": 2048 * 1048576, "mem_used": 1024 * 1048576,
        "swap_total": 1024 * 1048576, "swap_used": 128 * 1048576,
        "disk_total": 40 * 1024 ** 3, "disk_used": 30 * 1024 ** 3,
        "traffic_limit": 1024 * 1024 ** 3, "traffic_used": 512 * 1024 ** 3,
        "traffic_reset": 1, "processes": 188, "tcp_connections": 42, "udp_connections": 7,
    }
    history_raw = [
        {"timestamp": 1737638400000, "cpu": 40.0, "mem_pct": 50.0,
         "net_in_speed": 2048, "net_out_speed": 1024, "load_avg": "0.80 0.60 0.50",
         "ping_ct": 60, "ping_cu": 70, "ping_cm": 80, "ping_bd": 90},
        {"timestamp": 1737638460000, "cpu": 42.0, "mem_pct": 52.0,
         "net_in_speed": 4096, "net_out_speed": 2048, "load_avg": "0.90 0.62 0.51",
         "ping_ct": 61, "ping_cu": 71, "ping_cm": 81, "ping_bd": 91},
    ]
    calls = {"n": 0}

    def fake_fetch(url, **kwargs):
        calls["n"] += 1
        return server_raw if "/api/server" in url else history_raw

    monkeypatch.setattr(cf_monitor, "_fetch_json", fake_fetch)
    first = client.get("/api/v1/admin/system-status").json()
    assert first["ok"] is True and first["source"] == "cf" and first["cf_configured"] is True
    assert first["hours"] == "0.5"
    snap = first["resources"]
    assert snap["name"] == "Edge-1" and snap["cpu_cores"] == 2
    assert snap["disk_used"] == 30 * 1024 ** 3 and snap["disk_total"] == 40 * 1024 ** 3
    assert snap["traffic_limit"] == 1024 * 1024 ** 3 and snap["traffic_reset"] == 1
    assert snap["processes"] == 188 and snap["tcp_connections"] == 42
    assert snap["udp_connections"] == 7 and snap["mem_total"] == 2048 * 1048576
    assert len(first["history"]["points"]) == 2
    assert first["cached"] is False
    # 第二次请求命中 30 秒缓存，不再请求上游
    before = calls["n"]
    second = client.get("/api/v1/admin/system-status").json()
    assert second["cached"] is True and calls["n"] == before
    # refresh=1 强制刷新
    third = client.get("/api/v1/admin/system-status?refresh=1").json()
    assert third["cached"] is False and calls["n"] > before

    # CF 上游失败且无缓存：降级为本机指标并给出可读提示
    sys_status.clear_cache()
    cf_monitor.clear_cache()

    def broken_fetch(url, **kwargs):
        raise TimeoutError("upstream timeout")

    monkeypatch.setattr(cf_monitor, "_fetch_json", broken_fetch)
    degraded = client.get("/api/v1/admin/system-status").json()
    assert degraded["ok"] is True and degraded["source"] == "local"
    assert degraded["cf_configured"] is True
    assert degraded["snapshot"]["cpu_cores"] >= 1
    assert "降级" in degraded["error"] or "连接失败" in degraded["error"]
