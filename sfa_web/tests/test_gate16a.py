"""Gate 16A：设置页文案精简 + 视觉模型双卡片弹窗 + 自动避让开关 + 邀请码自动复制 + 群聊一键清空。

覆盖：
  1. 手机使用中自动避让总开关：默认开启避让，关闭后跳过亮屏避让检查（探测本身仍可诊断）；
  2. 视觉模型模型列表代理接口：正常返回列表、留空 API Key 复用已加密保存的 Key、非管理员 401/403、
     上游异常友好返回；测试接口持久化最近一次状态与延迟；
  3. 群聊一键清空：仅管理员、仅群聊（私聊拒绝）、清空消息与已读游标与媒体文件、WS 广播 room_cleared；
  4. 用户设置接口保留 keep_alive_audio / keep_alive_location 字段兼容（Web 端不再展示开关）；
  5. 设置页结构：移除保活卡片、自动重连合并进调试连接、抽屉 Flex 摘要结构完整、视觉双卡片与弹窗、
     邀请码生成后自动复制剪贴板（含 execCommand 兜底）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import (
    chat,
    cloud_vlm,
    config,
    db,
    device_guard,
    nicknames,
    security,
    system_settings,
    user_settings,
)

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
GLOBAL = chat.GLOBAL_ROOM


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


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
    assert row
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


class _BusyDevice:
    """亮屏且前台是微信的用户占用手机场景。"""

    def screen_power_state(self) -> str:
        return "AWAKE"

    def foreground_bundles(self) -> set[str]:
        return {"com.tencent.mm"}


# ================================================================ 1) 自动避让总开关
def test_device_user_busy_defer_enabled_toggle(env, client, monkeypatch):
    dev = _BusyDevice()
    # 默认开启：亮屏 + 非白名单前台 → 避让 180 秒
    assert system_settings.get("device_user_busy_defer_enabled") is True
    info = device_guard.wake_defer(dev, 1, "star.bundle")  # type: ignore[arg-type]
    assert info is not None and info[0] == device_guard.DEFAULT_DEFER_SECONDS
    assert "手机正在使用中" in info[1]

    # 关闭开关：跳过亮屏避让检查，直接放行（照常执行任务）
    system_settings.update({"device_user_busy_defer_enabled": False})
    assert system_settings.get("device_user_busy_defer_enabled") is False
    assert device_guard.wake_defer(dev, 1, "star.bundle") is None  # type: ignore[arg-type]
    # 探测本身仍能诊断用户占用（不影响后台诊断能力与 HDC 租约机制）
    assert device_guard.probe_device(dev, "star.bundle")[0] == "user"  # type: ignore[arg-type]
    with device_guard.debug_lease(1, "体检"):
        assert device_guard.wake_defer(dev, 1, "star.bundle") is not None  # type: ignore[arg-type]

    # 重新开启：恢复避让
    system_settings.update({"device_user_busy_defer_enabled": True})
    assert device_guard.wake_defer(dev, 1, "star.bundle") is not None  # type: ignore[arg-type]

    # 管理员设置接口读写该布尔值
    admin_id = _insert_user("g16a-defer-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    res = admin.patch("/api/v1/admin/settings", json={"device_user_busy_defer_enabled": False})
    assert res.status_code == 200
    assert res.json()["settings"]["device_user_busy_defer_enabled"] is False
    res2 = admin.patch("/api/v1/admin/settings", json={"device_user_busy_defer_enabled": True})
    assert res2.json()["settings"]["device_user_busy_defer_enabled"] is True


# ================================================================ 2) 视觉模型列表代理 + 测试状态持久化
def test_vision_models_proxy_and_key_reuse(env, client, monkeypatch):
    admin_id = _insert_user("g16a-vlm-admin@example.com", role="admin")
    user_id = _insert_user("g16a-vlm-user@example.com")
    admin = _client_as(client.app, admin_id)
    viewer = _client_as(client.app, user_id)
    anon = TestClient(client.app)

    calls: list[tuple[str, str]] = []

    def fake_list(base: str, key: str, *, timeout: float = 12.0) -> list[str]:
        calls.append((base, key))
        return ["glm-4v-flash", "glm-4v-plus"]

    monkeypatch.setattr(cloud_vlm, "list_models", fake_list)

    # 草稿参数拉取：使用请求体传入的 base_url + api_key
    r = admin.post("/api/v1/admin/settings/vision/models", json={
        "role": "primary", "base_url": "https://draft.example/v4", "api_key": "sk-draft-key"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["role"] == "primary"
    assert body["models"] == ["glm-4v-flash", "glm-4v-plus"]  # 去重保序
    assert calls[-1] == ("https://draft.example/v4", "sk-draft-key")

    # 保存主模型（API Key 加密入库）后，留空 Key 自动复用已存密文
    system_settings.update({
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://saved.example/v4", "vlm_model": "glm-4v-flash",
        "vlm_api_key": "sk-saved-secret",
    })
    raw = db.q1("SELECT value FROM system_settings WHERE key = 'vlm_api_key'")
    assert raw and str(raw["value"]).startswith("enc:v1:"), "API Key 必须加密存储"
    r2 = admin.post("/api/v1/admin/settings/vision/models", json={"role": "primary"})
    assert r2.status_code == 200 and r2.json()["ok"] is True
    assert calls[-1] == ("https://saved.example/v4", "sk-saved-secret")

    # 备用模型角色独立读取 vision_fallback_* 配置
    system_settings.update({
        "vision_fallback_enabled": True, "vision_fallback_provider": "openai",
        "vision_fallback_base_url": "https://fb.example/v1",
        "vision_fallback_model": "auto/glm-5.3-flash",
        "vision_fallback_api_key": "sk-fallback-secret",
    })
    r3 = admin.post("/api/v1/admin/settings/vision/models", json={"role": "fallback"})
    assert r3.status_code == 200 and r3.json()["ok"] is True
    assert calls[-1] == ("https://fb.example/v1", "sk-fallback-secret")

    # 权限：普通用户 403、未登录 401
    assert viewer.post("/api/v1/admin/settings/vision/models", json={"role": "primary"}).status_code == 403
    assert anon.post("/api/v1/admin/settings/vision/models", json={"role": "primary"}).status_code == 401

    # 缺少 Base URL / API Key：友好 400
    r4 = admin.post("/api/v1/admin/settings/vision/models", json={
        "role": "primary", "base_url": "not-a-url", "api_key": "sk-x"})
    assert r4.status_code == 400 and r4.json()["ok"] is False
    r5 = admin.post("/api/v1/admin/settings/vision/models", json={
        "role": "primary", "base_url": "https://x.example/v1", "api_key": "sk-x"})
    # r5 使用 fake_list 正常返回
    assert r5.status_code == 200

    # 上游异常 → 友好中文错误、不抛 500
    def boom(base: str, key: str, *, timeout: float = 12.0) -> list[str]:
        raise cloud_vlm.CloudVlmError("HTTP 401 unauthorized")

    monkeypatch.setattr(cloud_vlm, "list_models", boom)
    r6 = admin.post("/api/v1/admin/settings/vision/models", json={"role": "primary"})
    assert r6.status_code == 400
    data6 = r6.json()
    assert data6["ok"] is False and "获取模型列表失败" in data6["msg"]
    assert "HTTP 401" in data6["msg"] and data6["models"] == []


def test_vision_test_persists_last_status_and_latency(env, client, monkeypatch):
    admin_id = _insert_user("g16a-vlm-test@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    system_settings.update({
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4", "vlm_model": "glm-4v-flash",
        "vlm_api_key": "sk-test-secret",
    })

    def fake_test(endpoint, *, timeout=None):
        return {"ok": True, "connected": True, "latency_ms": 421,
                "model": endpoint.get("model") or "glm-4v-flash", "msg": "连接成功"}

    monkeypatch.setattr(cloud_vlm, "test_connection", fake_test)
    r = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "primary"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["latency_ms"] == 421 and r.json()["target"] == "primary"

    # 持久化：刷新页面后双卡片状态灯可复现（绿点 + 延迟）
    safe = system_settings.public_safe()
    assert safe["vlm_last_status"] == "ok"
    assert safe["vlm_last_latency_ms"] == 421
    assert int(safe["vlm_last_tested_at"]) > 0
    page = admin.get("/api/v1/admin/settings").json()["settings"]
    assert page["vlm_last_status"] == "ok" and page["vlm_last_latency_ms"] == 421

    # 备用模型失败状态单独持久化，互不覆盖
    system_settings.update({
        "vision_fallback_enabled": True, "vision_fallback_base_url": "https://fb.example/v1",
        "vision_fallback_model": "m2", "vision_fallback_api_key": "sk-fb",
    })

    def fail_test(endpoint, *, timeout=None):
        return {"ok": False, "connected": False, "latency_ms": 87,
                "model": "m2", "msg": "HTTP 500 down"}

    monkeypatch.setattr(cloud_vlm, "test_connection", fail_test)
    r2 = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "fallback"})
    assert r2.status_code == 200 and r2.json()["ok"] is False
    safe2 = system_settings.public_safe()
    assert safe2["vision_fallback_last_status"] == "error"
    assert safe2["vision_fallback_last_latency_ms"] == 87
    assert safe2["vlm_last_status"] == "ok"  # 主模型状态未受影响


# ================================================================ 3) 群聊一键清空
def test_chat_room_clear_permissions_and_cleanup(env, client):
    admin_id = _insert_user("g16a-clear-admin@example.com", role="admin")
    uid = _insert_user("g16a-clear-user@example.com")
    admin = _client_as(client.app, admin_id)
    user = _client_as(client.app, uid)
    admin_row = db.q1("SELECT * FROM users WHERE id = ?", (admin_id,))
    user_row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    assert admin_row and user_row

    # 准备群聊消息（含一条本地媒体消息）+ 已读游标 + 一条私聊消息（不应受影响）
    chat.send_message(user_row, GLOBAL, msg_type="text", content="总群消息一")
    chat.send_message(admin_row, GLOBAL, msg_type="text", content="总群消息二")
    chat.send_message(user_row, chat.dm_room(uid), msg_type="text", content="私聊保留")
    media_key = "g16a_clear_media.png"
    media_path = chat.media_dir() / media_key
    media_path.write_bytes(b"fake-image-bytes")
    db.ex(
        "INSERT INTO chat_messages(room_key, sender_id, msg_type, content, media_key,"
        " media_storage, media_mime, deleted, reply_to_msg_id, mentions_json, created_at)"
        " VALUES (?, ?, 'image', '', ?, 'local', 'image/png', 0, 0, '[]', ?)",
        (GLOBAL, uid, media_key, db.now()),
    )
    chat.mark_read(admin_row, GLOBAL, chat.latest_id(GLOBAL))
    assert db.q1("SELECT 1 FROM chat_read_state WHERE room_key = ?", (GLOBAL,))

    # 普通用户 403（不删数据）
    denied = user.post(f"/api/v1/chat/rooms/{GLOBAL}/clear", json={})
    assert denied.status_code == 403
    assert chat.latest_id(GLOBAL) > 0

    # 私聊禁止清空（管理员也不允许）→ 400
    dm = chat.dm_room(uid)
    bad = admin.post(f"/api/v1/chat/rooms/{dm}/clear", json={})
    assert bad.status_code == 400
    assert db.q1("SELECT 1 FROM chat_messages WHERE room_key = ?", (dm,))

    # 管理员清空总群：消息 / 已读游标 / 媒体文件全部清理
    ok = admin.post(f"/api/v1/chat/rooms/{GLOBAL}/clear", json={})
    assert ok.status_code == 200
    data = ok.json()
    assert data["ok"] is True and data["room_key"] == GLOBAL
    assert data["deleted_messages"] == 3 and data["deleted_media"] == 1
    assert db.q("SELECT * FROM chat_messages WHERE room_key = ?", (GLOBAL,)) == []
    assert db.q1("SELECT 1 FROM chat_read_state WHERE room_key = ?", (GLOBAL,)) is None
    assert not media_path.exists(), "本地媒体文件应被清理"
    # 私聊消息保留
    assert db.q("SELECT * FROM chat_messages WHERE room_key = ?", (dm,))
    # 历史接口返回空
    hist = admin.get(f"/api/v1/chat/rooms/{GLOBAL}/messages?limit=30").json()
    assert hist["ok"] is True and hist["items"] == []
    # 重复清空幂等
    again = admin.post(f"/api/v1/chat/rooms/{GLOBAL}/clear", json={}).json()
    assert again["ok"] is True and again["deleted_messages"] == 0


def test_chat_room_clear_broadcasts_ws_and_blocks_unauthorized(env, client):
    admin_id = _insert_user("g16a-clear2-admin@example.com", role="admin")
    uid = _insert_user("g16a-clear2-user@example.com")
    admin = _client_as(client.app, admin_id)
    member = _client_as(client.app, uid)
    user_row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    chat.send_message(user_row, GLOBAL, msg_type="text", content="待清空消息")

    with member.websocket_connect("/ws/chat") as ws:
        hello = json.loads(ws.receive_text())
        assert hello["type"] == "hello"
        res = admin.post(f"/api/v1/chat/rooms/{GLOBAL}/clear", json={})
        assert res.status_code == 200
        seen = []
        for _ in range(8):
            frame = json.loads(ws.receive_text())
            seen.append(frame.get("type"))
            if frame.get("type") == "room_cleared":
                assert frame["room_key"] == GLOBAL
                break
        assert "room_cleared" in seen, f"群成员未收到 room_cleared 广播：{seen}"

    # 未登录不可调用（401），非管理员不可清空裂变群（403）
    anon = TestClient(client.app)
    assert anon.post(f"/api/v1/chat/rooms/{GLOBAL}/clear", json={}).status_code == 401
    owner_room = chat.tree_room(uid)
    member_client = _client_as(client.app, uid)
    assert member_client.post(f"/api/v1/chat/rooms/{owner_room}/clear", json={}).status_code == 403


# ================================================================ 4) 用户设置 keepalive 字段兼容
def test_user_settings_keepalive_fields_preserved_for_app(env, client):
    uid = _insert_user("g16a-keepalive@example.com")
    c = _client_as(client.app, uid)
    got = c.get("/api/v1/settings/user").json()
    assert got["ok"] is True
    # 字段仍在（默认值与 App 设置页一致）
    assert got["settings"]["keep_alive_audio"] is True
    assert got["settings"]["keep_alive_location"] is False
    patched = c.patch("/api/v1/settings/user", json={
        "keep_alive_audio": False, "keep_alive_location": True, "source": "app"})
    assert patched.status_code == 200
    body = patched.json()
    assert body["ok"] is True
    assert body["settings"]["keep_alive_audio"] is False
    assert body["settings"]["keep_alive_location"] is True
    # 重启读回依然保留
    assert user_settings.get(uid)["settings"]["keep_alive_audio"] is False
    assert user_settings.get(uid)["settings"]["keep_alive_location"] is True


# ================================================================ 5) 设置页结构 / 文案 / 脚本静态断言
def test_settings_page_gate16a_structure_and_copy_cleanup(env, client):
    admin_id = _insert_user("g16a-ui-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    html = admin.get("/app/settings").text

    # ① 用户设置：移除「后台保活与重连」卡片；自动重连隧道并入「连接与设备」卡片
    assert "后台保活与重连" not in html
    assert 'data-drawer="keepalive"' not in html
    assert 'id="u-audio"' not in html and 'id="u-location"' not in html
    debug_card = html[html.index('id="debugCard"'):html.index('id="notifyCard"')]
    assert 'id="u-reconnect"' in debug_card and "自动重连隧道" in debug_card

    # ② Gate 17A/18A：6 个 Tab 共 22 张抽屉卡片，每个抽屉头都有 drawer-summary 占位 + 右侧编辑按钮
    # Gate 20I：新增「中转流量守护与自动切回（阿里云 CDT）」抽屉（共 23 张）
    assert len(re.findall(r'class="settings-card drawer"', html)) == 24
    assert html.count('class="drawer-toggle"') == 24
    assert html.count('class="drawer-summary"') == 24
    assert re.search(r'<div class="drawer-head"[^>]*>\s*<h3>[^<]+</h3>\s*<span class="drawer-summary"', html)
    css = _text(STATIC / "app.css")
    assert ".drawer-summary" in css and ".drawer-toggle" in css
    summary_css = css[css.index(".drawer-summary"):]
    summary_css = summary_css[:summary_css.index("}")]
    assert "flex: 1 1 auto" in summary_css and "min-width: 0" in summary_css
    toggle_css = css[css.index(".drawer-toggle {"):]
    toggle_css = toggle_css[:toggle_css.index("}")]
    assert "flex: none" in toggle_css
    heads = re.findall(r'<div class="drawer-head"[^>]*>(.*?)</div>\s*<div class="drawer-body"', html, re.S)
    assert len(heads) == 24
    for head in heads:
        assert '<h3>' in head and 'class="drawer-summary"' in head
        assert head.index('class="drawer-summary"') < head.index('class="drawer-toggle"')

    # ③ 说明文案精简：无 settings-card-desc / setting-row-desc；仅「站点信息」页脚提示保留 tip
    assert "settings-card-desc" not in html and "setting-row-desc" not in html
    site_card = html[html.index('id="siteInfoCard"'):html.index('id="donateCard"')]
    assert '<span class="tip"' in site_card
    rest = html[:html.index('id="siteInfoCard"')] + html[html.index('id="donateCard"'):]
    assert '<span class="tip"' not in rest
    assert "foot-warn" in html and "此功能需要具备基础 HTML / CSS 知识" in html
    assert "data-open-donate" in html

    # 账号与安全说明全部移除
    user_panel = html[html.index('id="panelAccount"'):html.index('id="panelSite"')]
    for gone in ("修改登录邮箱不会解绑设备", "将向该邮箱发送 6 位验证码",
                 "管理员密码用于", "首次设置密码时可留空", "修改后立即生效，重启容器不会被 .env 覆盖"):
        assert gone not in user_panel, f"账号与安全仍残留旧说明 {gone}"

    # 管理员区域（站点 / 能力接入 / 数据与审核 / 运行环境）
    admin_area = html[html.index('id="panelSite"'):]
    assert 'id="a-smtp-pass"' in admin_area
    js = _text(STATIC / "settings.js")
    assert "（留空保持不变）" in js and "已配置：" in js and "maskedPh" in js
    assert "输入密码或授权码" in js

    # ④ 视觉模型双卡片 + 编辑弹窗（Gate 17A：归入「能力接入」Tab，弹窗提升到页面级）
    cap_area = html[html.index('id="panelCapability"'):html.index('id="panelData"')]
    assert 'id="vlmPrimaryCard"' in cap_area and 'id="vlmFallbackCard"' in cap_area
    assert 'id="vlmModal"' in html and 'id="vlmEditRole"' in html
    assert 'id="vlmPrimaryStatus"' in cap_area and 'id="vlmFallbackStatus"' in cap_area
    assert 'data-vlm-edit="primary"' in cap_area and 'data-vlm-edit="fallback"' in cap_area
    assert 'data-vlm-test="primary"' in cap_area and 'data-vlm-test="fallback"' in cap_area
    assert 'data-vlm-clear="primary"' in cap_area and 'data-vlm-clear="fallback"' in cap_area
    # 手机使用中自动避让已迁至「站点 → 并发与调度」
    site_area = html[html.index('id="panelSite"'):html.index('id="panelCapability"')]
    assert 'id="a-device-busy-defer-enabled"' in site_area and "手机使用中自动避让" in site_area
    # Gate 17A：字段位于页面级「视觉模型配置」弹窗中，卡片内只留摘要与编辑入口
    for fid in ("vlmProviderSearch", "vlmBaseUrl", "vlmApiKey", "vlmModelInput", "vlmTimeout"):
        assert f'id="{fid}"' in html, f"缺少模型配置字段 {fid}"
    for token in ("paintVlmStatus", "paintVlmCard", "openVlmModal", "saveVlmModal",
                  "fetchModalModels", "bindVlmControls", "/api/v1/admin/settings/vision/models",
                  "已连通", "连接失败", "未测试", "swapVisionRoles", "clearVisionRole"):
        assert token in js, f"settings.js 缺少模型配置逻辑 {token}"
    assert "if (key) { patch[prefix + 'api_key'] = key; }" in js
    # 无裸原生按钮样式（弹窗内按钮全部带 btn class）
    modal = html[html.index('id="vlmModal"'):html.index('id="maintStartModal"')]
    for btn in re.findall(r"<button[^>]*>", modal):
        assert ('class="btn' in btn or 'class="modal-close"' in btn
                or 'class="combo-arrow"' in btn or 'class="vlm-eye' in btn), f"弹窗存在无样式按钮：{btn}"


def test_settings_js_invite_auto_copy_and_chat_clear_ui():
    # Gate 17A：邀请码管理迁至独立页 → 脚本 invites.js / 页面 invites.html
    js = _text(STATIC / "invites.js")
    # 邀请码生成后默认自动复制：单个复制码本身 / 多个按行拼接；失败明确提示手动复制
    seg = js[js.index("function createInvites()"):]
    seg = seg[:seg.index("function doRevokeInvite")]
    assert "copyText(codes.join('\\n')" in seg
    assert "已生成并复制到剪贴板" in seg
    assert "手动点击复制按钮" in seg
    assert "execCommand('copy')" in js
    # 保留既有邀请码表格渲染与 KPI（仅新增自动复制，不改结构）
    assert 'id="invites-table"' in _text(TEMPLATES / "invites.html")
    assert "function paintInvites" in js and "paintSummary" in js

    chat_js = _text(STATIC / "chat.js")
    chat_html = _text(TEMPLATES / "chat.html")
    # 群聊清空按钮 + 管理员/群聊门控 + 二次确认 + WS room_cleared 处理
    assert 'id="chatClearBtn"' in chat_html
    assert "clearBtn.hidden = !(meAdmin && (info.kind === 'global' || info.kind === 'tree'))" in chat_js
    assert "/clear" in chat_js and "'room_cleared'" in chat_js
    assert "window.SfaConfirm.open({" in chat_js
    assert "window.confirm(" not in chat_js
    # Web 端聊天接口文档/后端路由存在
    assert "仅管理员可清空群消息" in _text(WEB / "routes" / "chat.py")
    assert "chat.clear_room" in _text(WEB / "routes" / "chat.py")
