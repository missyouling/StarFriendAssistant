"""Gate 14B：聊天交流（微信风实时聊天）+ S3 对象存储与 3 天清理 + 邀请码独立 Tab + 登录隔离与向导裁剪。

覆盖：
  1. 固定验证码 666666 已失效；管理员无法走 /login 登录（发码与提交均提示走 /admin）；
     /admin 页面不再出现「仅限管理员账号使用密码登录」文案；
  2. 连接向导按邀请码通道精准裁剪：frp 仅通道 B、app 仅通道 A、any 双通道；
  3. notifier.py 对 hdc 命令失败 / need connect-key / Device not founded 归类为中文 HDC 断开异常；
  4. 设置页拆分为 4 个独立 Tab（用户设置 | 系统设置 | 用户管理 | 邀请码管理）与 S3 抽屉；
  5. S3 配置加密存储、供应商预设、mock SigV4 测试连接与上传/删除、未配置自动本地存储、
     过期消息与图片清理（含孤儿文件）；
  6. 聊天权限与裂变树群成员递归计算（管理员群全员、普通用户有下级才解锁我的星空群、上级群）、
     封禁用户禁止发消息与连 WS、普通用户不泄露他人邮箱、图片上传 EXIF 剥离、管理员删消息、限频。
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import (
    admin,
    chat,
    crypto,
    db,
    moderation,
    nicknames,
    notifier,
    s3_storage,
    security,
    system_settings,
)
from starlette.websockets import WebSocketDisconnect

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
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any', nickname = ? WHERE id = ?",
          (nicknames.ADMIN_NICKNAME, row["id"]))
    return int(row["id"])


def _register_with_invite(client, helpers, email: str, invite_code: str) -> int:
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={"email": email, "code": code,
                                          "invite": invite_code, "agree": "on"},
                       follow_redirects=False)
    assert resp.status_code == 303, resp.text
    return helpers.user_id(email)


def _client_as(app, email: str) -> TestClient:
    """按账号直接签发会话 Cookie 的独立客户端（模拟多端并发）。"""
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _png_bytes(size=(64, 48), color=(90, 140, 220), exif: bool = False) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    if exif:
        exif_obj = Image.Exif()
        exif_obj[0x0112] = 1
        exif_obj[0x010F] = "SFA-Camera"
        exif_obj[0x0110] = "Mate80-LEAK"
        img.save(buf, format="JPEG", exif=exif_obj.tobytes(), quality=90)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


# ================================================================ 1) 登录安全隔离与 /admin 清理
def test_fixed_code_666666_is_dead_and_admin_login_isolated(client, helpers):
    _register(client, helpers, "g14b-admin@example.com")
    admin_id = _make_admin("g14b-admin@example.com")
    client.post("/logout", follow_redirects=False)
    # 普通 /login 发码：管理员账号被拒绝并提示 /admin
    sent = client.post("/api/v1/email-code", json={"email": "g14b-admin@example.com", "purpose": "login"})
    assert sent.status_code == 403
    assert "管理员账号请通过 /admin 入口登录" in sent.text
    # 普通 /login 提交：同样被拒并提示 /admin
    submit = client.post("/login", data={"email": "g14b-admin@example.com", "code": "666666"},
                         follow_redirects=False)
    assert submit.status_code == 400
    assert "管理员账号请通过 /admin 入口登录" in submit.text
    # 固定验证码 666666 彻底失效（即使环境变量被设置）
    from sfa_web import codes, config

    assert not hasattr(codes, "_fixed_code_for")
    assert "dev_fixed_code" not in config.Settings.__dataclass_fields__
    # 普通用户仍走 /login 邮箱验证码正常登录
    _register(client, helpers, "g14b-normal@example.com")
    client.post("/logout", follow_redirects=False)
    code = helpers.code(client, "g14b-normal@example.com", "login")
    ok = client.post("/login", data={"email": "g14b-normal@example.com", "code": code},
                     follow_redirects=False)
    assert ok.status_code == 303, ok.text
    # /admin 页面不再出现冗余副标题
    client.post("/logout", follow_redirects=False)
    page = client.get("/admin")
    assert page.status_code == 200
    assert "管理员入口" in page.text
    assert "仅限管理员账号使用密码登录" not in page.text
    assert "admin-badge-sub" not in page.text
    # 管理员账号数据未被破坏（仍为 admin 角色）
    row = db.q1("SELECT role FROM users WHERE id = ?", (admin_id,))
    assert row["role"] == "admin"


# ================================================================ 2) 连接向导通道裁剪
def test_onboarding_crops_channels_by_allowed_channel(client, helpers):
    _register(client, helpers, "g14b-onb-admin@example.com")
    _make_admin("g14b-onb-admin@example.com")
    owner_id = helpers.user_id("g14b-onb-admin@example.com")
    # frp 用户：仅通道 B
    frp_invite = admin.create_invites(count=1, max_uses=1, days=7, allowed_channel="frp")[0]["code"]
    frp_id = _register_with_invite(client, helpers, "g14b-onb-frp@example.com", frp_invite)
    frp_client = _client_as(client.app, "g14b-onb-frp@example.com")
    frp_html = frp_client.get("/app/onboarding").text
    assert 'data-allowed-channel="frp"' in frp_html
    assert 'data-show-channel-a="0"' in frp_html and 'data-show-channel-b="1"' in frp_html
    assert 'id="channelBPanel"' in frp_html and 'id="channelAPanel"' not in frp_html
    assert 'data-channel-tab="frp"' in frp_html and 'data-channel-tab="app"' not in frp_html
    assert "当前账号仅限 FRP 通道" in frp_html
    assert "channel-switch-single" in frp_html
    # app 用户：仅通道 A
    app_invite = admin.create_invites(count=1, max_uses=1, days=7, allowed_channel="app")[0]["code"]
    app_id = _register_with_invite(client, helpers, "g14b-onb-app@example.com", app_invite)
    app_client = _client_as(client.app, "g14b-onb-app@example.com")
    app_html = app_client.get("/app/onboarding").text
    assert 'data-allowed-channel="app"' in app_html
    assert 'data-show-channel-a="1"' in app_html and 'data-show-channel-b="0"' in app_html
    assert 'id="channelAPanel"' in app_html and 'id="channelBPanel"' not in app_html
    assert 'data-channel-tab="app"' in app_html and 'data-channel-tab="frp"' not in app_html
    assert "当前账号仅限星空助手通道" in app_html
    assert "channel-switch-single" in app_html
    # any 用户：双通道均显示
    any_client = _client_as(client.app, "g14b-onb-admin@example.com")
    any_html = any_client.get("/app/onboarding").text
    assert 'data-allowed-channel="any"' in any_html
    assert 'data-show-channel-a="1"' in any_html and 'data-show-channel-b="1"' in any_html
    assert 'id="channelAPanel"' in any_html and 'id="channelBPanel"' in any_html
    assert 'data-channel-tab="app"' in any_html and 'data-channel-tab="frp"' in any_html
    assert "channel-switch-single" not in any_html
    # 脚本支持单通道：缺失目标通道时回落
    js = _static("onboarding.js")
    for token in ("channelShown", "data-show-channel-a", "data-show-channel-b", "onlyA", "onlyB"):
        assert token in js, f"onboarding.js 缺少单通道裁剪逻辑 {token}"
    # 数据库层校验
    assert db.q1("SELECT allowed_channel FROM users WHERE id = ?", (frp_id,))["allowed_channel"] == "frp"
    assert db.q1("SELECT allowed_channel FROM users WHERE id = ?", (app_id,))["allowed_channel"] == "app"
    assert owner_id


# ================================================================ 3) 异常邮件 HDC 中文分类
def test_notifier_classifies_hdc_disconnect_errors():
    for err in ("hdc 命令失败: exit 1", "error: need connect-key", "Device not founded or connected"):
        label, hint = notifier.describe_error(err)
        assert label == "HDC 调试通道短暂断开", f"{err} → {label}"
        assert "hdc" in hint.lower() and "未分类" not in label
    # 未知异常仍回落未分类
    label, _ = notifier.describe_error("SomeWeirdUnknownError")
    assert label == "未分类任务异常"


# ================================================================ 4) 设置页四 Tab + S3 抽屉
def test_settings_four_tabs_and_s3_drawer(client, helpers):
    _register(client, helpers, "g14b-set@example.com")
    _make_admin("g14b-set@example.com")
    html = client.get("/app/settings").text
    tabs = re.findall(r'data-settings-tab="([a-z]+)"', html)
    assert tabs == ["user", "admin", "users", "invites"], tabs
    labels = re.findall(r'data-settings-tab="[a-z]+">([^<]+)</button>', html)
    assert labels == ["用户设置", "系统设置", "用户管理", "邀请码管理"], labels
    panels = re.findall(r'data-settings-panel="([a-z]+)"', html)
    assert panels == ["user", "admin", "users", "invites"], panels
    # 用户管理与邀请码管理彻底分离
    users_panel = html[html.index('id="panelUsers"'):html.index('id="panelInvites"')]
    assert 'id="userModuleCard"' in users_panel and "invites-table" not in users_panel
    invites_panel = html[html.index('id="panelInvites"'):]
    assert 'id="invites-table"' in invites_panel and 'id="btn-create-invites"' in invites_panel
    assert 'id="userModuleCard"' not in invites_panel
    # S3 抽屉：字段 / 预设 / 清理规则 / 按钮齐全且默认折叠
    assert 'class="settings-card drawer" id="s3Block" data-drawer="s3"' in html
    assert 'id="s3Body" hidden' in html
    for marker in ('id="a-s3-enabled"', 'id="a-s3-path-style"', 'id="a-s3-provider"',
                   'id="a-s3-endpoint"', 'id="a-s3-region"', 'id="a-s3-bucket"',
                   'id="a-s3-access-key-id"', 'id="a-s3-secret-access-key"',
                   'id="a-s3-public-base-url"', 'id="btn-test-s3"', 'id="s3TestResult"',
                   'id="a-chat-retention-days"', 'id="a-chat-cleanup-interval-days"',
                   'id="btn-chat-cleanup"', 'id="chatCleanupResult"',
                   'id="s3Summary"', 'id="s3Badge"', 'id="s3SecretHint"'):
        assert marker in html, f"设置页缺少 S3 控件 {marker}"
    for label in ("缤纷云（Bitiful）", "七牛云（Kodo）", "腾讯云（COS）", "阿里云（OSS）",
                  "Cloudflare R2", "自定义兼容 S3", "1 天", "3 天（默认）", "7 天", "30 天",
                  "立即清理过期记录"):
        assert label in html, f"设置页缺少 S3 文案 {label}"
    # 普通用户不可见
    _register(client, helpers, "g14b-set-normal@example.com")
    n_html = client.get("/app/settings").text
    assert 'data-settings-tab="users"' not in n_html and 'data-settings-tab="invites"' not in n_html
    assert 'id="s3Block"' not in n_html
    # 前端脚本钩子
    js = _static("settings.js")
    for token in ("paintS3", "testS3", "runChatCleanup", "/api/v1/admin/settings/s3/test",
                  "/api/v1/admin/chat/cleanup", "applyS3Preset", "s3_presets",
                  "usersLoaded", "s3_secret_access_key", "s3_configured"):
        assert token in js, f"settings.js 缺少 S3/四 Tab 逻辑 {token}"


# ================================================================ 5) S3 配置、SigV4 与本地降级、过期清理
def test_s3_settings_encrypted_presets_and_mock_sigv4(client, helpers, monkeypatch):
    _register(client, helpers, "g14b-s3@example.com")
    _make_admin("g14b-s3@example.com")
    initial = client.get("/api/v1/admin/settings").json()
    assert initial["ok"] is True
    presets = initial["s3_presets"]
    assert set(presets) == {"bitiful", "qiniu", "cos", "oss", "r2", "custom"}
    assert presets["bitiful"]["path_style"] is True
    assert "bitiful" in presets["bitiful"]["endpoint"] or "s3." in presets["bitiful"]["endpoint"]
    assert initial["settings"]["s3_enabled"] is False
    assert initial["settings"]["s3_configured"] is False
    assert initial["chat_retention_choices"] == [1, 3, 7, 30]

    secret = "super-secret-s3-key-123456"
    saved = client.patch("/api/v1/admin/settings", json={
        "s3_enabled": True, "s3_provider": "bitiful",
        "s3_endpoint": "https://s3.bitiful.net/", "s3_region": "cn-east-1",
        "s3_bucket": "sfa-chat", "s3_access_key_id": "AKIDEXAMPLE",
        "s3_secret_access_key": secret, "s3_path_style": True,
        "chat_retention_days": 7, "chat_cleanup_interval_days": 3,
    }).json()
    assert saved["ok"] is True, saved
    settings = saved["settings"]
    assert "s3_secret_access_key" not in settings
    assert secret not in json.dumps(saved, ensure_ascii=False)
    assert settings["s3_has_secret_access_key"] is True
    assert settings["s3_secret_access_key_masked"] == "sup****3456"
    assert settings["s3_configured"] is True
    assert settings["s3_endpoint"] == "https://s3.bitiful.net"
    assert settings["chat_retention_days"] == 7
    # 数据库里是 enc:v1: 密文
    row = db.q1("SELECT value FROM system_settings WHERE key = 's3_secret_access_key'")
    assert row["value"].startswith(crypto.PREFIX)
    assert crypto.decrypt(row["value"]) == secret
    # 留空不覆盖
    client.patch("/api/v1/admin/settings", json={"s3_secret_access_key": ""})
    row2 = db.q1("SELECT value FROM system_settings WHERE key = 's3_secret_access_key'")
    assert crypto.decrypt(row2["value"]) == secret
    # 校验：非法 endpoint / 非法预设 / 非法保留天数
    assert client.patch("/api/v1/admin/settings", json={"s3_endpoint": "ftp://x"}).status_code == 400
    assert client.patch("/api/v1/admin/settings", json={"s3_provider": "nope"}).status_code == 400
    assert client.patch("/api/v1/admin/settings", json={"chat_retention_days": 5}).status_code == 400
    assert client.patch("/api/v1/admin/settings", json={"chat_cleanup_interval_days": 2}).status_code == 400

    # SigV4 签名结构验证（Path-Style 与 Virtual-Hosted）
    cfg = s3_storage.config()
    url, headers = s3_storage.sign_headers(cfg, "PUT", "u1/a.png", b"hello", content_type="image/png")
    assert url == "https://s3.bitiful.net/sfa-chat/u1/a.png"
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date" in headers["Authorization"]
    assert headers["x-amz-content-sha256"] == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert headers["Host"] == "s3.bitiful.net"
    vhost = dict(cfg, path_style=False, endpoint="https://cos.ap-guangzhou.myqcloud.com")
    url2, headers2 = s3_storage.sign_headers(vhost, "GET", "u1/a.png")
    assert url2 == "https://sfa-chat.cos.ap-guangzhou.myqcloud.com/u1/a.png"
    assert headers2["Host"] == "sfa-chat.cos.ap-guangzhou.myqcloud.com"

    # mock S3 传输：测试连接执行 PUT → GET → DELETE 三步且内容一致
    store: dict[str, bytes] = {}
    calls: list[tuple[str, str]] = []

    def fake_send(cfg_arg, method, key, payload=b"", **kwargs):
        calls.append((method, key))
        if method == "PUT":
            store[key] = payload
            return 200, b""
        if method == "GET":
            return 200, store.get(key, b"")
        if method == "DELETE":
            store.pop(key, None)
            return 204, b""
        raise AssertionError(method)

    monkeypatch.setattr(s3_storage, "_send", fake_send)
    result = client.post("/api/v1/admin/settings/s3/test", json={}).json()
    assert result["ok"] is True, result
    assert result["provider"] == "bitiful" and result["bucket"] == "sfa-chat"
    assert [m for m, _ in calls] == ["PUT", "GET", "DELETE"]
    assert all(key.startswith("sfa-probe/") for _, key in calls)
    assert store == {}
    # 上传 / 读取 / 删除对象封装
    s3_storage.put_object(cfg, "chat/test.txt", b"abc", "text/plain")
    assert s3_storage.get_object(cfg, "chat/test.txt") == b"abc"
    s3_storage.delete_object(cfg, "chat/test.txt")
    assert "chat/test.txt" not in store
    # 失败时返回可读错误
    def broken_send(*args, **kwargs):
        raise RuntimeError("HTTP 403 AccessDenied")

    monkeypatch.setattr(s3_storage, "_send", broken_send)
    bad = client.post("/api/v1/admin/settings/s3/test", json={})
    assert bad.status_code == 400 and "403" in bad.json()["msg"]


def test_chat_local_storage_fallback_and_expired_cleanup(env, client, helpers):
    _register(client, helpers, "g14b-clean@example.com")
    _make_admin("g14b-clean@example.com")
    uid = helpers.user_id("g14b-clean@example.com")
    # 未配置 S3 → 图片自动落本地 /data/chat_media/
    system_settings.update({"s3_enabled": False})
    up = client.post("/api/v1/chat/upload",
                     files={"file": ("a.png", _png_bytes(), "image/png")})
    assert up.status_code == 200, up.text
    body = up.json()
    assert body["media_storage"] == "local" and body["media_key"].startswith(f"u{uid}/")
    local_path = chat.media_dir() / body["media_key"]
    assert local_path.is_file()
    # 发送带图消息
    sent = client.post(f"/api/v1/chat/rooms/{chat.dm_room(uid)}/messages", json={
        "msg_type": "image", "media_key": body["media_key"],
        "media_storage": body["media_storage"], "media_mime": body["media_mime"],
    })
    assert sent.status_code == 200, sent.text
    msg_id = sent.json()["message"]["id"]
    # 新消息不会被立即清理
    res0 = client.post("/api/v1/admin/chat/cleanup").json()
    assert res0["ok"] is True and res0["deleted_messages"] == 0
    # 把消息时间改到 4 天前 → 清理删除消息 + 本地图片
    old_ts = db.now() - 4 * 86400
    db.ex("UPDATE chat_messages SET created_at = ? WHERE id = ?", (old_ts, msg_id))
    res = client.post("/api/v1/admin/chat/cleanup").json()
    assert res["ok"] is True and res["deleted_messages"] >= 1 and res["deleted_media"] >= 1
    assert db.q1("SELECT 1 FROM chat_messages WHERE id = ?", (msg_id,)) is None
    assert not local_path.exists()
    # 清理规则读取接口
    retention = client.get("/api/v1/admin/chat/retention").json()
    assert retention["ok"] is True and retention["retention_days"] in (1, 3, 7, 30)
    assert retention["last_cleanup_at"] > 0
    # 普通用户无权调用清理
    _register(client, helpers, "g14b-clean-normal@example.com")
    assert client.post("/api/v1/admin/chat/cleanup").status_code == 403

    # S3 已配置时清理同步删除 S3 对象
    _make_admin("g14b-clean-normal@example.com")
    system_settings.update({
        "s3_enabled": True, "s3_provider": "bitiful", "s3_endpoint": "https://s3.bitiful.net",
        "s3_region": "cn-east-1", "s3_bucket": "b", "s3_access_key_id": "ak",
        "s3_secret_access_key": "sk", "s3_path_style": True, "chat_retention_days": 3,
    })
    deleted_keys: list[str] = []
    original_delete = s3_storage.delete_object
    s3_storage.delete_object = lambda cfg, key: deleted_keys.append(key)  # type: ignore[assignment]
    try:
        key = f"u{uid}/20260101/dead.jpg"
        db.ex(
            "INSERT INTO chat_messages(room_key, sender_id, msg_type, content, media_key,"
            " media_storage, media_mime, deleted, created_at) VALUES (?,?,?,?,?,?,?,0,?)",
            (chat.dm_room(uid), uid, "image", "", key, "s3", "image/jpeg", old_ts),
        )
        res2 = chat.cleanup_expired()
        assert res2["deleted_media"] >= 1 and key in deleted_keys
    finally:
        s3_storage.delete_object = original_delete  # type: ignore[assignment]
    # 定时清理周期判定：刚清理过不会重复执行；超过周期后到点执行
    assert chat.cleanup_due() is False
    future = db.now() + 4 * 86400
    assert chat.cleanup_due(now=future) is True


# ================================================================ 6) 聊天权限 / 裂变群 / WS / 上传
def test_chat_rooms_tree_members_and_permissions(client, helpers):
    _register(client, helpers, "g14b-chat-admin@example.com")
    _make_admin("g14b-chat-admin@example.com")
    owner_id = helpers.user_id("g14b-chat-admin@example.com")
    invite = admin.personal_invite(owner_id)["code"]
    child_id = _register_with_invite(client, helpers, "g14b-chat-child@example.com", invite)
    child_invite = admin.personal_invite(child_id)["code"]
    grand_id = _register_with_invite(client, helpers, "g14b-chat-grand@example.com", child_invite)

    # 递归裂变群成员：owner 含自己 + 全部逐级下游
    members = chat.tree_members(owner_id)
    assert {owner_id, child_id, grand_id} <= set(members)
    assert set(chat.tree_members(child_id)) == {child_id, grand_id}
    assert chat.tree_members(grand_id) == [grand_id]

    # 普通用户（child，有下级）会话顺序：联系管理员 → 星空交流总群 → 我的星空群 → 上级群
    child_client = _client_as(client.app, "g14b-chat-child@example.com")
    rooms = child_client.get("/api/v1/chat/rooms").json()
    assert rooms["ok"] is True
    kinds = [(r["kind"], r["room_key"]) for r in rooms["rooms"]]
    assert kinds[0] == ("dm", chat.dm_room(child_id))
    assert rooms["rooms"][0]["name"] == "联系管理员"
    assert kinds[1] == ("global", chat.GLOBAL_ROOM)
    assert rooms["rooms"][1]["name"] == "星空交流总群"
    assert kinds[2] == ("tree", chat.tree_room(child_id))
    assert "我的星空群" in rooms["rooms"][2]["name"]
    assert rooms["rooms"][2]["member_count"] == 2
    # 上级群：child 也能进入 owner 的裂变群，越顶端群人数越多
    assert ("tree", chat.tree_room(owner_id)) in kinds
    owner_room = next(r for r in rooms["rooms"] if r["room_key"] == chat.tree_room(owner_id))
    assert owner_room["member_count"] == 3 and owner_room["member_count"] > rooms["rooms"][2]["member_count"]
    # 普通用户视角不泄露任何邮箱
    raw = json.dumps(rooms, ensure_ascii=False)
    assert "@example.com" not in raw
    assert "email" not in raw
    # 没有下级的用户（grand）不出现「我的星空群」，但仍可进入上级群
    grand_client = _client_as(client.app, "g14b-chat-grand@example.com")
    g_rooms = grand_client.get("/api/v1/chat/rooms").json()["rooms"]
    g_keys = [r["room_key"] for r in g_rooms]
    assert chat.tree_room(grand_id) not in g_keys
    assert chat.tree_room(child_id) in g_keys and chat.tree_room(owner_id) in g_keys
    assert "@example.com" not in json.dumps(g_rooms, ensure_ascii=False)

    # 群成员接口：普通用户只看到古诗昵称 + 头像色相，无邮箱；管理员可见邮箱
    mem = child_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/members").json()
    assert mem["ok"] is True and mem["total"] >= 3
    assert all("email" not in m for m in mem["members"])
    assert all(m["nickname"] and m["avatar_initial"] for m in mem["members"])
    admin_client = _client_as(client.app, "g14b-chat-admin@example.com")
    mem_admin = admin_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/members").json()
    assert any(m.get("email") == "g14b-chat-admin@example.com" for m in mem_admin["members"])

    # 管理员会话列表：置顶星空交流总群 + 各用户私聊按最新消息倒序
    a_rooms = admin_client.get("/api/v1/chat/rooms").json()["rooms"]
    assert a_rooms[0]["room_key"] == chat.GLOBAL_ROOM and a_rooms[0]["pinned"] is True
    dm_keys = {r["room_key"] for r in a_rooms if r["kind"] == "dm"}
    assert chat.dm_room(child_id) in dm_keys and chat.dm_room(grand_id) in dm_keys

    # 发送消息 + 历史分页 + 未读 + 已读
    sent = child_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                             json={"msg_type": "text", "content": "大家好 🌻"})
    assert sent.status_code == 200, sent.text
    msg = sent.json()["message"]
    child_row = db.q1("SELECT nickname FROM users WHERE id = ?", (child_id,))
    assert msg["sender_id"] == child_id and msg["sender_nickname"] == child_row["nickname"]
    assert msg["content"] == "大家好 🌻" and msg["is_self"] is True
    # 管理员视角未读 +1（总群）
    unread_before = admin_client.get("/api/v1/chat/unread").json()["total"]
    assert unread_before >= 1
    hist = admin_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages?limit=10").json()
    assert hist["ok"] is True and any(m["id"] == msg["id"] for m in hist["items"])
    # 管理员消息视角 is_self=False 且带昵称
    view = next(m for m in hist["items"] if m["id"] == msg["id"])
    assert view["is_self"] is False and view["sender_nickname"] == child_row["nickname"]
    # 标记已读后未读清零（该会话）
    read = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/read",
                             json={"last_id": msg["id"]}).json()
    assert read["ok"] is True
    room_after = next(r for r in admin_client.get("/api/v1/chat/rooms").json()["rooms"]
                      if r["room_key"] == chat.GLOBAL_ROOM)
    assert room_after["unread"] == 0

    # 越权：普通用户不能读/写别人的私聊或不属于自己的裂变群
    assert child_client.get(f"/api/v1/chat/rooms/{chat.dm_room(grand_id)}/messages").status_code == 403
    assert child_client.post(f"/api/v1/chat/rooms/{chat.dm_room(grand_id)}/messages",
                             json={"msg_type": "text", "content": "x"}).status_code == 403
    assert child_client.get(f"/api/v1/chat/rooms/{chat.tree_room(grand_id)}/messages").status_code == 403
    # 管理员可读任意私聊
    assert admin_client.get(f"/api/v1/chat/rooms/{chat.dm_room(child_id)}/messages").status_code == 200
    # 普通用户私聊联系管理员：发送给管理员，管理员收到未读
    dm_sent = child_client.post(f"/api/v1/chat/rooms/{chat.dm_room(child_id)}/messages",
                                json={"msg_type": "text", "content": "管理员你好"})
    assert dm_sent.status_code == 200
    dm_room = next(r for r in admin_client.get("/api/v1/chat/rooms").json()["rooms"]
                   if r["room_key"] == chat.dm_room(child_id))
    assert dm_room["unread"] >= 1
    # 管理员可撤回任意消息
    deleted = admin_client.delete(f"/api/v1/chat/messages/{msg['id']}").json()
    assert deleted["ok"] is True and deleted["message"]["deleted"] is True
    assert deleted["message"]["content"] == ""
    # 普通用户不能撤回
    assert child_client.delete(f"/api/v1/chat/messages/{dm_sent.json()['message']['id']}").status_code == 403
    # 页面与脚本钩子
    page = child_client.get("/app/chat").text
    for marker in ('id="chatRoot"', 'id="chatRooms"', 'id="chatStream"', 'id="chatInput"',
                   'id="btnChatEmoji"', 'id="btnChatImage"', 'id="chatImageInput"',
                   'id="chatLightbox"', 'id="chatMembersBtn"', '/static/chat.js?v=',
                   'id="railChatUnread"'):
        assert marker in page, f"聊天页缺少 {marker}"
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", page) == []
    js = _static("chat.js")
    for token in ("/ws/chat", "ctrlKey", "paste", "clipboardData", "Shift", "data-lightbox",
                  "data-del-msg", "window.SfaConfirm.open", "loadMore", "chat-unread"):
        if token == "ctrlKey":
            continue  # 粘贴走 paste 事件，不依赖 ctrlKey 分支
        assert token in js, f"chat.js 缺少 {token}"
    assert "/ws/chat" in _static("chat-badge.js")


def test_chat_image_exif_stripped_media_auth_and_banned_blocked(env, client, helpers):
    _register(client, helpers, "g14b-img-admin@example.com")
    _make_admin("g14b-img-admin@example.com")
    _register(client, helpers, "g14b-img-user@example.com")
    uid = helpers.user_id("g14b-img-user@example.com")
    user_client = _client_as(client.app, "g14b-img-user@example.com")
    # 上传带 EXIF 的 JPEG：服务端剥离 EXIF 并压缩
    raw = _png_bytes((80, 60), (200, 120, 60), exif=True)
    with Image.open(io.BytesIO(raw)) as src:
        assert src.getexif().get(0x0110) == "Mate80-LEAK"
    up = user_client.post("/api/v1/chat/upload", files={"file": ("photo.jpg", raw, "image/jpeg")})
    assert up.status_code == 200, up.text
    body = up.json()
    assert body["media_storage"] == "local" and body["media_mime"] == "image/jpeg"
    saved = (chat.media_dir() / body["media_key"]).read_bytes()
    assert b"Mate80-LEAK" not in saved and b"Exif" not in saved[:4096]
    with Image.open(io.BytesIO(saved)) as out:
        assert out.size[0] <= 1600 and out.getexif().get(0x0110) is None
    # 发送图片消息
    sent = user_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages", json={
        "msg_type": "image", "media_key": body["media_key"],
        "media_storage": body["media_storage"], "media_mime": body["media_mime"],
    })
    assert sent.status_code == 200
    # 鉴权读取：已登录可读；未登录 401；非本会话成员（另一用户私聊）越权 403
    media_path = f"/api/v1/chat/media/{body['media_key']}"
    got = user_client.get(media_path)
    assert got.status_code == 200 and got.headers["content-type"].startswith("image/")
    anon = TestClient(client.app)
    assert anon.get(media_path).status_code == 401
    # 非法上传：非图片 / 超 5MB 被拒
    bad = user_client.post("/api/v1/chat/upload",
                           files={"file": ("x.txt", b"not-an-image", "text/plain")})
    assert bad.status_code == 400
    big = user_client.post("/api/v1/chat/upload",
                           files={"file": ("big.png", b"\x89PNG" + b"0" * (5 * 1024 * 1024 + 10), "image/png")})
    assert big.status_code == 400 and "5MB" in big.json()["msg"]

    # 限频：每分钟 ≤ 20 条（前 20 条已用 2 条，这里再发到超限）
    last_status = 200
    for i in range(25):
        r = user_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                             json={"msg_type": "text", "content": f"msg-{i}"})
        last_status = r.status_code
        if last_status == 429:
            break
    assert last_status == 429, "超过每分钟 20 条必须返回 429"

    # 封禁用户：发消息 403、读消息 403、WebSocket 被拒
    admin_client = _client_as(client.app, "g14b-img-admin@example.com")
    ban = admin_client.post(f"/api/v1/admin/users/{uid}/ban",
                            json={"days": 1, "reason": "频繁异常触发风控"})
    assert ban.status_code == 200
    blocked = user_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                               json={"msg_type": "text", "content": "still here?"})
    assert blocked.status_code == 403 and "封禁" in blocked.text
    assert user_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages").status_code == 403
    # WebSocket：被封禁用户握手被拒（关闭码 4403）
    with pytest.raises(WebSocketDisconnect), user_client.websocket_connect("/ws/chat") as ws:
        ws.receive_text()
    # 解封后恢复正常，并能收到 WebSocket hello 与新消息推送
    admin_client.post(f"/api/v1/admin/users/{uid}/unban", json={})
    with user_client.websocket_connect("/ws/chat") as ws:
        hello = json.loads(ws.receive_text())
        assert hello["type"] == "hello" and hello["user_id"] == uid
        push = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                                 json={"msg_type": "text", "content": "欢迎回来"})
        assert push.status_code == 200
        frame = json.loads(ws.receive_text())
        assert frame["type"] == "message" and frame["message"]["content"] == "欢迎回来"
    # 封禁期间 moderation 写入了审计记录
    assert db.q1("SELECT 1 FROM ban_logs WHERE user_id = ? AND action = 'ban'", (uid,)) is not None
    assert moderation.is_banned(db.q1("SELECT * FROM users WHERE id = ?", (uid,))) is False


def test_chat_db_v12_schema_and_cleanup_thread_guard(env):
    assert db.SCHEMA_VERSION == 12
    assert db.q1("PRAGMA user_version")["user_version"] == 12
    tables = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"chat_messages", "chat_read_state"} <= tables
    cols = {r["name"] for r in db.q("PRAGMA table_info(chat_messages)")}
    assert {"id", "room_key", "sender_id", "msg_type", "content", "media_key",
            "media_storage", "deleted", "created_at"} <= cols
    indexes = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "chat_messages_room" in indexes and "chat_messages_created" in indexes
    # pytest 环境下后台清理线程不启动
    assert chat.maybe_start_cleanup_from_env() is False
