"""Gate 14I：README 重构 + frps 500 端口池 + 手机操作三层避让 + 页脚 HTML/CSS +
手册菜单开关 + 聊天禁言体系 + 防刷屏/图片安全审核 + 赞赏弹窗修复。

覆盖：
  1. 端口池 10002–10501：.env.example / deploy/frps.toml / config 默认值一致，入口 10001 不入 allowPorts；
  2. 手机操作三层优先级：用户使用中探测（星穹 / 锁屏熄屏 / 其他应用）、延后复查日志与状态、
     主动 HDC 调试租约优先、runner 与识别/标定入口接入；
  3. 自定义页脚 HTML/CSS：清洗 <script>/<iframe>/javascript:/on*=/危险 CSS、保留安全排版与 SVG/style、
     管理员保存、全站实时渲染、留空恢复默认；
  4. show_manual_nav 开关：默认 true、关闭后侧边栏隐藏但 /manual 与页脚可达；
  5. 聊天禁言：时长/永久/到期自动解禁/解除禁言/发言拦截（HTTP+WS 推送）/管理员保护/普通用户不可见；
  6. 防刷屏限频：文本 10 秒 5 条 / 每分钟 20 条、重复内容拦截、图片每分钟 5 张、管理员豁免、阈值可调；
  7. 图片上传校验：非图片（伪造 .jpg 文本 / SVG / ZIP / PDF / HTML）拒绝、大小上限 413、可调 1–10MB；
  8. 敏感词过滤：内置词库 + 自定义词库 + 审计日志 + 开关；
  9. 图片内容审核：模式 A 视觉模型 / 模式 B 外部接口 / 异常兜底策略 / 违规不入库不落盘 + 审计；
 10. 页脚「赞赏支持」点击绑定修复（默认页脚 + 自定义页脚 data-open-donate）。
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import (
    chat,
    chat_guard,
    config,
    db,
    device_guard,
    footer_html,
    nicknames,
    security,
    user_settings,
)

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"


@pytest.fixture(autouse=True)
def _reset_guard_state():
    chat_guard.reset()
    device_guard.reset_leases()
    yield
    chat_guard.reset()
    device_guard.reset_leases()


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _client_as(app, email: str) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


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


def _png(width: int = 32, height: int = 32, color=(245, 245, 247)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _noise_png(width: int = 900, height: int = 900) -> bytes:
    """生成体积较大的合法 PNG（用于大小上限校验）。"""
    import os

    raw = os.urandom(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


# ================================================================ 1) 端口池 10002–10501
def test_frp_port_pool_expanded_to_500():
    env_example = _text(ROOT / ".env.example")
    assert "SFA_FRP_PORT_START=10002" in env_example
    assert "SFA_FRP_PORT_END=10501" in env_example
    assert "SFA_FRP_PORT_END=10100" not in env_example

    frps = _text(ROOT / "deploy" / "frps.toml")
    assert "bindPort = 10001" in frps
    assert "allowPorts = [{ start = 10002, end = 10501 }]" in frps
    assert "start = 10001" not in frps  # 入口不入 allowPorts，避免冲突
    frag = _text(WEB / "deploy" / "frps.toml.fragment")
    assert "{ start = 10002, end = 10501 }" in frag

    cfg_src = _text(WEB / "config.py")
    assert 'frp_port_end=_int("SFA_FRP_PORT_END", 10501)' in cfg_src
    assert 'frp_port_start=_int("SFA_FRP_PORT_START", 10002)' in cfg_src


def test_config_defaults_port_pool(monkeypatch):
    monkeypatch.delenv("SFA_FRP_PORT_START", raising=False)
    monkeypatch.delenv("SFA_FRP_PORT_END", raising=False)
    cfg = config.configure()
    assert cfg.frp_port_start == 10002
    assert cfg.frp_port_end == 10501
    assert cfg.frp_port_end - cfg.frp_port_start + 1 == 500


def test_readme_reflects_reality():
    readme = _text(ROOT / "README.md")
    for token in ("10001", "10002", "10501", "cloudflared", "Docker Compose", "frps.toml",
                  "frp", "hdc", "OpenCV", "OCR", "视觉模型", "WebSocket", "FastAPI", "SQLite",
                  "ArkUI", "通道 A", "通道 B", "FRP 助手", "鸿蒙", "https://github.com/weiv123/StarFriendAssistant",
                  "sfa_web", "sfa_harmony", ".env.example", "SFA_SECRET_KEY", "SFA_PUBLIC_URL"):
        assert token in readme, f"README 缺少关键信息：{token}"
    assert "10100" not in readme  # 旧端口池已过时
    assert "致谢" in readme or "感谢" in readme


# ================================================================ 2) 三层优先级调度
class _FakeDevice:
    def __init__(self, bundles=None, error=None, power="AWAKE"):
        self._bundles = bundles
        self._error = error
        self.power = power
        self.calls = 0

    def screen_power_state(self):
        return self.power

    def foreground_bundles(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return set(self._bundles or set())


STAR = "com.atomicservice.6917586830203553346"


def test_probe_device_states():
    assert device_guard.probe_device(_FakeDevice({STAR}), STAR) == ("star", STAR)
    state, detail = device_guard.probe_device(_FakeDevice({"com.tencent.mm"}), STAR)
    assert state == "user" and "com.tencent.mm" in detail
    state, detail = device_guard.probe_device(_FakeDevice(error=RuntimeError("设备处于锁屏状态")), STAR)
    assert state == "locked"
    state, _detail = device_guard.probe_device(_FakeDevice(error=RuntimeError("hdc timeout")), STAR)
    assert state == "unknown"
    assert device_guard.probe_device(None, STAR)[0] == "unknown"


def test_user_busy_defers_and_log_text(monkeypatch):
    monkeypatch.setattr(device_guard, "defer_seconds", lambda: 180)
    device = _FakeDevice({"com.tencent.mm", "com.ohos.sceneboard"})
    info = device_guard.wake_defer(device, 1, STAR)
    assert info is not None
    wait_s, log_line, message = info
    assert wait_s == 180
    assert "检测到手机正在使用中（当前前台：com.ohos.sceneboard、com.tencent.mm）" in log_line
    assert "自动任务主动避让" in log_line and "延后 180 秒后复查" in log_line
    assert "避让" in message
    # 星空独占前台 / 锁屏熄屏 → 不避让
    assert device_guard.wake_defer(_FakeDevice({STAR}), 1, STAR) is None
    assert device_guard.wake_defer(_FakeDevice(error=RuntimeError("设备处于锁屏状态")), 1, STAR) is None
    # 探测失败不避让（避免任务永久卡死）
    assert device_guard.wake_defer(_FakeDevice(error=RuntimeError("boom")), 1, STAR) is None


def test_defer_seconds_from_settings_and_env(client, env, monkeypatch):
    _insert_user("g14i-admin-def@example.com", role="admin")
    admin = _client_as(client.app, "g14i-admin-def@example.com")
    monkeypatch.delenv("SFA_USER_BUSY_DEFER_SECONDS", raising=False)
    assert device_guard.defer_seconds() == 180
    saved = admin.patch("/api/v1/admin/settings", json={"device_user_busy_defer_seconds": 300})
    assert saved.status_code == 200
    assert saved.json()["settings"]["device_user_busy_defer_seconds"] == 300
    assert device_guard.defer_seconds() == 300
    # 越界拒绝
    assert admin.patch("/api/v1/admin/settings",
                       json={"device_user_busy_defer_seconds": 10}).status_code == 400
    # Gate 17A：单源化 —— 系统设置（DB）已保存时优先于环境变量；env 仅在 DB 未配置时兜底
    monkeypatch.setenv("SFA_USER_BUSY_DEFER_SECONDS", "45")
    assert device_guard.defer_seconds() == 300
    db.ex("DELETE FROM system_settings WHERE key = 'device_user_busy_defer_seconds'")
    assert device_guard.defer_seconds() == 45


def test_debug_lease_blocks_task_and_releases():
    uid = 42
    assert device_guard.lease_active(uid) is None
    with device_guard.debug_lease(uid, "设备体检"):
        assert device_guard.lease_active(uid)["owner"] == "设备体检"
        info = device_guard.wake_defer(_FakeDevice({STAR}), uid, STAR)
        assert info is not None
        wait_s, log_line, message = info
        assert "检测到主动 HDC 调试操作（设备体检）" in log_line
        assert "自动任务主动避让" in log_line
        # 并发租约计数：内层退出后仍有效
        with device_guard.debug_lease(uid, "手动标记四角"):
            assert device_guard.lease_active(uid)["owner"] == "手动标记四角"
        assert device_guard.lease_active(uid) is not None
    assert device_guard.lease_active(uid) is None
    assert device_guard.wake_defer(_FakeDevice({STAR}), uid, STAR) is None


def test_wait_for_turn_logs_and_waits_until_free(monkeypatch):
    class _Stop:
        def __init__(self):
            self.calls = []

        def is_set(self):
            return False

        def wait(self, seconds):
            self.calls.append(seconds)
            return False

    class _Session:
        def __init__(self):
            self.stop = _Stop()
            self.logs = []
            self.phase = ""
            self.message = ""
            self.wake_at = 0

        def log(self, text):
            self.logs.append(text)

    seq = [
        ("user", "com.tencent.mm"),
        ("user", "com.tencent.mm"),
        ("star", STAR),
    ]

    class _SeqDevice:
        def screen_power_state(self):
            return "AWAKE"

        def foreground_bundles(self):
            state, name = seq[min(2, _SeqDevice.i)]
            _SeqDevice.i += 1
            if state == "user":
                return {name}
            return {name}

    _SeqDevice.i = 0
    monkeypatch.setattr(device_guard, "defer_seconds", lambda: 5)
    monkeypatch.setattr(device_guard, "LEASE_RECHECK_SECONDS", 5)
    session = _Session()
    ok = device_guard.wait_for_turn(_SeqDevice(), 7, STAR, session, logger=session.log)
    assert ok is True
    assert session.phase == "waiting"
    assert "避让" in session.message
    assert any("检测到手机正在使用中" in line for line in session.logs)
    assert session.wake_at == 0
    assert len(session.stop.calls) >= 1 and session.stop.calls[0] == 5


def test_runner_and_route_sources_use_device_guard():
    runner = _text(WEB / "adapter" / "runner.py")
    assert "device_guard.wait_for_turn" in runner
    assert runner.count("device_guard.wait_for_turn") >= 3
    rec = _text(WEB / "routes" / "recognition.py")
    for owner in ("读取识别模板", "设备体检", "页面基准识别", "清空作物栏缓存"):
        assert f'debug_lease(user["id"], "{owner}")' in rec
    cal = _text(WEB / "routes" / "calibrate.py")
    for owner in ("手动标记四角", "保存四角校准", "采集播种图标"):
        assert f'debug_lease(user["id"], "{owner}")' in cal
    # 避让说明注释 / 优先级说明
    assert "Gate 14I" in runner
    # 无需避让时 runner 正常放行：不引入新的异常类型到 farm_core 种植/识别核心
    assert "device_guard" not in _text(WEB / "farm_core" / "farm.py")


# ================================================================ 3) 自定义页脚 HTML/CSS
def test_footer_sanitizer_strips_scripts_and_keeps_safe_html():
    raw = (
        '<div class="foot" style="color:#0071E3;background:url(javascript:alert(1));'
        'position:fixed">花友共建 '
        '<a href="javascript:alert(1)">bad</a>'
        '<a href="https://example.com" target="_blank">官网</a>'
        '<a href="#" data-open-donate>赞赏支持</a>'
        '<script>alert(1)</script><iframe src="https://evil.test"></iframe>'
        '<img src=x onerror=alert(2)><b onclick="alert(3)">粗体</b>'
        '<svg viewBox="0 0 16 16" width="16" height="16"><path d="M1 1h14v14H1Z" '
        'fill="currentColor" onload="alert(4)"/></svg>'
        '<style>body{color:#1D1D1F} .a{background:url(javascript:alert(5))} '
        '/* comment */ .b{position:fixed;color:red} .c{color:blue;}</style>'
        '</div>'
    )
    out = footer_html.sanitize_footer_html(raw)
    lower = out.lower()
    assert "<script" not in lower and "alert(1)" not in lower
    assert "<iframe" not in lower and "onerror" not in lower and "onclick" not in lower
    assert "onload" not in lower and "<img" not in lower
    assert "javascript:" not in lower
    assert "#0071e3" in lower  # 安全内联样式保留
    assert "url(" not in lower and "position" not in lower
    assert 'href="https://example.com"' in out and 'rel="noopener noreferrer"' in out
    assert 'data-open-donate="1"' in out
    assert "<svg" in out and "<path" in out and "currentColor" in out
    assert "<style>" in out and "body{color:#1D1D1F}" in out
    assert ".c{color:blue;}" in out or ".c{color:blue}" in out
    assert ".a{" not in out and "position" not in lower
    # 危险声明被剥离，安全声明保留
    assert ".b{color:red}" in out
    assert "花友共建" in out and "粗体" in out
    # 空输入 / 纯空白
    assert footer_html.sanitize_footer_html("   ") == ""
    assert footer_html.sanitize_footer_html(None) == ""


def test_footer_html_saved_rendered_and_reset(client, env):
    _insert_user("g14i-admin-foot@example.com", role="admin")
    _insert_user("g14i-user-foot@example.com")
    admin = _client_as(client.app, "g14i-admin-foot@example.com")
    user = _client_as(client.app, "g14i-user-foot@example.com")
    anon = TestClient(client.app)

    # 设置页：橙色安全提示 + 多行 HTML 代码框
    settings_html = admin.get("/app/settings").text
    # Gate 17A：页脚卡片归入「站点 → 站点信息」
    assert 'id="siteInfoCard"' in settings_html and "foot-warn" in settings_html
    assert "需要具备基础 HTML / CSS 知识" in settings_html
    assert "<textarea" in settings_html.split('id="siteInfoCard"')[1][:4000]
    assert "data-open-donate" in settings_html

    html_footer = (
        '<div class="my-foot" style="color:#6E6E73;font-size:12px">'
        '星空助手 · 花友共建 · <a href="https://example.com" target="_blank">官网</a> · '
        '<a href="#" data-open-donate>赞赏支持</a>'
        '<script>alert("xss")</script><img src=x onerror=alert(1)></div>'
        '<style>.my-foot a{color:#0071E3}</style>'
    )
    saved = admin.patch("/api/v1/admin/settings", json={"custom_footer_text": html_footer})
    assert saved.status_code == 200, saved.text
    stored = saved.json()["settings"]["custom_footer_text"]
    assert "<script" not in stored.lower() and "onerror" not in stored.lower()
    assert "<div class=\"my-foot\" style=\"color:#6E6E73;font-size:12px\">" in stored
    assert ".my-foot a{color:#0071E3}" in stored

    # 控制台页 / 公开页实时渲染（HTML 生效，不被转义；无脚本 / 无事件属性）
    for page in (user.get("/app/status").text, anon.get("/manual").text):
        foot = page[page.index('class="site-foot"'):page.index("</footer>")]
        assert 'class="my-foot"' in foot and "花友共建" in foot
        assert "data-open-donate" in foot
        assert "<script" not in foot.lower() and "onerror" not in foot.lower()
        assert "&lt;div" not in foot
        assert 'id="siteFootDefault" hidden' in foot
    about_page = anon.get("/about").text
    about_foot = about_page[about_page.index('class="about-foot"'):about_page.index("</footer>")]
    assert 'class="my-foot"' in about_foot and "花友共建" in about_foot
    assert "data-open-donate" in about_foot and "<script" not in about_foot.lower()

    # 非管理员不可写入
    assert user.patch("/api/v1/admin/settings",
                      json={"custom_footer_text": "<b>x</b>"}).status_code == 403

    # 超长拒绝
    assert admin.patch("/api/v1/admin/settings",
                       json={"custom_footer_text": "x" * 8001}).status_code == 400

    # 留空恢复默认页脚
    reset = admin.patch("/api/v1/admin/settings", json={"custom_footer_text": ""})
    assert reset.status_code == 200
    restored = user.get("/app/status").text
    foot2 = restored[restored.index('class="site-foot"'):restored.index("</footer>")]
    assert 'class="my-foot"' not in foot2
    assert 'id="siteFootCustom" hidden' in foot2
    assert "使用手册" in foot2 and "仅供个人使用" in foot2


# ================================================================ 4) show_manual_nav 开关
def test_show_manual_nav_toggle(client, env):
    uid = _insert_user("g14i-nav@example.com")
    assert user_settings.DEFAULTS["show_manual_nav"] is True
    assert user_settings.show_manual_nav(uid) is True
    c = _client_as(client.app, "g14i-nav@example.com")

    page = c.get("/app/status").text
    assert 'id="railManualLink"' in page
    # 设置页「界面显示」抽屉包含使用手册开关（仅开关本体可点）
    settings_html = c.get("/app/settings").text
    assert 'id="u-show-manual"' in settings_html
    assert 'for="u-show-manual"' in settings_html
    display_start = settings_html.index('id="displayCard"')
    display_end = settings_html.find('id="panelSite"')
    display_block = settings_html[display_start:(display_end if display_end > display_start else len(settings_html))]
    assert '<label class="setting-row"' not in display_block
    js = _text(STATIC / "settings.js")
    assert "'u-show-manual': 'show_manual_nav'" in js
    assert "applySidebarManual" in js
    assert "u-show-manual" in js and "paintUserSummaries" in js

    patched = c.patch("/api/v1/settings/user", json={"show_manual_nav": False}).json()
    assert patched["ok"] is True and patched["settings"]["show_manual_nav"] is False
    hidden = c.get("/app/status").text
    assert 'id="railManualLink"' not in hidden
    # 关闭侧边栏入口后：页脚仍保留 /manual 入口，直接访问 /manual 仍 200
    assert 'href="/manual"' in hidden
    assert c.get("/manual").status_code == 200
    # 其它用户的侧边栏不受影响（管理员账号仍显示「使用手册」）
    _insert_user("g14i-admin-nav2@example.com", role="admin")
    admin_c = _client_as(client.app, "g14i-admin-nav2@example.com")
    assert 'id="railManualLink"' in admin_c.get("/app/status").text
    c.patch("/api/v1/settings/user", json={"show_manual_nav": True})
    assert 'id="railManualLink"' in c.get("/app/status").text


# ================================================================ 5) 聊天禁言体系
def _chat_setup(client):
    admin_id = _insert_user("g14i-admin-chat@example.com", role="admin")
    user_id = _insert_user("g14i-user-chat@example.com")
    anon_id = _insert_user("g14i-user-chat2@example.com")
    admin = _client_as(client.app, "g14i-admin-chat@example.com")
    user = _client_as(client.app, "g14i-user-chat@example.com")
    other = _client_as(client.app, "g14i-user-chat2@example.com")
    return admin_id, user_id, anon_id, admin, user, other


def test_chat_mute_lifecycle_and_visibility(client, env):
    admin_id, user_id, _other_id, admin, user, other = _chat_setup(client)

    # 普通用户视角名片保持不变（不含禁言 / 管理员字段）
    card_user_view = other.get(f"/api/v1/chat/member-card/{user_id}?room=group:global").json()["card"]
    for key in ("email", "can_mute", "mute", "muted", "ban", "total_down_bytes"):
        assert key not in card_user_view
    assert card_user_view["can_dm"] is True
    # 管理员视角：新增禁言字段
    card_admin = admin.get(f"/api/v1/chat/member-card/{user_id}?room=group:global").json()["card"]
    assert card_admin["can_mute"] is True and card_admin["muted"] is False
    assert card_admin["mute"]["muted"] is False

    # 普通用户无权禁言；禁止禁言管理员；非法时长
    assert user.post(f"/api/v1/admin/users/{admin_id}/mute",
                     json={"duration": "10m", "reason": "x"}).status_code == 403
    r_admin = admin.post(f"/api/v1/admin/users/{admin_id}/mute",
                         json={"duration": "10m", "reason": "x"})
    assert r_admin.status_code == 400 and "禁止禁言管理员" in r_admin.json()["msg"]
    assert admin.post(f"/api/v1/admin/users/{user_id}/mute",
                      json={"duration": "bogus", "reason": "x"}).status_code == 400
    assert admin.post("/api/v1/admin/users/999999/mute",
                      json={"duration": "10m", "reason": "x"}).status_code == 400

    # 禁言 10 分钟 + 原因
    before = db.now()
    res = admin.post(f"/api/v1/admin/users/{user_id}/mute",
                     json={"duration": "10m", "reason": "刷屏灌水"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["mute"]["muted"] is True
    assert body["mute"]["muted_until"] - before >= 595
    row = db.q1("SELECT * FROM users WHERE id = ?", (user_id,))
    assert int(row["muted_until"]) > before and row["mute_reason"] == "刷屏灌水"
    assert "刷屏灌水" in body.get("msg", "") or "已禁言" in body.get("msg", "")

    # 名片显示已禁言 + 文案
    card_admin = admin.get(f"/api/v1/chat/member-card/{user_id}?room=group:global").json()["card"]
    assert card_admin["muted"] is True
    assert "刷屏灌水" in card_admin["mute_text"] and "禁言" in card_admin["mute_text"]

    # 发言被拦截（HTTP 403 + code=muted + 原因），且不落库
    before_count = int(db.q1("SELECT COUNT(*) AS n FROM chat_messages")["n"])
    blocked = user.post("/api/v1/chat/rooms/group:global/messages",
                        json={"msg_type": "text", "content": "禁言中还能发吗"})
    assert blocked.status_code == 403
    j = blocked.json()
    assert j["ok"] is False and j["code"] == "muted"
    assert "禁言" in j["msg"] and "刷屏灌水" in j["msg"]
    assert j["mute"]["muted"] is True
    assert int(db.q1("SELECT COUNT(*) AS n FROM chat_messages")["n"]) == before_count

    # 被禁言不影响其它功能（状态页、未读接口照常可用）
    assert user.get("/app/status").status_code == 200
    assert user.get("/api/v1/chat/unread").status_code == 200
    # 会话列表返回 me.mute 供前端显示提示条
    rooms = user.get("/api/v1/chat/rooms").json()
    assert rooms["me"]["muted"] is True and "刷屏灌水" in rooms["me"]["mute_text"]

    # 永久禁言
    perm = admin.post(f"/api/v1/admin/users/{user_id}/mute",
                      json={"duration": "permanent", "reason": "恶意骚扰"}).json()
    assert perm["mute"]["permanent"] is True
    assert int(perm["mute"]["muted_until"]) == -1
    assert "永久禁言" in perm["mute_text"] or "永久禁言" in perm["mute"]["mute_text"]
    perm_block = user.post("/api/v1/chat/rooms/group:global/messages",
                           json={"msg_type": "text", "content": "hi"})
    assert perm_block.status_code == 403 and "永久禁言" in perm_block.json()["msg"]

    # 解除禁言 → 立即恢复发言
    unmuted = admin.post(f"/api/v1/admin/users/{user_id}/unmute", json={})
    assert unmuted.status_code == 200 and unmuted.json()["mute"]["muted"] is False
    row = db.q1("SELECT * FROM users WHERE id = ?", (user_id,))
    assert int(row["muted_until"]) == 0 and row["mute_reason"] == ""
    ok_send = user.post("/api/v1/chat/rooms/group:global/messages",
                        json={"msg_type": "text", "content": "解除禁言后的正常发言"})
    assert ok_send.status_code == 200, ok_send.text


def test_chat_mute_expires_automatically(client, env):
    admin_id, user_id, _o, admin, user, _other = _chat_setup(client)
    res = admin.post(f"/api/v1/admin/users/{user_id}/mute",
                     json={"duration": "10m", "reason": "刷屏灌水"})
    assert res.status_code == 200
    # 把解禁时间改到过去，模拟到期
    db.ex("UPDATE users SET muted_until = ? WHERE id = ?", (db.now() - 5, user_id))
    sent = user.post("/api/v1/chat/rooms/group:global/messages",
                     json={"msg_type": "text", "content": "到期后自动恢复发言"})
    assert sent.status_code == 200, sent.text
    row = db.q1("SELECT muted_until, mute_reason FROM users WHERE id = ?", (user_id,))
    assert int(row["muted_until"]) == 0 and row["mute_reason"] == ""
    assert db.q1("SELECT 1 FROM audit_log WHERE action = 'user.mute.expire'") is not None


def test_chat_mute_ws_push_and_ws_send(client, env):
    admin_id, user_id, _o, admin, user, _other = _chat_setup(client)
    with user.websocket_connect("/ws/chat") as ws:
        hello = json.loads(ws.receive_text())
        assert hello["type"] == "hello" and hello["muted"] is False
        # 管理员禁言 → WS 实时推送 muted 事件
        res = admin.post(f"/api/v1/admin/users/{user_id}/mute",
                         json={"duration": "1h", "reason": "不当言论"})
        assert res.status_code == 200
        pushed = json.loads(ws.receive_text())
        assert pushed["type"] == "muted"
        assert pushed["mute"]["muted"] is True and "不当言论" in pushed["mute_text"]
        # WS 发送通道同样校验禁言
        ws.send_text(json.dumps({"type": "send", "room_key": "group:global", "content": "ws 发言"}))
        blocked = json.loads(ws.receive_text())
        assert blocked["type"] == "muted" and "禁言" in blocked["msg"]
        # 解除禁言 → 推送 unmuted
        admin.post(f"/api/v1/admin/users/{user_id}/unmute", json={})
        unmuted = json.loads(ws.receive_text())
        assert unmuted["type"] == "unmuted"
        # 解除后 WS 发送成功并回传 message 广播
        ws.send_text(json.dumps({"type": "send", "room_key": "group:global", "content": "ws 恢复发言"}))
        frame = json.loads(ws.receive_text())
        assert frame["type"] == "message" and frame["message"]["content"] == "ws 恢复发言"


def test_chat_ui_mute_modal_and_composer_scripts():
    html = _text(TEMPLATES / "chat.html")
    js = _text(STATIC / "chat.js")
    for token in ('id="chatMuteBar"', 'id="chatMuteModal"', 'data-mute-duration="10m"',
                  'data-mute-duration="1h"', 'data-mute-duration="1d"', 'data-mute-duration="7d"',
                  'data-mute-duration="permanent"', 'data-mute-reason="刷屏灌水"',
                  'data-mute-reason="不当言论"', 'id="chatMuteReason"', 'id="chatMuteOk"'):
        assert token in html, f"聊天页缺少禁言控件 {token}"
    # 成员卡片：管理员红色按钮改为禁言 / 解除禁言；不再出现封禁按钮
    assert "data-card-mute" in js and "data-card-unmute" in js
    assert "data-card-ban" not in js and "data-card-unban" not in js
    assert ">禁言</button>" in js or "'禁言</button>'" in js
    assert "解除禁言" in js
    # 禁言提示条：原因 + 倒计时 + 禁用输入区
    assert "function applyMute" in js and "function paintMute" in js
    assert "chatMuteBar" in js and "input.disabled = true" in js
    assert "解禁倒计时" in js and "永久禁言" in js
    assert "data.type === 'muted'" in js and "data.type === 'unmuted'" in js


# ================================================================ 6) 防刷屏限频
def test_text_rate_limit_duplicate_and_admin_exempt(client, env):
    admin_id, user_id, _o, admin, user, other = _chat_setup(client)
    # 管理员豁免：连续 8 条不同内容全部成功
    for i in range(8):
        r = admin.post("/api/v1/chat/rooms/group:global/messages",
                       json={"msg_type": "text", "content": f"管理员广播 {i}"})
        assert r.status_code == 200, r.text
    # 普通用户：10 秒内 5 条成功，第 6 条被限频（429 + 友好提示 + Retry-After）
    for i in range(5):
        r = user.post("/api/v1/chat/rooms/group:global/messages",
                      json={"msg_type": "text", "content": f"普通发言第 {i} 条"})
        assert r.status_code == 200, r.text
    limited = user.post("/api/v1/chat/rooms/group:global/messages",
                        json={"msg_type": "text", "content": "第六条应该被限频"})
    assert limited.status_code == 429
    j = limited.json()
    assert j["ok"] is False and "发言过快，请稍等" in j["msg"] and "秒后再试" in j["msg"]
    assert int(j["retry_after"]) >= 1
    assert limited.headers.get("Retry-After")

    # 重复内容刷屏拦截（另一个普通用户，3 次相同内容）
    for _ in range(2):
        r = other.post("/api/v1/chat/rooms/group:global/messages",
                       json={"msg_type": "text", "content": "完全相同的刷屏内容"})
        assert r.status_code == 200, r.text
    dup = other.post("/api/v1/chat/rooms/group:global/messages",
                     json={"msg_type": "text", "content": "完全相同的刷屏内容"})
    assert dup.status_code == 429
    assert "相同内容" in dup.json()["msg"]


def test_rate_limit_thresholds_configurable(client, env):
    _admin_id, _user_id, _o, admin, user, _other = _chat_setup(client)
    saved = admin.patch("/api/v1/admin/settings",
                        json={"chat_rate_text_10s": 2, "chat_rate_text_min": 100})
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["chat_rate_text_10s"] == 2
    assert saved.json()["settings"]["chat_rate_text_min"] == 100
    for i in range(2):
        assert user.post("/api/v1/chat/rooms/group:global/messages",
                         json={"msg_type": "text", "content": f"阈值测试 {i}"}).status_code == 200
    third = user.post("/api/v1/chat/rooms/group:global/messages",
                      json={"msg_type": "text", "content": "阈值测试 第三条"})
    assert third.status_code == 429
    # 非法阈值被拒
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_rate_text_10s": 0}).status_code == 400
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_rate_text_min": 999}).status_code == 400
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_image_max_mb": 11}).status_code == 400


# ================================================================ 7) 图片上传严格校验
def test_upload_rejects_non_images_and_oversize(client, env):
    _admin_id, _user_id, _o, admin, user, _other = _chat_setup(client)
    # 伪造 .jpg 后缀的文本 / SVG / ZIP / PDF / HTML / 假 PNG 魔数
    bad_cases = [
        ("photo.jpg", b"just plain text not an image", "image/jpeg"),
        ("x.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
         "image/svg+xml"),
        ("pic.png", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', "image/png"),
        ("file.jpg", b"PK\x03\x04" + b"0" * 100, "image/jpeg"),
        ("doc.png", b"%PDF-1.7\n%not-an-image", "image/png"),
        ("page.jpg", b"<html><body>hi</body></html>", "image/jpeg"),
        ("fake.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, "image/png"),
        ("video.jpg", b"\x00\x00\x00\x18ftypmp42" + b"0" * 100, "image/jpeg"),
    ]
    for name, data, mime in bad_cases:
        r = user.post("/api/v1/chat/upload", files={"file": (name, data, mime)})
        assert r.status_code == 400, f"{name} 应被拒绝：{r.status_code} {r.text}"
        assert r.json()["ok"] is False
    # 超过默认 5MB：流式读取超限 → 413，提示含 5MB
    big = user.post("/api/v1/chat/upload", files={
        "file": ("big.png", b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024 + 1024), "image/png")})
    assert big.status_code == 413
    assert "5MB" in big.json()["msg"]

    # 全部合法格式（PNG / JPEG / WEBP / GIF）可上传（管理员豁免图片频率）
    def fmt_bytes(fmt: str) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (24, 24), (10, 120, 200)).save(buf, format=fmt)
        return buf.getvalue()

    for fmt, mime, ext in (("PNG", "image/png", "png"), ("JPEG", "image/jpeg", "jpg"),
                           ("WEBP", "image/webp", "webp"), ("GIF", "image/gif", "gif")):
        r = admin.post("/api/v1/chat/upload",
                       files={"file": (f"ok.{ext}", fmt_bytes(fmt), mime)})
        assert r.status_code == 200, f"{fmt} 应可上传：{r.text}"
        assert r.json()["media_mime"] in {"image/png", "image/jpeg"}

    # 上限可在系统设置 1~10MB 调整
    assert admin.patch("/api/v1/admin/settings", json={"chat_image_max_mb": 1}).status_code == 200
    assert chat_guard.image_max_bytes() == 1 * 1024 * 1024
    noise = _noise_png(900, 900)
    if len(noise) < 1024 * 1024 + 100:
        noise = noise + b"\x00" * (1024 * 1024 + 100 - len(noise))
    over = admin.post("/api/v1/chat/upload", files={"file": ("over.png", noise, "image/png")})
    assert over.status_code == 413 and "1MB" in over.json()["msg"]
    assert admin.patch("/api/v1/admin/settings", json={"chat_image_max_mb": 10}).status_code == 200
    assert chat_guard.image_max_bytes() == 10 * 1024 * 1024

    # 前端预检：accept 属性 + 类型/大小校验脚本
    html = _text(TEMPLATES / "chat.html")
    assert 'accept="image/jpeg,image/png,image/webp,image/gif"' in html
    js = _text(STATIC / "chat.js")
    assert "allowedImageTypes" in js and "imageMaxBytes" in js
    assert "仅支持 JPG / PNG / WEBP / GIF" in js and "图片不能超过" in js


def test_image_rate_limit_and_admin_exempt(client, env):
    _admin_id, _user_id, _o, admin, user, _other = _chat_setup(client)
    png = _png()
    for i in range(5):
        r = user.post("/api/v1/chat/upload", files={"file": (f"p{i}.png", png, "image/png")})
        assert r.status_code == 200, r.text
    blocked = user.post("/api/v1/chat/upload", files={"file": ("p6.png", png, "image/png")})
    assert blocked.status_code == 429
    assert "上传图片过快" in blocked.json()["msg"]
    # 管理员豁免图片频率
    for i in range(6):
        r = admin.post("/api/v1/chat/upload", files={"file": (f"a{i}.png", png, "image/png")})
        assert r.status_code == 200, r.text


# ================================================================ 8) 敏感词过滤
def test_sensitive_words_builtin_custom_toggle_and_audit(client, env):
    _admin_id, _user_id, _o, admin, user, _other = _chat_setup(client)

    builtin = user.post("/api/v1/chat/rooms/group:global/messages",
                        json={"msg_type": "text", "content": "代开发票请联系我"})
    assert builtin.status_code == 400
    assert builtin.json()["msg"] == "消息包含不合规内容，无法发送"
    audit = db.q1("SELECT * FROM audit_log WHERE action = 'chat.sensitive.block'")
    assert audit is not None and "代开发票" in audit["detail"]
    # 普通内容正常
    ok_msg = user.post("/api/v1/chat/rooms/group:global/messages",
                       json={"msg_type": "text", "content": "今天花园收成不错"})
    assert ok_msg.status_code == 200

    # 自定义词库（每行一词，# 注释忽略）
    saved = admin.patch("/api/v1/admin/settings",
                        json={"chat_sensitive_words": "自定义违禁词甲\n# 这是一行注释\n坏词乙"})
    assert saved.status_code == 200
    for text in ("这里包含自定义违禁词甲", "出现坏词乙了"):
        r = admin.post("/api/v1/chat/rooms/group:global/messages",
                       json={"msg_type": "text", "content": text})
        assert r.status_code == 400 and "不合规" in r.json()["msg"]
    assert "自定义违禁词甲" in chat_guard.sensitive_words()
    assert "这是一行注释" not in chat_guard.sensitive_words()
    # 关闭开关后放行
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_sensitive_enabled": False}).status_code == 200
    allowed = user.post("/api/v1/chat/rooms/group:global/messages",
                        json={"msg_type": "text", "content": "自定义违禁词甲 现在可以发了"})
    assert allowed.status_code == 200, allowed.text


# ================================================================ 9) 图片内容审核
def _enable_vlm_and_moderation(admin, monkeypatch, *, mode="vlm", fail_policy="block"):
    saved = admin.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True,
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "vlm_model": "glm-4v-flash",
        "vlm_api_key": "sk-g14i-test-key",
        "chat_image_moderation_enabled": True,
        "chat_image_moderation_mode": mode,
        "chat_image_moderation_fail_policy": fail_policy,
        "chat_nsfw_base_url": "https://nsfw.example.test/moderate",
        "chat_nsfw_api_key": "sk-g14i-test-key",
        "chat_nsfw_threshold": 0.6,
        "chat_nsfw_api_format": "json",
    })
    assert saved.status_code == 200, saved.text
    return saved


def _vlm_response(safe: bool, reason: str = "") -> dict:
    content = json.dumps({"safe": safe, "reason": reason}, ensure_ascii=False)
    return {"choices": [{"message": {"content": content}}], "model": "glm-4v-flash"}


def test_image_moderation_vlm_blocks_and_passes(client, env, monkeypatch):
    _admin_id, user_id, _o, admin, user, other = _chat_setup(client)
    _enable_vlm_and_moderation(admin, monkeypatch, mode="vlm")
    png = _png(64, 64)

    # 视觉模型判定不合规 → 上传被拒，不落盘、不入库、不广播
    monkeypatch.setattr("sfa_web.cloud_vlm.complete",
                        lambda endpoint, body, **kw: _vlm_response(False, "疑似违规内容"))
    media_dir = chat.media_dir()
    files_before = sorted(p.name for p in media_dir.rglob("*")) if media_dir.exists() else []
    count_before = int(db.q1("SELECT COUNT(*) AS n FROM chat_messages")["n"])
    blocked = user.post("/api/v1/chat/upload", files={"file": ("porn.png", png, "image/png")})
    assert blocked.status_code == 400
    assert blocked.json()["msg"] == "图片未通过安全审核，禁止发布违规内容"
    assert len(list(db.q("SELECT id FROM chat_messages"))) == count_before
    files_after = sorted(p.name for p in media_dir.rglob("*")) if media_dir.exists() else []
    assert files_after == files_before, "被拦截的图片不得落盘"
    audit = db.q1("SELECT * FROM audit_log WHERE action = 'chat.image.blocked'")
    assert audit is not None and "vlm" in audit["detail"]

    # 判定安全 → 正常上传、入库、群成员可见
    monkeypatch.setattr("sfa_web.cloud_vlm.complete",
                        lambda endpoint, body, **kw: _vlm_response(True, "正常游戏截图"))
    passed = user.post("/api/v1/chat/upload", files={"file": ("ok.png", png, "image/png")})
    assert passed.status_code == 200, passed.text
    data = passed.json()
    sent = user.post("/api/v1/chat/rooms/group:global/messages", json={
        "msg_type": "image", "media_key": data["media_key"],
        "media_storage": data["media_storage"], "media_mime": data["media_mime"]})
    assert sent.status_code == 200
    media = other.get(f"/api/v1/chat/media/{data['media_key']}")
    assert media.status_code == 200 and media.headers["content-type"].startswith("image/")


def test_image_moderation_external_config_and_fail_policy(client, env, monkeypatch):
    _admin_id, _user_id, _o, admin, user, _other = _chat_setup(client)
    _enable_vlm_and_moderation(admin, monkeypatch, mode="external", fail_policy="block")
    settings = admin.get("/api/v1/admin/settings").json()["settings"]
    assert settings["chat_image_moderation_mode"] == "external"
    assert settings["chat_image_moderation_fail_policy"] == "block"
    assert settings["chat_nsfw_has_api_key"] is True
    # API Key 加密存储 + 掩码回显 + 留空保持
    raw = db.q1("SELECT value FROM system_settings WHERE key = ?", ("chat_nsfw_api_key",))
    assert str(raw["value"]).startswith("enc:v1:")
    assert "chat_nsfw_api_key" not in settings
    kept = admin.patch("/api/v1/admin/settings", json={"chat_nsfw_api_key": ""}).json()["settings"]
    assert kept["chat_nsfw_has_api_key"] is True
    again = db.q1("SELECT value FROM system_settings WHERE key = ?", ("chat_nsfw_api_key",))
    assert str(again["value"]) == str(raw["value"])
    # 校验
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_nsfw_base_url": "ftp://x"}).status_code == 400
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_nsfw_api_format": "xml"}).status_code == 400
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_nsfw_threshold": 1.5}).status_code == 400
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_image_moderation_fail_policy": "nope"}).status_code == 400
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_image_moderation_mode": "nope"}).status_code == 400

    png = _png(48, 48)
    # 模式 B：外部接口判定不合规 → 拦截
    monkeypatch.setattr(chat_guard, "_external_verdict", lambda data, mime: (False, "nsfw score 0.92"))
    blocked = user.post("/api/v1/chat/upload", files={"file": ("bad.png", png, "image/png")})
    assert blocked.status_code == 400
    assert blocked.json()["msg"] == "图片未通过安全审核，禁止发布违规内容"

    # 审核异常兜底：block → 保守拦截
    def boom(data, mime):
        raise RuntimeError("审核接口网络异常")

    monkeypatch.setattr(chat_guard, "_external_verdict", boom)
    strict = user.post("/api/v1/chat/upload", files={"file": ("x.png", png, "image/png")})
    assert strict.status_code == 400 and "保守拦截" in strict.json()["msg"]
    assert db.q1("SELECT * FROM audit_log WHERE action = 'chat.image.moderation.error'") is not None

    # 审核异常兜底：allow → 放行并记录审计
    assert admin.patch("/api/v1/admin/settings",
                       json={"chat_image_moderation_fail_policy": "allow"}).status_code == 200
    allowed = user.post("/api/v1/chat/upload", files={"file": ("y.png", png, "image/png")})
    assert allowed.status_code == 200, allowed.text

    # 外部响应解析兼容 safe / nsfw / score
    assert chat_guard._verdict_from_payload({"safe": False, "reason": "x"}, 0.6) == (False, "x")
    assert chat_guard._verdict_from_payload({"nsfw": True}, 0.6)[0] is False
    assert chat_guard._verdict_from_payload({"score": 0.9}, 0.6)[0] is False
    assert chat_guard._verdict_from_payload({"score": 0.1}, 0.6)[0] is True
    assert chat_guard._verdict_from_payload({"nsfw_score": 92}, 0.6)[0] is False
    assert chat_guard._verdict_from_payload({"foo": 1}, 0.6) is None


def test_image_moderation_test_endpoint_and_ui(client, env, monkeypatch):
    _insert_user("g14i-admin-mod@example.com", role="admin")
    admin = _client_as(client.app, "g14i-admin-mod@example.com")
    # 未启用/未配置 vlm、外部接口也未配置 → 测试接口返回可读失败
    r = admin.post("/api/v1/admin/settings/chat-image-moderation/test", json={})
    assert r.status_code == 400
    # mock 视觉模型判定 → 测试成功
    monkeypatch.setattr("sfa_web.cloud_vlm.complete",
                        lambda endpoint, body, **kw: _vlm_response(True, "安全"))
    admin.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True, "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "vlm_model": "glm-4v-flash", "vlm_api_key": "/api/v1/settings/user",
        "chat_image_moderation_mode": "vlm",
    })
    ok = admin.post("/api/v1/admin/settings/chat-image-moderation/test", json={"mode": "vlm"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is False or ok.json()["safe"] is True
    # 非管理员无权限
    _insert_user("g14i-user-mod@example.com")
    user = _client_as(client.app, "g14i-user-mod@example.com")
    assert user.post("/api/v1/admin/settings/chat-image-moderation/test",
                     json={}).status_code == 403

    # 设置页抽屉与脚本
    html = _text(TEMPLATES / "settings.html")
    js = _text(STATIC / "settings.js")
    for token in ('id="chatSafetyBlock"', 'id="a-chat-rate-text10"', 'id="a-chat-rate-textmin"',
                  'id="a-chat-rate-image"', 'id="a-chat-image-maxmb"', 'id="a-chat-sensitive"',
                  'id="a-chat-sensitive-words"', 'id="a-chat-mod-enabled"', 'id="a-chat-mod-mode"',
                  'id="a-chat-mod-fail"', 'id="a-chat-nsfw-base"', 'id="a-chat-nsfw-key"',
                  'id="a-chat-nsfw-format"', 'id="a-chat-nsfw-threshold"',
                  'id="btn-test-image-moderation"'):
        assert token in html, f"设置页缺少聊天安全控件 {token}"
    block = html[html.index('id="chatSafetyBlock"'):]
    assert '<label class="setting-row"' not in block  # 开关仅本体可切换
    assert 'label class="toggle" for="a-chat-sensitive"' in block
    assert 'label class="toggle" for="a-chat-mod-enabled"' in block
    assert "paintChatSafety" in js and "testImageModeration" in js
    assert "chat_image_moderation_enabled" in js and "chat_nsfw_api_key" in js


# ================================================================ 10) 赞赏支持弹窗绑定
def test_donate_modal_binding_and_custom_footer_trigger(client, env):
    site_ui = _text(STATIC / "site-ui.js")
    base = _text(TEMPLATES / "base.html")
    assert "#btnDonateOpen" in site_ui or "btnDonateOpen" in site_ui
    assert "data-open-donate" in site_ui
    assert "donateModal" in site_ui
    assert 'id="btnDonateOpen"' in base and 'id="donateModal"' in base
    # 绑定逻辑：点击按钮 / 自定义页脚元素 → 显示弹窗；× / 空白 / Esc → 关闭
    seg = site_ui[site_ui.index("Gate 14I：赞赏支持弹窗"):site_ui.index("Gate 11B：? 图标即时气泡")]
    assert "donateModal.hidden = false" in seg
    assert "donateModal.hidden = true" in seg
    assert "closest('[data-open-donate]')" in seg
    assert "Escape" in seg
