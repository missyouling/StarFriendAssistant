"""Gate 14H：5 项高频体验修复 + Apple 风公开项目介绍页 /about + 视觉模型主备自动兜底。

覆盖：
  1. 生成邀请码成功后自动关闭弹窗 + 刷新 + Toast（前端脚本断言）；
  2. 侧边栏「聊天交流」与「运行日志」之间新增「使用手册」/manual；已登录态手册页有「返回控制台」胶囊按钮；
  3. 侧边栏未读红点不再被 WebSocket hello 帧误清零（hello 下发 total，前端兼容 total_unread）；
  4. 聊天表情面板：选中表情 / 点击外部失焦 / Esc 均自动收起（脚本断言）；
  5. 系统设置「站点页脚」自定义文案：校验、保存、XSS 处理、留空恢复默认、控制台页与公开页实时生效；
  6. /about 免登录 200（维护期间同样放行）、6 大板块 + 4 大核心价值、致敬原项目 GitHub 链接、
     配图全部为本地 showcase WebP 且文件存在、登录/注册页有入口；灯箱脚本与样式存在；
  7. 视觉模型主备兜底：主模型成功不调备用；超时/429/500/空结果自动切换备用并写日志；
     备用未启用直接返回主模型失败；备用 Key 加密存储 / 留空保留 / 掩码回显；
     连通性测试接口按 target=primary|fallback 独立探测；farm_core 视觉客户端同样主备兜底。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import cloud_vlm, config, db, maintenance, nicknames, security, system_settings
from sfa_web.farm_core import seedbar_calibration

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
SHOWCASE = STATIC / "showcase"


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


# ================================================================ 1) 邀请码弹窗自动关闭 + Toast
def test_invite_modal_auto_close_and_toast_script():
    # Gate 17A：邀请码管理迁至独立页，脚本为 invites.js、页面为 invites.html
    js = _text(STATIC / "invites.js")
    html = _text(TEMPLATES / "invites.html")
    # 成功分支：关闭弹窗 → 弹 Toast → 刷新列表（loadInvites 内部同时刷新 KPI）
    seg_start = js.index("function createInvites()")
    seg = js[seg_start:seg_start + 2200]
    assert "closeInviteModal();" in seg
    assert "showToast(" in seg
    assert "loadInvites();" in seg
    # 成功后才关闭：关闭调用必须位于 !d.ok 提前 return 之后
    assert seg.index("if (!d.ok)") < seg.index("closeInviteModal();")
    # 轻量 Toast 节点与实现存在
    assert 'id="sfaToast"' in html
    assert "function showToast(" in js


# ================================================================ 2) 侧边栏「使用手册」位置 + 手册返回控制台
def test_sidebar_manual_link_between_chat_and_logs(client, env):
    user_id = _insert_user("g14h-nav@example.com")
    assert user_id > 0
    c = _client_as(client.app, "g14h-nav@example.com")
    page = c.get("/app/status")
    assert page.status_code == 200
    html = page.text
    chat_pos = html.index('id="railChatLink"')
    manual_pos = html.index('id="railManualLink"')
    logs_pos = html.index('href="/app/logs"')
    assert chat_pos < manual_pos < logs_pos, "使用手册应位于聊天交流与运行日志正中间"
    assert 'href="/manual"' in html[manual_pos - 60:manual_pos + 120]
    # 管理员同样可见
    _insert_user("g14h-admin-nav@example.com", role="admin")
    admin = _client_as(client.app, "g14h-admin-nav@example.com")
    admin_html = admin.get("/app/status").text
    assert admin_html.index('id="railChatLink"') < admin_html.index('id="railManualLink"') \
        < admin_html.index('href="/app/logs"')
    # 已登录态 /manual 顶部有清晰的「返回控制台」胶囊按钮
    manual = c.get("/manual")
    assert manual.status_code == 200
    m = manual.text
    assert 'id="manualBackConsole"' in m and "返回控制台" in m
    assert m.index('id="manualBackConsole"') < m.index('id="manualToc"')
    # 匿名访问手册不显示返回控制台 CTA（仍是登录入口）
    anon = TestClient(client.app).get("/manual")
    assert anon.status_code == 200
    assert 'id="manualBackConsole"' not in anon.text


# ================================================================ 3) 未读红点：hello 帧不再误清零
def test_chat_unread_hello_total_stable(client, env):
    admin_id = _insert_user("g14h-admin-chat@example.com", role="admin")
    user_id = _insert_user("g14h-user-chat@example.com")
    sender = _client_as(client.app, "g14h-user-chat@example.com")
    admin = _client_as(client.app, "g14h-admin-chat@example.com")

    # 普通用户给管理员发一条私聊 → 管理员未读 +1
    sent = sender.post(f"/api/v1/chat/rooms/dm:{user_id}/messages",
                       json={"msg_type": "text", "content": "g14h 未读红点回归"})
    assert sent.status_code == 200, sent.text
    assert sent.json()["ok"] is True

    unread = admin.get("/api/v1/chat/unread")
    assert unread.status_code == 200
    total = int(unread.json()["total"])
    assert total >= 1
    assert admin_id != user_id

    # WS hello 帧同时带 total 与 total_unread，且与 REST 未读一致（修复前只有 total_unread → 红点被清零）
    with admin.websocket_connect("/ws/chat") as ws:
        frame = json.loads(ws.receive_text())
        assert frame["type"] == "hello"
        assert frame["total"] == total
        assert frame["total_unread"] == total

    # 前端脚本兼容两种字段，且只在字段存在时才重绘
    badge_js = _text(STATIC / "chat-badge.js")
    assert "data.total_unread" in badge_js
    assert "if (total !== undefined && total !== null) { paint(total); }" in badge_js
    assert "{total_unread} from hello" not in badge_js
    # 非聊天页也加载 chat-badge.js（登录态）
    page = sender.get("/app/status").text
    assert "/static/chat-badge.js" in page


# ================================================================ 4) 表情面板自动收起
def test_chat_emoji_panel_auto_hide():
    js = _text(STATIC / "chat.js")
    seg = js[js.index("function insertEmoji(emoji)"):]
    seg = seg[:seg.index("function closeMentionPop()")]
    assert "toggleEmoji(false);" in seg, "选中表情后应自动收起面板"
    # 点击面板外部（失焦）自动收起，且点击表情按钮本体不误收起
    doc_click = js[js.index("// Gate 14H：点击表情面板外部任意区域"):]
    doc_click = doc_click[:doc_click.index("document.addEventListener('keydown'")]
    assert "panel.contains(target)" in doc_click
    assert "btnChatEmoji" in doc_click
    assert "toggleEmoji(false);" in doc_click
    # Esc 分支保持可用
    assert "if ($('chatEmojiPanel') && !$('chatEmojiPanel').hidden) { toggleEmoji(false); }" in js


# ================================================================ 5) 自定义页脚
def test_custom_footer_validation_xss_and_live_render(client, env):
    _insert_user("g14h-admin-foot@example.com", role="admin")
    _insert_user("g14h-user-foot@example.com")
    admin = _client_as(client.app, "g14h-admin-foot@example.com")
    user = _client_as(client.app, "g14h-user-foot@example.com")

    # 设置页存在「站点页脚」折叠抽屉
    settings_html = admin.get("/app/settings").text
    # Gate 17A：页脚卡片归入「站点」Tab 的「站点信息」卡（赞赏码独立成卡）
    assert 'data-drawer="siteinfo"' in settings_html
    assert "站点信息" in settings_html and 'id="a-footer-text"' in settings_html
    assert 'data-drawer="donate"' in settings_html and 'id="a-donate-url"' in settings_html

    # 默认页脚（留空）沿用既有三链接
    default_user_page = user.get("/app/status").text
    assert "仅供个人使用" in default_user_page and 'href="/manual"' in default_user_page

    # Gate 14I：页脚升级为 HTML + CSS（自动安全清洗），超长（>8000 字符）仍拒绝
    too_long = admin.patch("/api/v1/admin/settings", json={"custom_footer_text": "x" * 8001})
    assert too_long.status_code == 400 and too_long.json()["ok"] is False
    xss = admin.patch("/api/v1/admin/settings",
                      json={"custom_footer_text": "<b>粗体</b><script>alert(1)</script>"})
    assert xss.status_code == 200
    cleaned = xss.json()["settings"]["custom_footer_text"]
    assert "<b>粗体</b>" in cleaned and "<script" not in cleaned.lower()

    # 合法纯文本（含 & 与引号）保存成功，控制台页与公开页实时读取，且做 HTML 转义
    payload = '花友 & "星空" · 联系：help@example.com'
    saved = admin.patch("/api/v1/admin/settings", json={"custom_footer_text": payload})
    assert saved.status_code == 200, saved.text
    assert "花友 &amp;" in saved.json()["settings"]["custom_footer_text"]
    assert system_settings.get("custom_footer_text") == saved.json()["settings"]["custom_footer_text"]

    console_html = user.get("/app/status").text
    footer = console_html[console_html.index('class="site-foot"'):console_html.index("</footer>")]
    assert 'class="site-foot-custom" id="siteFootCustom">' in footer
    assert "花友 &amp;" in footer
    assert "<script" not in footer.lower()
    # 自定义生效时：默认链接 span 隐藏
    assert 'id="siteFootDefault" hidden' in footer

    anon = TestClient(client.app)
    about_html = anon.get("/about").text
    assert "花友 &amp; " in about_html
    manual_html = anon.get("/manual").text
    assert "花友 &amp; " in manual_html

    # 登录页不读 base 页脚，但应静态安全（不含未转义明文注入点）
    login_html = anon.get("/login").text
    assert "<script>alert(1)</script>" not in login_html

    # 留空 → 恢复默认页脚
    reset = admin.patch("/api/v1/admin/settings", json={"custom_footer_text": ""})
    assert reset.status_code == 200
    assert reset.json()["settings"]["custom_footer_text"] == ""
    restored = user.get("/app/status").text
    foot2 = restored[restored.index('class="site-foot"'):restored.index("</footer>")]
    assert 'class="site-foot-custom" id="siteFootCustom" hidden></div>' in foot2
    assert 'class="site-foot-default" id="siteFootDefault">' in foot2
    assert "使用手册" in foot2 and "免责声明" in foot2 and "仅供个人使用" in foot2


# ================================================================ 6) /about 公开项目介绍页
def test_about_page_public_sections_and_assets(client, env):
    anon = TestClient(client.app)
    page = anon.get("/about")
    assert page.status_code == 200, page.text
    html = page.text
    assert "text/html" in page.headers["content-type"]

    # 6 大核心板块 + 4 大核心价值
    for marker in ('id="free"', 'id="experience"', 'id="channels"', 'id="invite"',
                   'id="safety"', 'id="roadmap"', 'id="origin"'):
        assert marker in html, f"/about 缺少板块 {marker}"
    for phrase in ("彻底脱离电脑", "云服务器免费托管", "纯公益 · 免费服务", "不收费、无广告、无套路",
                   "不索取任何账号密码", "端口严格内网隔离", "控制权完全在自己手中", "隐私数据最小化保护",
                   "花友", "自动种植", "实时监测", "双主题", "专属邀请码",
                   "通道 B", "FRP 助手", "通道 A", "鸿蒙星空助手专用客户端", "碎晶山",
                   "好友采集", "添加好友", "识别提质增效",
                   "站在巨人的肩膀上", "感谢原项目作者的开源奠基"):
        assert phrase in html, f"/about 缺少文案：{phrase}"

    # 致敬原项目：GitHub 链接真实（取自 README 上游），且带 GitHub SVG 图标
    assert 'href="https://github.com/weiv123/StarFriendAssistant"' in html
    assert 'id="tributeRepoLink"' in html
    assert "weiv123 / StarFriendAssistant" in html
    assert html.count('viewBox="0 0 16 16" width="18" height="18"') >= 1
    readme = _text(ROOT / "README.md")
    assert "https://github.com/weiv123/StarFriendAssistant" in readme

    # 配图：全部来自本地 /static/showcase/*.webp，且文件真实存在、非空
    refs = set(re.findall(r'/static/showcase/([a-z0-9\-]+\.webp)', html))
    assert len(refs) >= 10, f" showcase 配图引用过少：{sorted(refs)}"
    for name in sorted(refs):
        path = SHOWCASE / name
        assert path.is_file(), f"缺少配图 {name}"
        assert path.stat().st_size > 8 * 1024, f"配图过小：{name}"
    # 源码目录 15 张配图全部完成 WebP 转换
    assert len(list(SHOWCASE.glob("*.webp"))) == 15
    # 懒加载：除首屏关键图外均带 loading="lazy"
    assert html.count('loading="lazy"') >= 8
    # 灯箱：遮罩节点 + 样式 + 脚本
    assert 'id="aboutLightbox"' in html and 'id="aboutLightboxImg"' in html
    about_js = _text(STATIC / "about.js")
    assert "openLightbox" in about_js and "closeLightbox" in about_js
    assert "ev.key === 'Escape'" in about_js
    assert "about.css" in html and "about.js" in html
    # 顶部毛玻璃导航栏：锚点 + 主题切换 + 使用手册 + 胶囊「立即登录」
    assert 'id="aboutNav"' in html and 'id="aboutThemeToggle"' in html
    assert 'href="/manual"' in html
    assert "立即登录" in html and "primary-solid" in html
    # 零内联脚本 / 零外部 CDN
    assert "<script>" not in html and "onclick=" not in html
    assert "cdn." not in html.lower() and "https://fonts." not in html

    # 登录 / 注册页醒目入口
    for path_name in ("/login", "/register"):
        auth_html = anon.get(path_name).text
        assert 'id="authAboutLink"' in auth_html, f"{path_name} 缺少项目介绍入口"
        assert 'href="/about"' in auth_html
        assert "了解星空助手" in auth_html


def test_about_page_allowed_during_maintenance(client, env):
    maintenance.enable(1, resume_at="", message="Gate 14H 维护放行校验", notify=False)
    anon = TestClient(client.app)
    assert anon.get("/about").status_code == 200
    assert anon.get("/manual").status_code == 200
    # 未放行的业务页仍被拦到维护页
    blocked = anon.get("/app/status", follow_redirects=False)
    assert blocked.status_code in (302, 303, 503)


# ================================================================ 7) 视觉模型主备自动兜底
def _endpoint(**over):
    base = {
        "provider": "zhipu", "base_url": "https://primary.example/v4", "api_key": "sk-primary-1234",
        "model": "glm-4v-flash", "timeout": 10,
        "fallback": {"provider": "openai", "base_url": "https://fallback.example/v1",
                     "api_key": "sk-fallback-wxyz9876", "model": "gpt-4o-mini", "timeout": 15},
    }
    base.update(over)
    return base


BODY = {"model": "glm-4v-flash", "messages": [{"role": "user", "content": "ping"}]}
OK_RESP = {"choices": [{"message": {"content": "OK"}}], "model": "backup-vision"}


def test_cloud_vlm_primary_success_does_not_call_fallback(monkeypatch):
    calls = []

    def fake(endpoint, body, *, timeout=None):
        calls.append(endpoint["base_url"])
        return {"choices": [{"message": {"content": "OK"}}], "model": "glm-4v-flash"}

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake)
    logs = []
    data = cloud_vlm.complete(_endpoint(), BODY, log=logs.append)
    assert calls == ["https://primary.example/v4"]
    assert "_fallback_used" not in data
    assert logs == []


@pytest.mark.parametrize("error", [
    "网络请求失败：TimeoutError: timed out",
    "HTTP 429 余额不足 / 限频",
    "HTTP 500 internal error",
    "响应为空或不可解析",
])
def test_cloud_vlm_failover_on_primary_failure(monkeypatch, error):
    calls = []

    def fake(endpoint, body, *, timeout=None):
        calls.append(endpoint["base_url"])
        if "primary" in endpoint["base_url"]:
            raise cloud_vlm.CloudVlmError(error)
        return dict(OK_RESP)

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake)
    logs = []
    data = cloud_vlm.complete(_endpoint(), BODY, log=logs.append)
    assert calls == ["https://primary.example/v4", "https://fallback.example/v1"]
    assert data["_fallback_used"] is True
    assert data["model"] == "backup-vision"
    assert len(logs) == 1
    assert "主视觉模型调用失败" in logs[0] and "已切换备用模型兜底" in logs[0]
    assert "gpt-4o-mini" in logs[0]


def test_cloud_vlm_failover_on_empty_result(monkeypatch):
    """主模型 200 但 choice 内容为空 → validate 判为不可解析，切备用。"""

    def fake(endpoint, body, *, timeout=None):
        if "primary" in endpoint["base_url"]:
            return {"choices": [{"message": {"content": ""}}]}
        return dict(OK_RESP)

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake)

    def validate(resp):
        choices = resp.get("choices") or []
        return bool(choices and str(choices[0]["message"].get("content") or "").strip())

    logs = []
    data = cloud_vlm.complete(_endpoint(), BODY, validate=validate, log=logs.append)
    assert data["_fallback_used"] is True
    assert logs and "已切换备用模型兜底" in logs[0]


def test_cloud_vlm_without_fallback_returns_primary_failure(monkeypatch):
    calls = []

    def fake(endpoint, body, *, timeout=None):
        calls.append(endpoint["base_url"])
        raise cloud_vlm.CloudVlmError("HTTP 429 rate limited")

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake)
    # 备用未启用（fallback=None）
    with pytest.raises(cloud_vlm.CloudVlmError):
        cloud_vlm.complete(_endpoint(fallback=None), BODY)
    assert calls == ["https://primary.example/v4"]
    # 备用配置不完整同样视为未启用
    calls.clear()
    with pytest.raises(cloud_vlm.CloudVlmError):
        cloud_vlm.complete(_endpoint(fallback={"base_url": "https://f.example", "api_key": "",
                                               "model": "x"}), BODY)
    assert calls == ["https://primary.example/v4"]


def test_cloud_vlm_both_fail_reports_both(monkeypatch):
    def fake(endpoint, body, *, timeout=None):
        raise cloud_vlm.CloudVlmError("HTTP 503 down")

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake)
    with pytest.raises(cloud_vlm.CloudVlmError) as exc:
        cloud_vlm.complete(_endpoint(), BODY)
    assert "主备模型均失败" in str(exc.value)


def test_vision_fallback_settings_encrypt_mask_and_keep(client, env):
    _insert_user("g14h-admin-vlm@example.com", role="admin")
    admin = _client_as(client.app, "g14h-admin-vlm@example.com")

    # 主模型（存量智谱）原样可用；备用默认关闭
    settings = admin.get("/api/v1/admin/settings").json()["settings"]
    assert settings["vlm_enabled"] is False
    assert settings["vision_fallback_enabled"] is False
    assert settings["vision_fallback_timeout"] == 30
    assert "vision_fallback_api_key" not in settings
    assert settings["vision_fallback_has_api_key"] is False
    assert settings["vision_fallback_ready"] is False

    # 保存主模型 + 备用模型
    saved = admin.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True,
        "vlm_provider": "zhipu",
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "vlm_model": "glm-4v-flash",
        "vlm_api_key": "sk-primary-zhipu-5678",
        "vision_fallback_enabled": True,
        "vision_fallback_provider": "openai",
        "vision_fallback_base_url": "https://api.openai.com/v1/",
        "vision_fallback_model": "gpt-4o-mini",
        "vision_fallback_api_key": "sk-fallback-wxyz9876",
        "vision_fallback_timeout": 45,
    })
    assert saved.status_code == 200, saved.text
    data = saved.json()["settings"]
    assert data["vlm_ready"] is True
    assert data["vision_fallback_enabled"] is True
    assert data["vision_fallback_ready"] is True
    assert data["vision_fallback_base_url"] == "https://api.openai.com/v1"
    assert data["vision_fallback_timeout"] == 45
    assert data["vision_fallback_has_api_key"] is True
    assert data["vision_fallback_api_key_masked"] == "sk-****9876"
    assert "sk-fallback-wxyz9876" not in json.dumps(data, ensure_ascii=False)

    # 落库密文：enc:v1: 前缀，明文不落盘
    raw_row = db.q1("SELECT value FROM system_settings WHERE key = ?", ("vision_fallback_api_key",))
    assert raw_row and str(raw_row["value"]).startswith("enc:v1:")
    assert "sk-fallback-wxyz9876" not in str(raw_row["value"])

    # 主模型端点携带 fallback；备用端点独立可取
    primary = system_settings.cloud_model_endpoint()
    assert primary["model"] == "glm-4v-flash"
    assert primary["fallback"]["model"] == "gpt-4o-mini"
    assert primary["fallback"]["api_key"] == "sk-fallback-wxyz9876"
    assert system_settings.vision_fallback_endpoint()["base_url"] == "https://api.openai.com/v1"

    # 留空提交保留原值（密钥只写不读）
    kept = admin.patch("/api/v1/admin/settings", json={
        "vision_fallback_api_key": "", "vlm_api_key": ""})
    assert kept.status_code == 200
    assert kept.json()["settings"]["vision_fallback_has_api_key"] is True
    again = db.q1("SELECT value FROM system_settings WHERE key = ?", ("vision_fallback_api_key",))
    assert str(again["value"]) == str(raw_row["value"])

    # 校验：非法 Base URL / 超时越界 → 400
    bad_url = admin.patch("/api/v1/admin/settings", json={"vision_fallback_base_url": "ftp://x"})
    assert bad_url.status_code == 400
    bad_timeout = admin.patch("/api/v1/admin/settings", json={"vision_fallback_timeout": 3})
    assert bad_timeout.status_code == 400
    bad_timeout2 = admin.patch("/api/v1/admin/settings", json={"vision_fallback_timeout": 999})
    assert bad_timeout2.status_code == 400

    # 关闭备用后：端点不再携带 fallback
    off = admin.patch("/api/v1/admin/settings", json={"vision_fallback_enabled": False})
    assert off.status_code == 200
    assert off.json()["settings"]["vision_fallback_ready"] is False
    assert system_settings.cloud_model_endpoint().get("fallback") is None


def test_vlm_test_endpoint_targets_independent(client, env, monkeypatch):
    _insert_user("g14h-admin-t@example.com", role="admin")
    admin = _client_as(client.app, "g14h-admin-t@example.com")

    # 未配置时：主 / 备各自返回 400 且带 target
    r_primary = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "primary"})
    assert r_primary.status_code == 400 and r_primary.json()["target"] == "primary"
    r_fb = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "fallback"})
    assert r_fb.status_code == 400 and r_fb.json()["target"] == "fallback"

    admin.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True, "vlm_base_url": "https://primary.example/v4",
        "vlm_model": "glm-4v-flash", "vlm_api_key": "sk-primary-1234",
        "vision_fallback_enabled": True, "vision_fallback_base_url": "https://fallback.example/v1",
        "vision_fallback_model": "gpt-4o-mini", "vision_fallback_api_key": "sk-fallback-wxyz9876",
    })

    probed = []

    def fake_test(endpoint, *, timeout=None):
        probed.append(endpoint["base_url"])
        return {"ok": True, "connected": True, "latency_ms": 12, "model": endpoint["model"], "msg": "连接成功"}

    monkeypatch.setattr(cloud_vlm, "test_connection", fake_test)

    p = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "primary"})
    assert p.status_code == 200 and p.json()["ok"] is True
    assert p.json()["target"] == "primary" and p.json()["model"] == "glm-4v-flash"
    f = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "fallback"})
    assert f.status_code == 200 and f.json()["ok"] is True
    assert f.json()["target"] == "fallback" and f.json()["model"] == "gpt-4o-mini"
    assert probed == ["https://primary.example/v4", "https://fallback.example/v1"]
    # 缺省 body 仍兼容旧行为（探测主模型）
    legacy = admin.post("/api/v1/admin/settings/vlm/test", json={})
    assert legacy.status_code == 200 and legacy.json()["target"] == "primary"
    assert probed[-1] == "https://primary.example/v4"


def test_farm_core_cloud_client_fails_over_to_fallback(monkeypatch):
    """farm_core 视觉客户端：主模型失败 → 备用模型兜底并写运行日志。"""
    calls = []

    def fake_completion(base_url, api_key, model, data_url, prompt, subject, timeout):
        calls.append(base_url)
        if "primary" in base_url:
            raise ValueError("HTTP 429 rate limited")
        return '{"box":[100,100,900,900]}'

    monkeypatch.setattr(seedbar_calibration, "_cloud_completion", fake_completion)
    logs = []
    image = Image.new("RGB", (64, 64), (20, 20, 20))
    box = seedbar_calibration.propose_box(
        image, "seed_tray", "find tray", base_url="https://primary.example/v4",
        api_key="sk-p", model="glm-4v-flash", timeout=10,
        fallback={"base_url": "https://fallback.example/v1", "api_key": "sk-f",
                  "model": "gpt-4o-mini", "timeout": 20},
        log=logs.append)
    assert calls == ["https://primary.example/v4", "https://fallback.example/v1"]
    assert box == (6, 6, 58, 58)
    assert len(logs) == 1 and "主视觉模型调用失败" in logs[0] and "已切换备用模型兜底" in logs[0]
    assert "gpt-4o-mini" in logs[0]

    # 主模型成功时不触碰备用模型
    calls.clear()

    def fake_ok(base_url, api_key, model, data_url, prompt, subject, timeout):
        calls.append(base_url)
        return '{"box":[80,80,920,920]}'

    monkeypatch.setattr(seedbar_calibration, "_cloud_completion", fake_ok)
    box2 = seedbar_calibration.propose_box(
        image, "seed_tray", "find tray", base_url="https://primary.example/v4",
        api_key="sk-p", model="glm-4v-flash", timeout=10,
        fallback={"base_url": "https://fallback.example/v1", "api_key": "sk-f",
                  "model": "gpt-4o-mini", "timeout": 20},
        log=logs.append)
    assert calls == ["https://primary.example/v4"]
    assert box2 is not None and box2[0] == 5

    # 未配置备用模型时：主模型失败直接抛错（保持既有降级）
    monkeypatch.setattr(seedbar_calibration, "_cloud_completion", fake_completion)
    with pytest.raises(ValueError):
        seedbar_calibration.propose_box(
            image, "seed_tray", "find tray", base_url="https://primary.example/v4",
            api_key="sk-p", model="glm-4v-flash", timeout=10, fallback=None)

    # farm.py 两个云端调用点都传入 fallback 与日志回调
    farm_src = _text(WEB / "farm_core" / "farm.py")
    assert farm_src.count("fallback=cloud.get('fallback')") == 2
    # Gate 18B：L2 语义兜底（OCR/VLM）与样本失配回写也带日志回调，因此只要求「至少」两个调用点
    assert farm_src.count("log=self.log") >= 2
    assert "fallback" in _text(WEB / "farm_core" / "seedbar_calibration.py")

    # anomaly 走主备兜底封装
    anomaly_src = _text(WEB / "anomaly.py")
    assert "cloud_vlm.complete(endpoint, body, validate=_validate, log=_log)" in anomaly_src
    assert "ai.fallback" in anomaly_src


def test_vision_fallback_ui_present_in_settings():
    html = _text(TEMPLATES / "settings.html")
    js = _text(STATIC / "settings.js")
    # Gate 16A：双卡片 + 弹窗结构（主/备卡片与配置弹窗字段齐全）
    for marker in ('id="vlmPrimaryCard"', 'id="vlmFallbackCard"',
                   'id="vlmPrimaryStatus"', 'id="vlmFallbackStatus"',
                   'id="vlmModal"', 'id="vlmProviderSearch"', 'id="vlmBaseUrl"',
                   'id="vlmApiKey"', 'id="vlmModelInput"', 'id="vlmTimeout"',
                   'id="a-vlm-fb-enabled"', 'id="btn-test-vlm-fb"', 'id="btn-test-vlm"',
                   'id="vlmTestResult"', 'id="btn-vlm-swap"',
                   'id="btn-vlm-config-primary"', 'id="btn-vlm-config-fallback"'):
        assert marker in html, f"设置页缺少备用模型控件 {marker}"
    assert "主模型" in html and "备用模型" in html
    assert "主模型失效兜底" in html
    # 开关防误触：备用开关外层不是整行 label
    seg = html[html.index('id="vlmFallbackCard"'):]
    seg = seg[:seg.index('id="btn-vlm-config-fallback"')]
    assert seg.count('<label class="setting-row"') == 0
    assert 'label class="toggle" for="a-vlm-fb-enabled"' in seg
    # 前端绑定与摘要（Gate 23A：单弹窗按角色配置，主备卡片保留状态灯/摘要）
    assert "vision_fallback_enabled" in js and "vlmRoleView" in js
    assert "备 " in js and "paintVlmStatus" in js and "paintVlmCard" in js
    assert "testModalConnection" in js and "'data-vlm-test'" in js
    assert "saveVlmModal" in js and "fetchModalModels" in js
    assert "/api/v1/admin/settings/vision/models" in js
    assert "/api/v1/admin/settings/vision/swap" in js
    assert "/api/v1/admin/settings/vision/clear" in js
    # 备用 Key 留空不覆盖（弹窗保存只在非空时提交 api_key）
    assert "if (key) { patch[prefix + 'api_key'] = key; }" in js


def test_design_system_tokens_only_in_about():
    css = _text(STATIC / "about.css")
    # 禁止旧灰蓝硬编码
    for banned in ("#F2F5FA", "#0F172A", "#4A5670", "#7A8699", "#070B18", "#2563EB",
                   "#5B8DEF", "#E9EEF7", "#0B1226"):
        assert banned.lower() not in css.lower(), f"about.css 出现禁用旧色值 {banned}"
    # 使用 Apple Token 与 980px 胶囊
    assert "var(--canvas)" in css and "var(--accent-fill)" in css and "var(--label)" in css
    assert "border-radius: 980px" in css
    assert "font-weight: 600" in css
    # 主视觉字体节奏
    assert "letter-spacing: -0.02em" in css
    # 双主题适配：使用 Token 而非写死浅色背景，页面默认浅色由 html data-theme 决定
    about_html = _text(TEMPLATES / "about.html")
    assert 'data-theme="daylight"' in about_html
    assert "theme-boot.js" in about_html and "theme.css" in about_html
