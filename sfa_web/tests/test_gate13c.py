"""Gate 13C：系统维护模式 + 维护邮件通知 + 公开双栏图解手册 /manual。

覆盖：
  1. 开启 / 关闭维护模式仅管理员可操作（普通用户 403）；维护状态落库 system_settings；
  2. 维护生效期间：普通用户 /app/* 303 → /maintenance、业务 API 503
     {error: "maintenance", message, resume_at}、/ws/chat 拒绝新连接并踢线；
     /healthz 与 /logout 仍放行；管理员豁免（页面 200 + 顶部琥珀色横幅 + 结束维护按钮）；
  3. 开启维护：非豁免设备隧道被拒（plugin_login / plugin_new_proxy 失败、device_online 离线），
     运行中种植任务被优雅停止，但 farm_desired_state 完整保留；关闭维护后 reconciler 自动恢复；
  4. notify_maintenance 新用户默认 true，其余四个通知默认 false；未保存过偏好的老用户同样拿到默认值；
  5. 维护开始 / 恢复邮件模板渲染（Apple 蓝主按钮）+ mock 异步分批群发（排除封禁 / 关闭订阅用户、
     单个失败不影响其他收件人）；
  6. /manual 免登录 200、六章齐备、无敏感信息与外部 CDN；登录页、注册页与站点页脚均提供入口。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sfa_web import (
    chat,
    config,
    db,
    desired_state,
    mailer,
    maintenance,
    moderation,
    notifier,
    reconciler,
    security,
    system_settings,
    tunnel,
    user_settings,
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


def _insert_user(email: str, role: str = "user") -> int:
    """直接落库建用户（绕过注册接口的每 IP 限频；仅测试使用）。"""
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    if row:
        return int(row["id"])
    stamp = db.now()
    return int(db.ex(
        "INSERT INTO users(email, role, status, nickname, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (email, role, "active", email.split("@")[0][:12], config.get().disclaimer_version,
         stamp, stamp, stamp)))


def _make_admin(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any' WHERE id = ?", (row["id"],))
    return int(row["id"])


def _client_as(app, email: str) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


class FakeTasks:
    """最小 TaskManager 替身：记录 start / stop 调用，不真正起线程。"""

    def __init__(self) -> None:
        self.stopped: list[int] = []
        self.started: list[int] = []
        self.running: set[int] = set()

    def stop(self, user_id: int, wait: float = 15.0):
        self.stopped.append(int(user_id))
        self.running.discard(int(user_id))
        return {"stopped": True}

    def status(self, user_id: int):
        return {"running": int(user_id) in self.running}

    def start(self, user_id: int, options):
        self.started.append(int(user_id))
        self.running.add(int(user_id))
        return None

    def get(self, user_id: int):
        return None


# ================================================================ 1) 权限边界与状态落库
def test_maintenance_toggle_requires_admin(client, helpers):
    _register(client, helpers, "g13c-admin@example.com")
    _register(client, helpers, "g13c-normal@example.com")
    admin_id = _make_admin("g13c-admin@example.com")

    # 普通用户调用开启 / 关闭接口 → 403
    assert client.post("/api/v1/admin/maintenance/start",
                       json={"resume_at": "", "message": "x", "notify": False}).status_code == 403
    assert client.post("/api/v1/admin/maintenance/stop",
                       json={"notify": False}).status_code == 403
    # 普通用户 PATCH 系统设置 → 403
    assert client.patch("/api/v1/admin/settings",
                        json={"maintenance_enabled": True}).status_code == 403
    # 未登录 → 401
    anon = TestClient(client.app)
    assert anon.post("/api/v1/admin/maintenance/start", json={}).status_code == 401

    # 管理员开启
    admin = _client_as(client.app, "g13c-admin@example.com")
    started = admin.post("/api/v1/admin/maintenance/start", json={
        "resume_at": "2026-12-22T02:00", "message": "例行升级维护",
        "exempt_admin_device": True, "notify": False,
    })
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["ok"] is True and body["state"]["enabled"] is True
    assert body["state"]["message"] == "例行升级维护"
    assert body["state"]["resume_at"] == "2026-12-22T02:00"
    assert body["state"]["resume_ts"] > 0
    assert body["settings"]["maintenance_enabled"] is True
    assert system_settings.get("maintenance_enabled") is True
    assert maintenance.is_enabled() is True

    # 管理员关闭
    stopped = admin.post("/api/v1/admin/maintenance/stop", json={"notify": False})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["state"]["enabled"] is False
    assert maintenance.is_enabled() is False

    # 公开状态接口始终 200 且不需要登录
    pub = TestClient(client.app).get("/api/v1/maintenance/status")
    assert pub.status_code == 200 and pub.json()["ok"] is True
    assert pub.json()["enabled"] is False
    # 审计落库
    actions = {row["action"] for row in db.q("SELECT action FROM audit_log WHERE action LIKE 'maintenance.%'")}
    assert {"maintenance.start", "maintenance.stop"} <= actions
    assert admin_id > 0


# ================================================================ 2) 普通用户拦截 / 管理员豁免 / WS
def test_maintenance_blocks_normal_user_and_exempts_admin(client, helpers):
    _register(client, helpers, "g13c-block-admin@example.com")
    u_token = _register(client, helpers, "g13c-block-user@example.com", bind=True)
    _make_admin("g13c-block-admin@example.com")
    admin = _client_as(client.app, "g13c-block-admin@example.com")
    user = _client_as(client.app, "g13c-block-user@example.com")

    # 开启前：普通用户正常访问
    assert user.get("/app/status", follow_redirects=False).status_code == 200

    r = admin.post("/api/v1/admin/maintenance/start", json={
        "resume_at": "", "message": "正在升级", "notify": False,
    })
    assert r.json()["state"]["enabled"] is True

    # 1) 普通用户页面 → 303 /maintenance
    page = user.get("/app/status", follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"] == "/maintenance"
    assert user.get("/app/settings", follow_redirects=False).headers["location"] == "/maintenance"
    assert user.get("/app/chat", follow_redirects=False).status_code == 303
    # 2) 普通用户业务 API → 503 JSON
    api = user.get("/api/v1/settings/user")
    assert api.status_code == 503
    payload = api.json()
    assert payload["error"] == "maintenance" and payload["message"] == "正在升级"
    assert "resume_at" in payload and payload["ok"] is False
    # 设备令牌（App）同样 503
    dev = client.get("/api/v1/settings/user", headers={"Authorization": f"Bearer {u_token}"})
    assert dev.status_code == 503 and dev.json()["error"] == "maintenance"
    # 3) 放行路径：/healthz、/maintenance、/manual、静态资源
    assert user.get("/healthz").status_code == 200
    maint_page = user.get("/maintenance")
    assert maint_page.status_code == 200 and "系统维护中" in maint_page.text
    assert "正在升级" in maint_page.text
    assert user.get("/manual").status_code == 200
    assert user.get("/static/app.css").status_code == 200
    # 4) 退出登录不被拦截（303 回到 /）
    assert user.post("/logout", follow_redirects=False).status_code == 303
    user = _client_as(client.app, "g13c-block-user@example.com")

    # 5) 管理员豁免：页面 200 + 顶部琥珀色横幅 + 一键结束维护
    admin_page = admin.get("/app/status", follow_redirects=False)
    assert admin_page.status_code == 200
    html = admin_page.text
    assert 'id="maintenanceBanner"' in html and "系统当前处于维护模式" in html
    assert 'id="btnEndMaintenance"' in html and "结束维护" in html
    assert admin.get("/api/v1/settings/user").status_code == 200
    assert 'id="maintenanceBanner"' not in user.get("/maintenance").text

    # 6) 维护页 /api/v1/maintenance/status 返回完整字段
    status = TestClient(client.app).get("/api/v1/maintenance/status").json()
    assert status["enabled"] is True and status["message"] == "正在升级"
    assert status["resume_at"] == "" and status["resume_ts"] == 0

    # 7) WebSocket：普通用户拒绝（1013），管理员可连通并收到 hello
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), user.websocket_connect("/ws/chat") as ws:
        ws.receive_json()
    with admin.websocket_connect("/ws/chat") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"

    # 8) 关闭维护后普通用户立即恢复正常
    admin.post("/api/v1/admin/maintenance/stop", json={"notify": False})
    ok_page = user.get("/app/status", follow_redirects=False)
    assert ok_page.status_code == 200
    assert 'id="maintenanceBanner"' not in ok_page.text
    assert user.get("/api/v1/settings/user").status_code == 200
    # 未开启维护时访问 /maintenance 回到首页
    back = user.get("/maintenance", follow_redirects=False)
    assert back.status_code == 303


# ================================================================ 3) 隧道断开 / 任务暂停 / 期望状态保留
def test_maintenance_preserves_desired_state_and_blocks_tunnel(client, helpers, monkeypatch):
    admin_id = _insert_user("g13c-farm-admin@example.com", role="admin")
    _register(client, helpers, "g13c-farm-user@example.com", bind=True)
    user_id = helpers.user_id("g13c-farm-user@example.com")

    # 普通用户 + 管理员都处于「期望运行」
    desired_state.set_desired(user_id, True, {"crop": "向日葵"})
    desired_state.set_desired(admin_id, True, {"crop": "向日葵"})

    fake = FakeTasks()
    # 让管理员设备也有一个 active device 以便验证豁免（同设备表，角色 admin）
    db.ex(
        "INSERT INTO devices(user_id, name, platform, token_hash, secret_hash, frp_user, remote_port,"
        " created_at) VALUES (?,?,?,?,?,?,?,?)",
        (admin_id, "管理员手机", "harmony", security.digest(security.new_secret(8)),
         security.digest(security.new_secret(8)), f"adm{admin_id}", 10152, db.now()),
    )
    user_device = tunnel.device_for(user_id)
    assert user_device is not None
    # 记录存活信号
    tunnel.mark_heartbeat(int(user_device["id"]), "frp")
    assert tunnel.device_online(user_device) is True

    snapshot = maintenance.enable(admin_id, resume_at="", message="维护", notify=False, tasks=fake)
    assert snapshot["enabled"] is True
    # 仅普通用户任务被优雅停止；管理员被豁免
    assert fake.stopped == [user_id]
    assert admin_id not in fake.stopped
    # 期望状态完整保留（绝不清空）
    assert desired_state.get(user_id)["desired_running"] is True
    assert desired_state.get(user_id)["config"].get("crop") == "向日葵"
    assert desired_state.get(admin_id)["desired_running"] is True

    # 隧道：普通设备被判离线、frps 插件拒绝登录与建代理；管理员设备仍放行
    fresh_device = tunnel.device_for(user_id)
    assert tunnel.device_online(fresh_device) is False
    ftp_user = str(fresh_device["frp_user"])
    user_tunnel_token = tunnel.ensure_tunnel_token(fresh_device)
    ok_login, reason = tunnel.plugin_login(ftp_user, "", token=user_tunnel_token)
    assert ok_login is False and "维护" in reason
    ok_proxy, reason2 = tunnel.plugin_new_proxy(ftp_user, int(fresh_device["remote_port"]),
                                               token=user_tunnel_token)
    assert ok_proxy is False and "维护" in reason2
    admin_device = tunnel.device_for(admin_id)
    admin_token = tunnel.ensure_tunnel_token(admin_device)
    ok_admin, _ = tunnel.plugin_login(str(admin_device["frp_user"]), "", token=admin_token)
    assert ok_admin is True

    # 维护期间对账器不会自动拉起被拦截账号
    monkeypatch.setattr(tunnel, "device_for", lambda uid: fresh_device)
    monkeypatch.setattr(tunnel, "is_bound", lambda uid: True)
    monkeypatch.setattr(tunnel, "device_online", lambda d: True)
    monkeypatch.setattr(reconciler, "snapshot_config", lambda uid: {"crop": "向日葵"})
    monkeypatch.setattr(reconciler.random, "uniform", lambda a, b: 0.0)
    assert reconciler._try_resume(user_id, fake) is False
    assert fake.started == []

    # 关闭维护：期望状态仍在，reconciler 自动恢复任务
    maintenance.disable(admin_id, notify=False)
    assert desired_state.get(user_id)["desired_running"] is True
    assert reconciler._try_resume(user_id, fake) is True
    assert fake.started == [user_id]
    # 隧道接入恢复放行
    assert tunnel.plugin_login(ftp_user, "", token=user_tunnel_token)[0] is True


# ================================================================ 4) 通知默认值
def test_notify_maintenance_defaults_true_others_false(client, helpers):
    _register(client, helpers, "g13c-defaults@example.com")
    uid = helpers.user_id("g13c-defaults@example.com")
    # 从未保存过偏好：拿到 DEFAULTS
    assert db.q1("SELECT 1 FROM user_settings WHERE user_id = ?", (uid,)) is None
    settings = user_settings.get(uid)["settings"]
    assert settings["notify_maintenance"] is True
    for key in ("notify_task_report", "notify_tunnel_offline", "notify_tunnel_online",
                "notify_task_error"):
        assert settings[key] is False, f"{key} 默认必须保持关闭"
    # DEFAULTS 显式值
    assert user_settings.DEFAULTS["notify_maintenance"] is True
    assert user_settings.DEFAULTS["notify_task_report"] is False
    # 旧记录（未包含 notify_maintenance 字段）同样拿到默认 true，且已保存的其他偏好不被改写
    db.ex("INSERT INTO user_settings(user_id, value_json, revision, updated_by, updated_at)"
          " VALUES (?,?,?,?,?)",
          (uid, json.dumps({"notify_task_report": True}), 3, "web", db.now()))
    legacy = user_settings.get(uid)["settings"]
    assert legacy["notify_maintenance"] is True
    assert legacy["notify_task_report"] is True
    # 可通过 PATCH 关闭维护通知（并且 cookie 会话可读）
    me = _client_as(client.app, "g13c-defaults@example.com")
    patched = me.patch("/api/v1/settings/user", json={"notify_maintenance": False}).json()
    assert patched["ok"] is True and patched["settings"]["notify_maintenance"] is False
    assert user_settings.get(uid)["settings"]["notify_maintenance"] is False
    # 设置页包含默认勾选的维护通知项，其余四项不默认勾选
    html = me.get("/app/settings").text
    page_html = html
    idx = html.index('id="u-notify-maintenance"')
    assert "checked" in html[idx - 200:idx + 40]
    for control in ('id="u-notify-task-report"', 'id="u-notify-tunnel-offline"',
                    'id="u-notify-tunnel-online"', 'id="u-notify-task-error"'):
        pos = html.index(control)
        assert "checked" not in html[pos:pos + 120]
    assert 'id="u-notify-maintenance"' in page_html
    # 管理员设置页包含「系统维护」抽屉与开启 / 结束确认弹窗
    _insert_user("g13c-defaults-admin@example.com", role="admin")
    admin_html = _client_as(client.app, "g13c-defaults-admin@example.com").get("/app/settings").text
    for marker in ('id="maintBlock"', 'data-drawer="maintenance"',
                   'id="a-maint-enabled"', 'id="a-maint-exempt"', 'id="a-maint-resume-at"',
                   'id="a-maint-message"', 'id="btn-maint-start"', 'id="btn-maint-stop"',
                   'id="maintenanceBody" hidden', 'id="maintStartModal"', 'id="maintStopModal"',
                   'id="maintStartNotify"', 'id="maintStopNotify"'):
        assert marker in admin_html, f"管理员设置页缺少维护模式结构 {marker}"


# ================================================================ 5) 维护邮件模板与群发
def test_maintenance_mail_templates_and_broadcast(client, helpers, monkeypatch):
    _register(client, helpers, "g13c-mail-on@example.com")
    admin_id = _insert_user("g13c-mail-admin@example.com", role="admin")
    on_id = helpers.user_id("g13c-mail-on@example.com")
    off_id = _insert_user("g13c-mail-off@example.com")
    banned_id = _insert_user("g13c-mail-banned@example.com")
    # off 关闭维护通知；banned 被永久封禁（即使仍勾选通知也要排除）
    user_settings.patch(off_id, {"notify_maintenance": False})
    moderation.ban_user(banned_id, days=0, reason="测试封禁", actor_id=admin_id)
    assert moderation.is_banned(db.q1("SELECT * FROM users WHERE id = ?", (banned_id,)))

    # 开始通知模板
    subject, text_body, html_body = notifier.build_maintenance_email(
        "start", resume_at="2026-12-22T02:00", message="例行升级维护",
        now=time.mktime((2026, 12, 21, 20, 0, 0, 0, 0, -1)))
    assert "系统维护通知" in subject
    for token in ("系统维护通知", "例行升级维护", "2026-12-22 02:00", "自动恢复",
                  "#0071E3", "维护中"):
        assert token in html_body or token in text_body, f"维护开始邮件缺少 {token}"
    assert "例行升级维护" in text_body and "免责声明" in text_body
    # 恢复通知模板
    subject2, text2, html2 = notifier.build_maintenance_email("resume")
    assert "服务已恢复" in subject2
    for token in ("服务已恢复", "恢复时间", "前往控制台", "#0071E3"):
        assert token in html2 or token in text2
    assert "已恢复" in html2

    # 收件人过滤：排除关闭订阅 / 已封禁用户；默认订阅的普通用户与管理员都在
    recipients = dict(notifier.maintenance_recipients())
    assert on_id in recipients and admin_id in recipients
    assert off_id not in recipients and banned_id not in recipients

    # 群发（同步核心）：单个失败不影响其他收件人
    sent: list[tuple[str, str]] = []

    def fake_send(email, subject_, text_, html=None, **kwargs):
        if email == "g13c-mail-on@example.com":
            raise RuntimeError("smtp down")
        sent.append((email, subject_))

    monkeypatch.setattr(mailer, "send", fake_send)
    result = notifier.send_maintenance_broadcast("start", resume_at="", message="维护说明",
                                                 sleep_seconds=0.0, batch_size=2)
    assert result["kind"] == "start" and result["total"] == len(recipients)
    assert result["failed"] == 1 and result["sent"] == result["total"] - 1
    mails = [email for email, _ in sent]
    assert "g13c-mail-admin@example.com" in mails
    assert "g13c-mail-off@example.com" not in mails
    assert "g13c-mail-banned@example.com" not in mails
    assert all("系统维护通知" in subj for _, subj in sent)

    # 异步入口：后台线程完成群发，立即返回不阻塞
    sent.clear()
    notifier.send_maintenance_broadcast("resume")  # 验证模板路径可重复调用
    sent.clear()
    notifier.queue_maintenance_broadcast("resume")
    deadline = time.time() + 5
    while time.time() < deadline and len(sent) < 1:
        time.sleep(0.05)
    assert len(sent) >= 1 and all("服务已恢复" in subj for _, subj in sent)

    # 开启 / 关闭维护触发群发（mock 掉后台入口，验证调用与失败不影响状态切换）
    queued: list[str] = []
    monkeypatch.setattr(notifier, "queue_maintenance_broadcast",
                        lambda kind, **kwargs: queued.append(kind))
    admin = _client_as(client.app, "g13c-mail-admin@example.com")
    r = admin.post("/api/v1/admin/maintenance/start", json={"notify": True})
    assert r.json()["ok"] is True
    r2 = admin.post("/api/v1/admin/maintenance/stop", json={"notify": True})
    assert r2.json()["ok"] is True
    assert queued == ["start", "resume"]

    # 群发函数抛错也不影响维护状态切换
    def boom(*_args, **_kwargs):
        raise RuntimeError("broadcast crashed")

    monkeypatch.setattr(notifier, "queue_maintenance_broadcast", boom)
    r3 = admin.post("/api/v1/admin/maintenance/start", json={"notify": True})
    assert r3.status_code == 200 and r3.json()["state"]["enabled"] is True
    admin.post("/api/v1/admin/maintenance/stop", json={"notify": False})


# ================================================================ 6) 公开手册 /manual 与入口
def test_manual_public_safe_and_linked(client, helpers):
    anon = TestClient(client.app)
    page = anon.get("/manual")
    assert page.status_code == 200
    html = page.text
    # 六章齐备 + 双栏目录 + 滚动高亮脚本
    for marker in ('id="sec-register"', 'id="sec-prepare"', 'id="sec-channel-a"',
                   'id="sec-channel-b"', 'id="sec-farm"', 'id="sec-faq"',
                   'id="manualToc"', 'data-toc="sec-farm"', 'class="manual-toc"'):
        assert marker in html, f"/manual 缺少 {marker}"
    for title in ("注册与登录", "手机端 3 项准备", "星空助手 App 安装与绑定", "frp 助手接入",
                  "自动种植与自定义作物", "常见问题"):
        assert title in html, f"/manual 缺少章节标题 {title}"
    assert "manual.css" in html and "manual.js" in html
    # 零内联脚本（严格 CSP）
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    # 无敏感信息 / 无外部资源
    low = html.lower()
    for bad in ("mozuiapp", "nz.mozui", "token=", "api_key", "secret_key", "passwd",
                "password=", "fonts.googleapis", "cdn.jsdelivr", "unpkg.com"):
        assert bad not in low, f"/manual 出现敏感内容 {bad}"
    # 手册正文区零外部链接、零脚本（页面底部的免责声明弹窗为既有统一组件）
    body_seg = low[low.index('class="manual-page"'):low.index('<footer class="site-foot"')]
    assert not re.search(r"https?://", body_seg), "/manual 正文不应包含任何外部链接"
    assert "<script" not in body_seg and "<iframe" not in body_seg
    # 登录页 / 注册页 / 站点页脚均提供入口
    login_html = anon.get("/login").text
    assert 'href="/manual"' in login_html
    register_html = anon.get("/register").text
    assert 'href="/manual"' in register_html
    base = _template("base.html")
    assert 'href="/manual"' in base and "使用手册" in base
    # 维护开启时 /manual 依然公开 200
    _insert_user("g13c-manual-admin@example.com", role="admin")
    admin = _client_as(client.app, "g13c-manual-admin@example.com")
    admin.post("/api/v1/admin/maintenance/start", json={"notify": False})
    assert anon.get("/manual").status_code == 200
    assert anon.get("/maintenance").status_code == 200
    admin.post("/api/v1/admin/maintenance/stop", json={"notify": False})

    # 前端静态守卫：维护页 / 手册 / 横幅脚本与样式齐备
    maint_html = _template("maintenance.html")
    assert 'id="maintCanvas"' in maint_html and 'id="maintCountdown"' in maint_html
    assert "正在收尾，请稍后刷新" in maint_html
    assert 'id="btnMaintRefresh"' in maint_html and 'action="/logout"' in maint_html
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", maint_html) == []
    for static_name in ("maintenance.js", "maintenance-admin.js", "manual.js", "manual.css"):
        assert (ROOT / "sfa_web" / "static" / static_name).is_file()
    maint_js = _static("maintenance.js")
    for token in ("maintCanvas", "maintCountdown", "即将恢复", "/api/v1/maintenance/status",
                  "requestAnimationFrame"):
        assert token in maint_js, f"maintenance.js 缺少 {token}"
    css = _static("app.css")
    gate = css[css.index("Gate 13C · 系统维护模式"):]
    for token in (".maint-banner", ".maint-card", ".maint-canvas", ".maint-count",
                  "var(--gold-soft)", "var(--accent-fill)"):
        assert token in gate, f"app.css Gate 13C 段缺少 {token}"
    admin_js = _static("maintenance-admin.js")
    assert "btnEndMaintenance" in admin_js and "/api/v1/admin/maintenance/stop" in admin_js
    manual_js = _static("manual.js")
    for token in ("manualToc", "IntersectionObserver", "scrollIntoView"):
        assert token in manual_js
    # 冻结红线：本轮不得触碰适配层 / 种植核心
    assert (ROOT / "sfa_web" / "adapter").is_dir()
    assert (ROOT / "sfa_web" / "farm_core").is_dir()
    # chat 模块仍可导入且未被破坏
    assert chat.GLOBAL_ROOM == "group:global"
