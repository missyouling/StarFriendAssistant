"""Gate 14E：聊天进阶交互（右侧成员抽屉 + 搜索 + 页内名片 + 引用 / @成员）+ 全站本地确定性扁平卡通 SVG 头像。

覆盖：
  1. 本地确定性扁平卡通 SVG 头像端点 GET /api/v1/avatar/{seed}.svg：
     - 返回合法 image/svg+xml、Cache-Control: public, max-age=86400；
     - 相同 seed 输出完全一致、不同 seed 输出不同（数万种不重样）；
     - 非法 seed（路径穿越 / 尖括号 / 引号 / 超长 / 空）一律 400 拒绝，防 XSS / 注入；
     - 管理员专属宇航员 / 星光徽章与普通用户卡通角色存在明确差异；
     - 仓库零外部头像 CDN URL（dicebear / gravatar 等）；
  2. 群成员栏：GET /api/v1/chat/rooms/{room_key}/members 自动排除已封禁成员并附带头像 seed；
  3. 页内「个人信息卡片」GET /api/v1/chat/member-card/{user_id} 严格隐私分级：
     - 普通用户查看他人：只有头像 / 昵称 / 角色 / 客户端徽章 / 在线 / 注册加入天数，
       绝不包含邮箱、流量、设备端口、封禁细节；
     - 管理员查看任意成员：额外返回邮箱、本次 / 累计在线时长、累计流量、异常状态标签、
       封禁状态与用户管理裂变树链接所需字段；
  4. DB v12 → v13 向后兼容迁移：chat_messages 新增 reply_to_msg_id / mentions_json，
     存量消息默认 0 / '[]'，重复初始化幂等；
  5. 消息引用回复：持久化 reply_to_msg_id，返回 reply 摘要；原消息撤回 / 删除后引用态安全
     返回「原消息已撤回」；跨房间或不存在引用被拒或忽略（不越权泄露）；
  6. @群成员：正文 @昵称 解析并校验该群有效成员写入 mentions_json；未在群内 / 已封禁用户不记录；
     会话列表 has_mention 驱动 [有人@我]，已读后清除；
  7. 前端静态守卫：右侧滑出成员栏、搜索成员、页内名片、@候选浮层、引用预览条 / 引用块、
     新消息胶囊、全站头像替换、用户管理头像替换；零外部头像 CDN；零内联脚本。
  8. 服务状态页首屏防闪烁：status.html 后端注入 cf_enabled 标记，图表容器初始不展示旧图，
     仅显示与最终图表等高的骨架屏，cf-monitor.js 首次数据返回后再切换降级 / 新版图表。
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import avatar, chat, db, nicknames, security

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


def _client_as(app, email: str) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _insert_user(email: str, *, role: str = "user", banned_until: int = 0) -> int:
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    nick = nicknames.ADMIN_NICKNAME if role == "admin" else nicknames.pick_nickname(email, taken)
    return int(db.ex(
        "INSERT INTO users(email, role, status, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, active_channel, allowed_channel, nickname, banned_until,"
        " created_at) VALUES (?, ?, 'active', ?, ?, ?, '', 'any', ?, ?, ?)",
        (email, role, "2026-12-15", db.now() - 86400 * 10, db.now() - 86400 * 10, nick,
         banned_until, db.now() - 86400 * 10)))


# ================================================================ 1) 本地确定性卡通 SVG 头像
def test_avatar_svg_deterministic_valid_and_rejects_bad_seed(client, helpers):
    _register(client, helpers, "g14e-avatar@example.com")
    # 普通用户种子：合法 image/svg+xml + 24h 公共缓存
    r1 = client.get("/api/v1/avatar/u-7-abc123def456.svg")
    assert r1.status_code == 200, r1.text
    assert r1.headers["content-type"].startswith("image/svg+xml")
    assert "public" in r1.headers["cache-control"]
    assert "max-age=86400" in r1.headers["cache-control"]
    svg1 = r1.text
    assert svg1.lstrip().startswith("<svg") and "</svg>" in svg1
    assert 'viewBox="0 0 64 64"' in svg1
    assert "<script" not in svg1.lower() and "onload=" not in svg1.lower()
    # 相同 seed 确定性完全一致（两次请求逐字节一致）
    r2 = client.get("/api/v1/avatar/u-7-abc123def456.svg")
    assert r2.status_code == 200 and r2.text == svg1
    # 不同 seed 输出不同（数万种不重样）
    r3 = client.get("/api/v1/avatar/u-8-abc123def456.svg")
    assert r3.status_code == 200 and r3.text != svg1
    samples = {client.get(f"/api/v1/avatar/u-{i}-seed{i}.svg").text for i in range(30)}
    assert len(samples) >= 28, "不同 seed 头像应高度多样"
    # 管理员专属头像：seed=admin 或 admin-* 为宇航员 / 星光徽章，与普通角色明显不同
    admin_svg = client.get("/api/v1/avatar/admin.svg").text
    assert admin_svg != svg1
    assert avatar.is_admin_seed("admin") and avatar.is_admin_seed("admin-1")
    assert not avatar.is_admin_seed("u-1-x")
    assert "data-avatar-kind=\"admin\"" in admin_svg or "avatar-admin" in admin_svg
    assert avatar.KIND_ADMIN in admin_svg
    assert avatar.KIND_USER in svg1
    # 非法 seed 拒绝（防 XSS / 注入 / 路径穿越 / 超长）
    for bad in ("<script>alert(1)</script>", "a\"onload=\"x", "a'b", "a/b", "a\\b", "a..b",
                "x" * 80, "%3Cscript%3E", "a b", "a;b", "a$b", "a<b"):
        resp = client.get(f"/api/v1/avatar/{bad}.svg")
        assert resp.status_code in (400, 404, 422), f"非法 seed 应拒绝: {bad!r} -> {resp.status_code}"
        assert "<script" not in resp.text.lower()
    # 空 seed（仅 .svg）拒绝
    assert client.get("/api/v1/avatar/.svg").status_code in (400, 404, 422)
    # 合法字符集：字母数字下划线与短横线
    assert client.get("/api/v1/avatar/U_1-aZ09.svg").status_code == 200
    # 匿名可访问（头像为公开确定性图案，不含隐私）
    anon = TestClient(client.app)
    anon.cookies.clear()
    assert anon.get("/api/v1/avatar/admin.svg").status_code == 200


def test_avatar_module_local_only_no_external_cdn():
    src = _text(ROOT / "sfa_web" / "avatar.py")
    # 100% 本地确定性：基于 SHA-256 派生，不依赖网络 / 随机 / 时间
    assert "hashlib.sha256" in src
    assert "random" not in src
    assert "urllib" not in src and "requests" not in src
    # 除 SVG 标准命名空间外不允许任何外部 URL
    stripped = src.replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in stripped and "https://" not in stripped
    # 全站零外部头像 CDN
    forbidden = ("dicebear", "gravatar", "api.dicebear", "robohash", "ui-avatars", "cravatar")
    for rel in ("sfa_web/avatar.py", "sfa_web/static/chat.js", "sfa_web/static/user-admin.js",
                "sfa_web/templates/chat.html", "sfa_web/templates/users.html"):
        content = _text(ROOT / rel).lower()
        for token in forbidden:
            assert token not in content, f"{rel} 不应出现外部头像 CDN {token}"


# ================================================================ 2) 群成员栏（排除封禁 + 头像 seed）
def test_chat_members_exclude_banned_and_expose_avatar_seed(client, helpers):
    _register(client, helpers, "g14e-mem-admin@example.com")
    admin_id = _make_admin("g14e-mem-admin@example.com")
    _register(client, helpers, "g14e-mem-u1@example.com")
    u1_id = helpers.user_id("g14e-mem-u1@example.com")
    u2_id = _insert_user("g14e-mem-u2@example.com")
    admin_client = _client_as(client.app, "g14e-mem-admin@example.com")
    u1_client = _client_as(client.app, "g14e-mem-u1@example.com")
    assert u2_id > 0
    # 封禁 u2
    ban = admin_client.post(f"/api/v1/admin/users/{u2_id}/ban",
                            json={"days": 3, "reason": "账号违规共享或滥用"})
    assert ban.status_code == 200
    # 群成员接口自动排除已封禁成员，且普通用户视角不泄露邮箱
    mem = u1_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/members").json()
    assert mem["ok"] is True
    ids = [m["user_id"] for m in mem["members"]]
    assert u2_id not in ids, "群成员栏必须自动排除已封禁成员"
    assert admin_id in ids and u1_id in ids
    for m in mem["members"]:
        assert m["avatar_seed"] and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", m["avatar_seed"])
        assert "email" not in m
    # 管理员视角可看到邮箱与封禁标记字段（仅接口层），但已封禁成员同样不出现在群成员列表
    mem_admin = admin_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/members").json()
    assert u2_id not in [m["user_id"] for m in mem_admin["members"]]
    # 裂变群同样排除封禁成员
    tree_mem = u1_client.get(f"/api/v1/chat/rooms/{chat.tree_room(admin_id)}/members").json()
    if tree_mem.get("ok"):
        assert u2_id not in [m["user_id"] for m in tree_mem["members"]]


# ================================================================ 3) 页内名片严格隐私分级
def test_member_card_privacy_grading_normal_vs_admin(client, helpers):
    _register(client, helpers, "g14e-card-admin@example.com")
    admin_id = _make_admin("g14e-card-admin@example.com")
    _register(client, helpers, "g14e-card-u1@example.com")
    u1_id = helpers.user_id("g14e-card-u1@example.com")
    _register(client, helpers, "g14e-card-u2@example.com")
    # 给 u1 造设备流量与在线时长、封禁细节
    db.ex("UPDATE devices SET total_down_bytes = ?, total_online_seconds = ?, remote_port = 10999"
          " WHERE user_id = ? AND revoked_at = 0", (3 * 1024 ** 3, 7200, u1_id))
    db.ex("INSERT INTO task_duration(user_id, session_started_at, last_settle_at, total_seconds,"
          " updated_at) VALUES (?, ?, ?, 3600, ?) ON CONFLICT(user_id) DO UPDATE SET"
          " total_seconds = 3600",
          (u1_id, db.now() - 600, db.now() - 600, db.now()))
    admin_client = _client_as(client.app, "g14e-card-admin@example.com")
    u2_client = _client_as(client.app, "g14e-card-u2@example.com")

    # 普通用户查看他人：仅基础公开字段
    normal = u2_client.get(f"/api/v1/chat/member-card/{u1_id}").json()
    assert normal["ok"] is True
    card = normal["card"]
    assert card["user_id"] == u1_id
    assert card["nickname"] and card["avatar_seed"]
    assert card["role_label"] in ("管理员", "普通用户")
    assert card["client_label"] in ("星空助手", "FRP助手", "未绑定")
    assert isinstance(card["online"], bool)
    assert card["joined_days"] >= 1 and card["registered_at"] > 0
    assert card["viewer_is_admin"] is False
    # 严格隐私分级：普通用户绝不拿到邮箱 / 流量 / 时长 / 设备端口 / 封禁细节
    for secret_key in ("email", "total_down_bytes", "total_online_seconds", "session_seconds",
                       "total_seconds", "remote_port", "ban_reason", "banned_until", "ban",
                       "tags", "ai_tags", "device"):
        assert secret_key not in card, f"普通用户名片不得泄露 {secret_key}"
    raw = str(normal)
    assert "@example.com" not in raw and "10999" not in raw and "3.00 GB" not in raw
    # 普通用户可看到「@TA」能力标记，但不能发私聊 / 封禁
    assert card["can_mention"] in (True, False)
    assert card.get("can_dm") is True and card.get("can_ban") is False

    # 管理员查看任意成员：完整字段
    full = admin_client.get(f"/api/v1/chat/member-card/{u1_id}").json()
    assert full["ok"] is True
    acard = full["card"]
    assert acard["email"] == "g14e-card-u1@example.com"
    assert acard["viewer_is_admin"] is True
    assert acard["session_seconds"] >= 600
    assert acard["total_seconds"] >= 3600
    assert acard["total_down_bytes"] == 3 * 1024 ** 3
    assert acard["client_label"] in ("星空助手", "FRP助手", "未绑定")
    assert isinstance(acard["tags"], list) and isinstance(acard["ai_tags"], list)
    assert "banned" in acard and acard["banned"] is False
    assert acard["can_ban"] is True
    assert acard["can_dm"] is True
    assert acard["users_link"] == f"/app/users#users-{u1_id}"
    # 管理员查看自身：不可封禁自己 / 不发私聊
    self_card = admin_client.get(f"/api/v1/chat/member-card/{admin_id}").json()["card"]
    assert self_card["is_self"] is True
    assert self_card["can_ban"] is False and self_card["can_dm"] is False
    assert self_card["role_label"] == "管理员"
    # 管理员名片头像为管理员专属宇航员 / 徽章
    assert avatar.is_admin_seed(self_card["avatar_seed"])
    # 不存在用户 404；未登录 401
    assert admin_client.get("/api/v1/chat/member-card/999999").status_code == 404
    anon = TestClient(client.app)
    anon.cookies.clear()
    assert anon.get(f"/api/v1/chat/member-card/{u1_id}").status_code == 401


# ================================================================ 4) DB v13 迁移向后兼容
def test_db_v13_migration_backward_compatible(tmp_path, monkeypatch):
    assert db.SCHEMA_VERSION >= 14
    # 构造 v12 旧库（chat_messages 无 reply_to_msg_id / mentions_json），存量消息必须保留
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
            nickname TEXT NOT NULL DEFAULT '',
            banned_until INTEGER NOT NULL DEFAULT 0,
            ban_reason TEXT NOT NULL DEFAULT '',
            banned_at INTEGER NOT NULL DEFAULT 0,
            banned_by INTEGER NOT NULL DEFAULT 0,
            ai_tags_json TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            last_login_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_key TEXT NOT NULL,
            sender_id INTEGER NOT NULL,
            msg_type TEXT NOT NULL DEFAULT 'text',
            content TEXT NOT NULL DEFAULT '',
            media_key TEXT NOT NULL DEFAULT '',
            media_storage TEXT NOT NULL DEFAULT 'local',
            media_mime TEXT NOT NULL DEFAULT '',
            deleted INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        INSERT INTO users(email, role, nickname, created_at) VALUES
            ('legacy-v12@example.com', 'user', '旧版用户', 1700000000);
        INSERT INTO chat_messages(room_key, sender_id, msg_type, content, created_at) VALUES
            ('group:global', 1, 'text', 'v12 存量消息', 1700000100);
        PRAGMA user_version = 12;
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
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    cols = {r["name"] for r in db.q("PRAGMA table_info(chat_messages)")}
    assert {"reply_to_msg_id", "mentions_json"} <= cols
    legacy = db.q1("SELECT * FROM chat_messages WHERE content = 'v12 存量消息'")
    assert legacy is not None
    assert legacy["reply_to_msg_id"] == 0 and legacy["mentions_json"] == "[]"
    # 重复迁移幂等
    db.init()
    db.init()
    assert db.q1("SELECT COUNT(*) AS n FROM chat_messages")["n"] == 1
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION


# ================================================================ 5) 引用回复
def test_chat_reply_persistence_and_deleted_quote_safe(client, helpers):
    _register(client, helpers, "g14e-reply-admin@example.com")
    _make_admin("g14e-reply-admin@example.com")
    _register(client, helpers, "g14e-reply-u1@example.com")
    u1_id = helpers.user_id("g14e-reply-u1@example.com")
    admin_client = _client_as(client.app, "g14e-reply-admin@example.com")
    u1_client = _client_as(client.app, "g14e-reply-u1@example.com")
    # 原消息
    orig = u1_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                          json={"msg_type": "text", "content": "这是一条将被引用的消息"})
    assert orig.status_code == 200
    orig_id = orig.json()["message"]["id"]
    # 引用回复
    rep = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                            json={"msg_type": "text", "content": "收到，我来回复你", "reply_to": orig_id})
    assert rep.status_code == 200, rep.text
    msg = rep.json()["message"]
    assert msg["reply_to_msg_id"] == orig_id
    assert msg["reply"] is not None
    assert msg["reply"]["id"] == orig_id
    assert msg["reply"]["sender_nickname"]
    assert msg["reply"]["summary"].startswith("这是一条将被引用的消息")
    assert msg["reply"]["deleted"] is False
    # 持久化落库
    row = db.q1("SELECT reply_to_msg_id, mentions_json FROM chat_messages WHERE id = ?", (msg["id"],))
    assert row["reply_to_msg_id"] == orig_id and row["mentions_json"] == "[]"
    # 历史分页返回引用态
    hist = u1_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages?limit=10").json()
    view = next(m for m in hist["items"] if m["id"] == msg["id"])
    assert view["reply_to_msg_id"] == orig_id and view["reply"]["id"] == orig_id
    # 原消息撤回后：引用态安全返回「原消息已撤回」，不泄露原正文
    deleted = admin_client.delete(f"/api/v1/chat/messages/{orig_id}").json()
    assert deleted["ok"] is True
    hist2 = u1_client.get(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages?limit=10").json()
    view2 = next(m for m in hist2["items"] if m["id"] == msg["id"])
    assert view2["reply"] is not None and view2["reply"]["deleted"] is True
    assert view2["reply"]["summary"] == "原消息已撤回"
    assert "将被引用" not in str(view2["reply"])
    # 图片原消息：摘要为 [图片]
    up = client.post("/api/v1/chat/upload", files={"file": ("a.png", _tiny_png(), "image/png")})
    assert up.status_code == 200
    upj = up.json()
    img_msg = u1_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages", json={
        "msg_type": "image", "content": "", "media_key": upj["media_key"],
        "media_storage": upj["media_storage"], "media_mime": upj["media_mime"]}).json()["message"]
    rep2 = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                             json={"msg_type": "text", "content": "好图", "reply_to": img_msg["id"]})
    assert rep2.status_code == 200
    assert rep2.json()["message"]["reply"]["summary"] == "[图片]"
    # 引用不存在的消息：拒绝（400）或忽略为无引用，但绝不 500
    bad = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                            json={"msg_type": "text", "content": "引用不存在", "reply_to": 999999})
    assert bad.status_code in (200, 400)
    if bad.status_code == 200:
        assert bad.json()["message"]["reply_to_msg_id"] == 0
    # 引用其他房间消息：不得跨房间泄露摘要
    dm = u1_client.post(f"/api/v1/chat/rooms/{chat.dm_room(u1_id)}/messages",
                        json={"msg_type": "text", "content": "私聊秘密消息"}).json()["message"]
    cross = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                              json={"msg_type": "text", "content": "跨房引用", "reply_to": dm["id"]})
    assert cross.status_code in (200, 400)
    if cross.status_code == 200:
        cm = cross.json()["message"]
        assert cm["reply_to_msg_id"] == 0 or (cm["reply"] or {}).get("summary") != "私聊秘密消息"
        assert "私聊秘密" not in str(cm.get("reply"))


def _tiny_png() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (120, 170, 230)).save(buf, format="PNG")
    return buf.getvalue()


# ================================================================ 6) @群成员与 [有人@我]
def test_chat_mentions_recorded_and_has_mention_cleared_after_read(client, helpers):
    _register(client, helpers, "g14e-at-admin@example.com")
    _make_admin("g14e-at-admin@example.com")
    _register(client, helpers, "g14e-at-u1@example.com")
    u1_id = helpers.user_id("g14e-at-u1@example.com")
    u2_id = _insert_user("g14e-at-u2@example.com")
    banned_id = _insert_user("g14e-at-banned@example.com", banned_until=-1)
    admin_client = _client_as(client.app, "g14e-at-admin@example.com")
    u1_client = _client_as(client.app, "g14e-at-u1@example.com")
    u1_nick = db.q1("SELECT nickname FROM users WHERE id = ?", (u1_id,))["nickname"]
    u2_nick = db.q1("SELECT nickname FROM users WHERE id = ?", (u2_id,))["nickname"]
    banned_nick = db.q1("SELECT nickname FROM users WHERE id = ?", (banned_id,))["nickname"]
    # 先让 u1 已读总群（确保之前消息不影响未读判断）
    mark0 = db.q1("SELECT MAX(id) AS m FROM chat_messages WHERE room_key = ?",
                  (chat.GLOBAL_ROOM,))["m"] or 0
    u1_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/read", json={"last_id": int(mark0)})
    # 管理员发一条 @u1 的群消息（同时文本里 @ 已封禁用户，不应记录）
    body = f"@{u1_nick} 请看一下工单，另外 @{u2_nick} 也同步一下，@{banned_nick} 不用管"
    sent = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                             json={"msg_type": "text", "content": body})
    assert sent.status_code == 200, sent.text
    msg = sent.json()["message"]
    assert sorted(msg["mentions"]) == sorted([u1_id, u2_id]), msg["mentions"]
    assert banned_id not in msg["mentions"]
    row = db.q1("SELECT mentions_json FROM chat_messages WHERE id = ?", (msg["id"],))
    assert sorted(__import__("json").loads(row["mentions_json"])) == sorted([u1_id, u2_id])
    # 会话列表：u1 的总群 has_mention=True 且 unread >= 1 → 前端显示 [有人@我]
    rooms_u1 = u1_client.get("/api/v1/chat/rooms").json()["rooms"]
    g_u1 = next(r for r in rooms_u1 if r["room_key"] == chat.GLOBAL_ROOM)
    assert g_u1["has_mention"] is True and g_u1["unread"] >= 1
    # 管理员自己未收到 @ 提及（自己发的消息 sender==uid 不计）
    rooms_admin = admin_client.get("/api/v1/chat/rooms").json()["rooms"]
    g_admin = next(r for r in rooms_admin if r["room_key"] == chat.GLOBAL_ROOM)
    assert g_admin["has_mention"] is False
    # 其他用户（u2 也被 @）：has_mention=True
    # u1 标记已读 → has_mention 清除
    u1_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/read", json={"last_id": msg["id"]})
    rooms_after = u1_client.get("/api/v1/chat/rooms").json()["rooms"]
    g_after = next(r for r in rooms_after if r["room_key"] == chat.GLOBAL_ROOM)
    assert g_after["has_mention"] is False
    # 非群成员（私聊房间）@ 昵称不写入 mentions（私聊不支持 @ 成员）
    dm_sent = admin_client.post(f"/api/v1/chat/rooms/{chat.dm_room(u1_id)}/messages",
                                json={"msg_type": "text", "content": f"@{u1_nick} 私聊里不算 @"})
    assert dm_sent.status_code == 200
    assert dm_sent.json()["message"]["mentions"] == []
    # 未带 @ 的普通消息 mentions 为空
    plain = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                              json={"msg_type": "text", "content": "普通消息无提及"})
    assert plain.json()["message"]["mentions"] == []


# ================================================================ 7) 前端静态守卫（聊天进阶交互 + 全站头像）
def test_chat_frontend_member_drawer_card_mention_reply_and_avatars(client, helpers):
    _register(client, helpers, "g14e-fe-admin@example.com")
    _make_admin("g14e-fe-admin@example.com")
    admin_client = _client_as(client.app, "g14e-fe-admin@example.com")
    page = admin_client.get("/app/chat").text
    # 页面结构：右侧滑出成员栏（含搜索）、页内名片、引用预览条、@ 候选浮层、新消息胶囊、灯箱
    for marker in ('id="chatMembers"', 'id="chatMembersSearch"', 'id="chatMembersList"',
                   'id="chatMemberCard"', 'id="chatMentionPop"', 'id="chatReplyBar"',
                   'id="chatNewMsgPill"', 'id="chatMembersCount"', 'id="chatMembersBtn"',
                   'id="chatLightbox"', '/static/chat.js?v='):
        assert marker in page, f"聊天页缺少 {marker}"
    # 页面不再使用纯首字圆圈头像（初始头像由前端替换为 SVG <img>）
    assert 'id="chatMeAvatar"' in page
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", page) == []
    js = _static("chat.js")
    for token in (
        # 头像
        "/api/v1/avatar/", "avatarImg", "avatarSeed",
        # 右侧滑出成员栏 + 搜索
        "chatMembersSearch", "membersQuery", "paintMembers", "membersOpen",
        # 页内名片
        "/api/v1/chat/member-card/", "openMemberCard", "closeMemberCard", "chatMemberCard",
        "memberCardHtml", "data-card-mention", "data-card-dm",
        # Gate 14I：成员卡片红色操作按钮改为禁言 / 解除禁言
        "data-card-mute", "data-card-unmute", "chatMuteModal", "chatMuteBar",
        # Gate 17A：名片底部「在用户管理中查看裂变树」链接已移除，不再引用 users_link
        # 引用回复
        "replyTo", "chatReplyBar", "replyPreview", "data-reply-msg", "chat-quote",
        "chat-quote-deleted", "scrollToMessage", "data-quote-target", "原消息已撤回",
        # @ 成员
        "chatMentionPop", "mentionState", "insertMention", "data-mention-id",
        "mentions",
        # 新消息胶囊
        "chatNewMsgPill", "NEW_MSG_THRESHOLD", "pendingNew", "scrollToBottom",
        # 会话列表 [有人@我]
        "has_mention", "有人@我", "chat-mention-tag",
    ):
        assert token in js, f"chat.js 缺少 {token}"
    # 样式：右侧滑出 240px 成员栏、隐藏滚动条、名片浮层、@ 浮层、引用块、新消息胶囊、@昵称高亮
    css = _static("app.css")
    for token in (".chat-members-drawer", "width: 240px", ".chat-members-drawer.open",
                  ".chat-member-card", ".chat-mention-pop", ".chat-quote", ".chat-quote-deleted",
                  ".chat-reply-bar", ".chat-new-msg-pill", ".chat-mention-tag", ".chat-at",
                  ".chat-avatar-img", "position: absolute", "translateX(100%)"):
        assert token in css, f"app.css 缺少 {token}"
    # 右侧滑出成员栏隐藏滚动条 + 平滑滚动
    drawer = css[css.index(".chat-members-list {"):]
    drawer = drawer[:drawer.index("}")]
    assert "overflow-y: auto" in drawer and "scrollbar-width: none" in drawer
    # 用户管理页头像替换为 SVG 图片
    users_page = admin_client.get("/app/users").text
    assert 'id="usersRoot"' in users_page
    admin_js = _static("user-admin.js")
    for token in ("/api/v1/avatar/", "avatarImg", "avatarSeed", "user-avatar"):
        assert token in admin_js, f"user-admin.js 缺少头像逻辑 {token}"
    # 全站零外部头像 CDN
    for name in ("chat.js", "user-admin.js", "chat.html", "users.html"):
        text = _text(ROOT / "sfa_web" / ("static" if name.endswith(".js") else "templates") / name).lower()
        for bad in ("dicebear", "gravatar", "robohash", "ui-avatars"):
            assert bad not in text, f"{name} 不应出现外部头像 CDN {bad}"
    # 用户管理列表/裂变树/详情中的纯首字圆圈 avatar 已被替换（无旧 avatarHtml 首字拼接）
    assert "avatar-initial" not in admin_js or "avatarImg" in admin_js


# ================================================================ 8) 服务状态页首屏防闪烁
def test_status_page_no_legacy_flash_skeleton_and_cf_flag(client, helpers):
    _register(client, helpers, "g14e-status@example.com", bind=True)
    html = client.get("/app/status").text
    # 后端注入 cf_enabled 标记（未配置默认 0）
    assert 'data-cf-enabled="0"' in html
    # 旧版降级图表初始隐藏（不再先显示旧图再由 JS 隐藏）
    assert 'id="legacyMonitorPlots" hidden' in html
    # 新版 CF 图表初始隐藏（等首次数据返回再显示）
    assert 'id="cfMonitorPlots" hidden' in html
    # 骨架屏初始可见，且高度与最终图表等高
    assert 'id="monitorSkeleton"' in html
    assert html.count("monitor-skeleton-card") == 2
    # 模板不再默认把旧图设为可见（legacyMonitorPlots 无 hidden 属性 = 缺陷）
    tpl = _template("status.html")
    assert 'id="legacyMonitorPlots" hidden' in tpl
    assert 'id="cfMonitorPlots" hidden' in tpl
    assert 'id="monitorSkeleton"' in tpl
    # 零内联脚本
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    # CSS：骨架屏与图表等高占位，防 CLS
    css = _static("app.css")
    for token in (".monitor-skeleton", ".monitor-skeleton-card", "height: 236px",
                  "@keyframes skeleton-pulse", ".monitor-skeleton[hidden]"):
        assert token in css, f"app.css 缺少骨架屏样式 {token}"
    # cf-monitor.js：初始不再调用 setCfActive(false) 展示旧图；首次数据返回后再决定
    cfjs = _static("cf-monitor.js")
    assert "monitorSkeleton" in cfjs
    assert "setCfActive(false)" not in cfjs[cfjs.rindex("bindPills();"):]
    # 页面脚本顺序：monitor.js 在 cf-monitor.js 之前
    assert html.index("/static/monitor.js?v=") < html.index("/static/cf-monitor.js?v=")
    # monitor.js 不再在首屏无条件渲染旧图（仅当骨架屏隐藏且无 CF 时才绘制旧图）
    mon = _static("monitor.js")
    assert "monitorSkeleton" in mon
