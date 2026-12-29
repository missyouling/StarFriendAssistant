"""Gate 14D：侧边栏排版 + 微信风聊天精修 + 用户管理删除用户 + 邀请码管理重设计 + 全局字体统一 + 连接向导开关。

覆盖：
  1. 侧边栏结构：服务状态下方柔和分割线；管理员顺序 连接向导 / 服务状态 — 自动种植 / 好友采集 / 添加好友 —
     用户管理 / 聊天交流 / 运行日志；普通用户隐藏用户管理，聊天交流位于运行日志正上方；
  2. 全局字体风格统一：用户管理 / 邀请码 / 聊天 / 双栏抽屉去掉等宽代码字体，统一主无衬线 + tabular-nums；
  3. 聊天交流：左侧会话栏自动隐藏已封禁用户；无冗余输入提示文案；自己消息头像最右、气泡在左（DOM 顺序
     头像 → 气泡 → 撤回，row-reverse）；对方头像最左；时间居中合并（5 分钟内不重复）；撤回按钮悬停显现；
     会话栏与消息流隐藏原生滚动条；加高多行输入区（textarea rows=4）；
  4. 用户管理删除用户：DELETE /api/v1/admin/users/{id} 彻底清理关联数据、下游裂变树不报错、被删用户旧
     Cookie 立即失效且无法登录（提示未注册）、禁止删除管理员自身；前端 ⋯ 菜单含「删除用户」二次确认；
  5. 邀请码管理重设计：4 张可点击 KPI 筛选卡（总邀请码 / 可用 / 已使用 / 已过期已撤销）、紧凑单行工具栏
     （搜索 + 状态筛选 + 通道筛选 + 一键清除已过期 + 生成邀请码主按钮）、隐藏滚动条列表 + ⋯ 三点操作菜单
     （复制 / 撤销 / 删除）与生成弹窗；
  6. 用户设置「界面显示」开关 show_onboarding_nav（默认 true；改为 false 后侧边栏隐藏连接向导但
     /app/onboarding 仍可访问）。
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import admin, chat, db, moderation, nicknames, security, user_settings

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


def _rail(html: str) -> str:
    return html[html.index('<aside class="rail"'):html.index("</aside>")]


def _rail_hrefs(html: str) -> list[str]:
    return re.findall(r'<a href="(/app[^"]*)"', _rail(html))


# ================================================================ 1) 侧边栏排版 + 分割线
def test_sidebar_layout_dividers_and_order(client, helpers):
    _register(client, helpers, "g14d-rail-normal@example.com")
    normal_html = client.get("/app/status").text
    n_rail = _rail(normal_html)
    n_hrefs = _rail_hrefs(normal_html)
    # 普通用户：连接向导 / 服务状态 — 自动种植 / 好友采集 / 添加好友 — 聊天交流 / 运行日志
    # Gate 22A-fix2：好友采集移回侧边栏独立页（自动种植正下方、添加好友上方）
    assert n_hrefs == [
        "/app/onboarding", "/app/status", "/app/farm", "/app/collect",
        "/app/friends", "/app/chat", "/app/logs",
    ], n_hrefs
    assert "/app/users" not in n_rail and "用户管理" not in n_rail
    # 好友采集位于自动种植正下方，且无 P2 徽标
    assert n_hrefs.index("/app/collect") == n_hrefs.index("/app/farm") + 1
    assert "好友采集<span" not in n_rail
    # 聊天交流位于运行日志正上方
    assert n_hrefs.index("/app/chat") + 1 == n_hrefs.index("/app/logs")
    # 两条柔和分割线：服务状态下方 1 条 + 添加好友/用户管理之间 1 条
    assert n_rail.count('class="rail-divider"') == 2
    # 服务状态之后紧跟分割线（再是自动种植）
    assert n_rail.index('href="/app/status"') < n_rail.index('class="rail-divider"') < n_rail.index('href="/app/farm"')
    assert n_rail.index('href="/app/friends"') < n_rail.rindex('class="rail-divider"') < n_rail.index('href="/app/chat"')
    # 普通用户导航标签
    for label in ("连接向导", "服务状态", "自动种植", "好友采集",
                  "添加好友", "聊天交流", "运行日志"):
        assert label in n_rail

    # 管理员：用户管理 / 聊天交流 / 运行日志
    _register(client, helpers, "g14d-rail-admin@example.com")
    _make_admin("g14d-rail-admin@example.com")
    admin_html = client.get("/app/status").text
    a_rail = _rail(admin_html)
    a_hrefs = _rail_hrefs(admin_html)
    assert a_hrefs == [
        "/app/onboarding", "/app/status", "/app/farm", "/app/collect",
        "/app/friends", "/app/users", "/app/invites",
        "/app/chat", "/app/logs",
    ], a_hrefs
    assert a_rail.count('class="rail-divider"') == 2
    assert a_rail.index('href="/app/users"') < a_rail.index('href="/app/chat"') < a_rail.index('href="/app/logs"')
    # 服务状态下方分割线（管理员同样）
    assert a_rail.index('href="/app/status"') < a_rail.index('class="rail-divider"') < a_rail.index('href="/app/farm"')
    # 分割线柔和渐变样式
    css = _static("app.css")
    block = css[css.index(".rail-divider {"):]
    block = block[:block.index("}")]
    assert "linear-gradient" in block


# ================================================================ 2) 全局字体风格统一
def test_global_font_style_unified_to_onboarding():
    css = _static("app.css")
    # 全局主字体为无衬线（主题令牌层 theme.css）
    theme_css = _static("theme.css")
    assert "--font-sans" in theme_css and "--font-mono" in theme_css
    assert "font-family: var(--font-sans);" in css
    # Gate 14D 字体统一覆盖段：用户管理 / 邀请码 / 双栏抽屉全部改用 var(--font-sans) + tabular-nums
    marker = "Gate 14D · 侧边栏分割线 + 全局字体风格统一"
    assert marker in css
    seg = css[css.index(marker):]
    for cls in (".user-table", ".invite-table", ".user-drawer", ".user-drawer-body",
                ".user-tree-pane", ".users-page .mono", ".user-drawer .mono",
                ".invite-table .mono", "#panelInvites .mono"):
        assert cls in seg, f"字体统一段缺少 {cls}"
    assert "font-family: var(--font-sans);" in seg
    assert "font-variant-numeric: tabular-nums;" in seg
    # 用户管理独立页模板不再使用等宽类（表格/工具栏/抽屉）
    users_html = _template("users.html")
    assert "mono" not in users_html.replace("monospace", ""), "users.html 仍残留等宽类"
    # 用户管理前端脚本不再输出 mono 类名
    admin_js = _static("user-admin.js")
    assert 'class="' not in admin_js or "mono" not in admin_js
    # 邀请码表格不再生硬等宽代码字体（脚本渲染 .invite-code 不带 mono；个人专属码保留 code 元素但 CSS 统一无衬线）
    # Gate 17A：邀请码管理脚本迁至 invites.js、页面迁至 invites.html
    invites_js = _static("invites.js")
    assert '<span class="invite-code">' in invites_js and "invite-code mono" not in invites_js
    invites_html = _template("invites.html")
    invites = invites_html[invites_html.index('id="panelInvites"'):]
    assert 'id="invites-table"' in invites and "invite-code mono" not in invites


# ================================================================ 3) 微信风聊天精修
def test_chat_wechat_polish_banned_filtered_bubbles_and_composer(client, helpers):
    _register(client, helpers, "g14d-chat-admin@example.com")
    _make_admin("g14d-chat-admin@example.com")
    _register(client, helpers, "g14d-chat-u1@example.com")
    _register(client, helpers, "g14d-chat-u2@example.com")
    u1_id = helpers.user_id("g14d-chat-u1@example.com")
    u2_id = helpers.user_id("g14d-chat-u2@example.com")
    admin_client = _client_as(client.app, "g14d-chat-admin@example.com")
    u1_client = _client_as(client.app, "g14d-chat-u1@example.com")

    # 管理员会话列表：默认包含 u1 / u2 私聊入口
    rooms = admin_client.get("/api/v1/chat/rooms").json()["rooms"]
    dm_keys = {r["room_key"] for r in rooms if r["kind"] == "dm"}
    assert chat.dm_room(u1_id) in dm_keys and chat.dm_room(u2_id) in dm_keys

    # 封禁 u2：左侧会话栏自动隐藏其私聊入口（不再出现带「已封禁」标签的入口）
    ban = admin_client.post(f"/api/v1/admin/users/{u2_id}/ban",
                            json={"days": 3, "reason": "账号违规共享或滥用"})
    assert ban.status_code == 200
    rooms_after = admin_client.get("/api/v1/chat/rooms").json()["rooms"]
    dm_after = {r["room_key"] for r in rooms_after if r["kind"] == "dm"}
    assert chat.dm_room(u2_id) not in dm_after
    assert chat.dm_room(u1_id) in dm_after
    assert all(not r.get("peer_banned") for r in rooms_after), "会话列表不应再出现已封禁用户入口"
    # 普通用户视角：若上级被封禁，不显示其裂变群入口（无上级封禁时正常）
    u1_rooms = u1_client.get("/api/v1/chat/rooms").json()["rooms"]
    assert all(r["room_key"] != chat.dm_room(u2_id) for r in u1_rooms)

    # 发送消息用于渲染检查（管理员向 u1 私聊 + 总群）
    sent = admin_client.post(f"/api/v1/chat/rooms/{chat.dm_room(u1_id)}/messages",
                             json={"msg_type": "text", "content": "你好，测试消息"})
    assert sent.status_code == 200
    gsent = admin_client.post(f"/api/v1/chat/rooms/{chat.GLOBAL_ROOM}/messages",
                              json={"msg_type": "text", "content": "总群测试"})
    assert gsent.status_code == 200

    # 页面：去掉冗余输入提示文案；加高多行 textarea（rows=4）；无「已封禁」常驻标签生成逻辑
    page = u1_client.get("/app/chat").text
    assert "Enter 发送 · Shift+Enter 换行 · 支持 Ctrl+V 粘贴截图" not in page
    assert "Ctrl+V 粘贴截图" not in page
    assert re.search(r'<textarea id="chatInput"[^>]*rows="4"', page), "输入区应改为加高多行 textarea"
    assert "chat-composer-hint" in page and 'id="chatComposerHint"' in page
    assert 'id="btnChatEmoji"' in page and 'id="btnChatImage"' in page and 'id="btnChatSend"' in page
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", page) == []

    # 前端脚本：隐藏封禁入口 / 居中时间合并 / 悬停撤回 / 自己头像最右气泡在左 / 无默认提示
    js = _static("chat.js")
    for token in ("r.peer_banned", "TIME_MERGE_SECONDS", "chat-time-sep", "chat-bubble-name",
                  "chat-msg' + (self ? ' self' : '')", "resetComposerHint", "Math.max(104", "180"):
        assert token in js, f"chat.js 缺少 {token}"
    assert "Enter 发送 · Shift+Enter 换行 · 支持 Ctrl+V 粘贴截图" not in js
    assert "chat-banned-tag" not in js.split("function paintMembers")[0], "会话列表不应再渲染已封禁标签"
    # 自己消息 DOM：头像 → 气泡 → 撤回（row-reverse 下头像在最右、气泡居中、撤回在气泡左侧）
    msg_fn = js[js.index("function messageHtml"):js.index("function paintMessages")]
    ret = msg_fn[msg_fn.index("'<div class=\"chat-msg"):]
    assert ret.index("avatar +") < ret.index("chat-bubble-wrap") < ret.index("delBtn")
    assert 'class="chat-time"' not in msg_fn, "消息气泡不应再常驻时间戳"
    assert 'class="chat-bubble-meta"' not in msg_fn
    # 时间条居中合并：5 分钟窗口
    assert "var TIME_MERGE_SECONDS = 300;" in js
    assert "gap > TIME_MERGE_SECONDS" in js
    # 撤回按钮仅在悬停显现（CSS opacity: 0 + :hover opacity: 1）
    css = _static("app.css")
    del_block = css[css.index(".chat-del-btn {"):]
    del_block = del_block[:del_block.index("}")]
    assert "opacity: 0" in del_block
    hover_block = css[css.index(".chat-msg:hover .chat-del-btn"):]
    hover_block = hover_block[:hover_block.index("}")]
    assert "opacity: 1" in hover_block
    # 左侧会话栏与右侧消息流隐藏原生滚动条但支持滚动
    for cls in (".chat-rooms", ".chat-stream"):
        block = css[css.index(cls + " {"):]
        block = block[:block.index("}")]
        assert "overflow-y: auto" in block and "scrollbar-width: none" in block, f"{cls} 必须隐藏滚动条并支持滚动"
    assert ".chat-rooms::-webkit-scrollbar { display: none;" in css
    assert ".chat-stream::-webkit-scrollbar { display: none;" in css
    # 自己消息行 row-reverse（头像最右）+ 气泡圆角柔和
    assert ".chat-msg.self { flex-direction: row-reverse; }" in css
    # 输入区加高（min-height 104px）与右下角发送按钮
    ta = css[css.index(".chat-input-row textarea {"):]
    ta = ta[:ta.index("}")]
    assert "min-height: 104px" in ta and "height: 104px" in ta
    assert ".chat-input-side" in css and "align-items: flex-end" in css


# ================================================================ 4) 删除用户（级联清理）
def test_delete_user_cascade_logout_and_admin_protection(client, helpers):
    _register(client, helpers, "g14d-del-admin@example.com")
    admin_id = _make_admin("g14d-del-admin@example.com")
    # 准备：管理员 → owner → child；owner 还邀请 grand；child 有自己的专属码
    owner_invite = admin.personal_invite(admin_id)["code"]
    _register(client, helpers, "g14d-del-owner@example.com")
    owner_id = helpers.user_id("g14d-del-owner@example.com")
    owner_code = admin.personal_invite(owner_id)["code"]
    _register(client, helpers, "g14d-del-child@example.com")
    child_id = helpers.user_id("g14d-del-child@example.com")
    # 模拟 child 使用 owner 的邀请码（手工绑定 invite_codes 记录，模拟裂变关系）
    db.ex("UPDATE invite_codes SET owner_user_id = ?, used_by_user_id = ?, used_count = 1,"
          " used_at = ? WHERE code = ?", (owner_id, child_id, db.now(), owner_code))
    db.ex("UPDATE invite_codes SET owner_user_id = ?, used_by_user_id = ?, used_count = 1,"
          " used_at = ? WHERE code = ?", (admin_id, owner_id, db.now(), owner_invite))
    # 给 owner 挂上各类关联数据：设备、期望状态、任务时长、通知队列、封禁日志、聊天读状态与消息、用户设置
    # 注册时已自动分配设备，这里仅更新其设备信息（补充 last_seen 等）
    db.ex("UPDATE devices SET name = '我的手机', platform = 'harmony', total_down_bytes = 1234 WHERE user_id = ?",
          (owner_id,))
    db.ex("INSERT INTO farm_desired_state(user_id, desired_running, config_json, updated_at)"
          " VALUES (?, 1, '{}', ?) ON CONFLICT(user_id) DO UPDATE SET desired_running = 1",
          (owner_id, db.now()))
    db.ex("INSERT INTO task_duration(user_id, session_started_at, last_settle_at, total_seconds, updated_at)"
          " VALUES (?, 0, 0, 3600, ?) ON CONFLICT(user_id) DO UPDATE SET total_seconds = 3600",
          (owner_id, db.now()))
    db.ex("INSERT INTO notify_queue(user_id, kind, payload_json, created_at) VALUES (?, 'task_report', '{}', ?)",
          (owner_id, db.now()))
    db.ex("INSERT INTO ban_logs(user_id, action, reason, days, banned_until, actor_id, created_at)"
          " VALUES (?, 'ban', '测试', 1, 0, ?, ?)", (owner_id, admin_id, db.now()))
    db.ex("INSERT INTO chat_read_state(user_id, room_key, last_read_msg_id, updated_at) VALUES (?, ?, 1, ?)",
          (owner_id, chat.GLOBAL_ROOM, db.now()))
    db.ex("INSERT INTO user_settings(user_id, value_json, revision, updated_by, updated_at)"
          " VALUES (?, '{}', 1, 'web', ?)", (owner_id, db.now()))
    db.ex("INSERT INTO chat_messages(room_key, sender_id, msg_type, content, created_at)"
          " VALUES (?, ?, 'text', 'hi', ?)", (chat.GLOBAL_ROOM, owner_id, db.now()))
    owner_client = _client_as(client.app, "g14d-del-owner@example.com")
    admin_client = _client_as(client.app, "g14d-del-admin@example.com")
    # 删除前：owner 可访问、下游裂变树正常
    assert owner_client.get("/api/v1/settings/user").status_code == 200
    tree_before = admin_client.get("/api/v1/admin/users/tree").json()
    assert tree_before["ok"] is True

    # 管理员删除 owner
    resp = admin_client.delete(f"/api/v1/admin/users/{owner_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["deleted"] is True
    # users 行与全部关联数据已彻底清理
    assert db.q1("SELECT 1 FROM users WHERE id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM devices WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM farm_desired_state WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM task_duration WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM notify_queue WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM ban_logs WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM chat_read_state WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM user_settings WHERE user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM chat_messages WHERE sender_id = ?", (owner_id,)) is None
    # 其创建的邀请码已删除；被其邀请的下游记录解除绑定（used_by 置空、占用回滚），下游用户保留
    assert db.q1("SELECT 1 FROM invite_codes WHERE owner_user_id = ?", (owner_id,)) is None
    assert db.q1("SELECT 1 FROM users WHERE id = ?", (child_id,)) is not None
    child_row = db.q1("SELECT email FROM users WHERE id = ?", (child_id,))
    assert child_row["email"] == "g14d-del-child@example.com"
    # 下游裂变树 / 用户列表不报错
    tree_after = admin_client.get("/api/v1/admin/users/tree").json()
    assert tree_after["ok"] is True
    assert all(n["user_id"] != owner_id for n in tree_after["tree"])
    listing = admin_client.get("/api/v1/admin/users").json()
    assert listing["ok"] is True and all(it["id"] != owner_id for it in listing["items"])
    # 旧 Cookie 立即失效：被封禁/已删用户无法访问业务接口
    assert owner_client.get("/api/v1/settings/user").status_code in (401, 403)
    # 被删用户无法登录（等同从未注册）：发码→登录提示未注册
    anon = TestClient(client.app)
    anon.cookies.clear()
    code = helpers.code(anon, "g14d-del-owner@example.com", "login")
    login = anon.post("/login", data={"email": "g14d-del-owner@example.com", "code": code},
                      follow_redirects=False)
    assert login.status_code == 400 and "尚未注册" in login.text
    # 删除后同邮箱可凭邀请码重新注册（等价从未注册）
    re_invite = admin.personal_invite(admin_id)["code"]
    new_code = helpers.code(client, "g14d-del-owner@example.com", "register")
    again = client.post("/register", data={"email": "g14d-del-owner@example.com", "code": new_code,
                                           "invite": re_invite, "agree": "on"},
                        follow_redirects=False)
    assert again.status_code == 303, again.text
    # 审计记录
    assert db.q1("SELECT * FROM audit_log WHERE action = 'user.delete' ORDER BY id DESC LIMIT 1")

    # 禁止删除管理员自身 / 其他管理员
    admin_client = _client_as(client.app, "g14d-del-admin@example.com")
    self_del = admin_client.delete(f"/api/v1/admin/users/{admin_id}")
    assert self_del.status_code == 403 and "管理员" in self_del.json()["msg"]
    # 测试端口池仅 3 个端口（admin/owner/child 已占满），另一管理员直接落库
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    other_nick = nicknames.pick_nickname("g14d-del-admin2@example.com", taken)
    other_id = int(db.ex(
        "INSERT INTO users(email, role, status, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, active_channel, allowed_channel, nickname, created_at)"
        " VALUES ('g14d-del-admin2@example.com', 'admin', 'active', ?, ?, ?, '', 'any', ?, ?)",
        ("2026-12-15", db.now(), db.now(), other_nick, db.now())))
    other_del = admin_client.delete(f"/api/v1/admin/users/{other_id}")
    assert other_del.status_code == 403 and "管理员" in other_del.json()["msg"]
    # 不存在用户返回 400；普通用户无权调用
    assert admin_client.delete("/api/v1/admin/users/999999").status_code == 400
    normal = _client_as(client.app, "g14d-del-child@example.com")
    assert normal.delete(f"/api/v1/admin/users/{other_id}").status_code == 403
    # moderation.delete_user 直接调用校验
    try:
        moderation.delete_user(admin_id)
    except ValueError as exc:
        assert "管理员" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("禁止删除管理员账号")

    # 前端：⋯ 菜单包含「删除用户」，删除走页面内二次确认，管理员自身不显示
    tpl = _template("users.html")
    assert 'data-menu-action="delete"' in tpl and "删除用户" in tpl and 'id="userMenuDelete"' in tpl
    js = _static("user-admin.js")
    for token in ('data-menu-action="delete"', "deleteUser",
                  "canDelete", "DELETE", "确认彻底删除", "不可恢复"):
        assert token in js, f"user-admin.js 缺少删除用户逻辑 {token}"
    assert "!item.is_admin && !isSelf" in js


# ================================================================ 5) 邀请码管理重设计
def test_invite_management_redesign_kpi_toolbar_and_menu(client, helpers):
    _register(client, helpers, "g14d-inv-admin@example.com")
    _make_admin("g14d-inv-admin@example.com")
    # 造数据：1 可用 + 1 已用 + 1 已撤销 + 1 已过期
    admin.create_invites(count=1, max_uses=1, days=7, note="可用码", allowed_channel="frp")
    used = admin.create_invites(count=1, max_uses=1, days=7, note="已用码", allowed_channel="frp")[0]
    revoked = admin.create_invites(count=1, max_uses=1, days=7, note="撤销码", allowed_channel="frp")[0]
    expired = admin.create_invites(count=1, max_uses=1, days=1, note="过期码", allowed_channel="frp")[0]
    db.ex("UPDATE invite_codes SET used_count = 1 WHERE code = ?", (used["code"],))
    admin.revoke_invite(revoked["code"])
    db.ex("UPDATE invite_codes SET expires_at = ? WHERE code = ?", (db.now() - 100, expired["code"]))

    summary = client.get("/api/v1/admin/invites").json()["summary"]
    assert summary["total"] >= 4
    assert summary["active"] >= 1 and summary["used"] >= 1
    assert summary["expired"] >= 1 and summary["revoked"] >= 1
    assert summary["inactive"] == summary["expired"] + summary["revoked"]

    # 页面结构：KPI 筛选卡 / 紧凑单行工具栏 / 隐藏滚动条列表 / ⋯ 菜单 / 生成弹窗
    # Gate 17A：邀请码管理已从设置页迁出为独立入口 /app/invites
    html = client.get("/app/invites").text
    panel = html[html.index('id="panelInvites"'):]
    for marker in ('id="inviteKpiGrid"', 'data-inv-kpi="all"', 'data-inv-kpi="active"',
                   'data-inv-kpi="used"', 'data-inv-kpi="inactive"', 'id="invSumTotal"',
                   'id="invSumActive"', 'id="invSumUsed"', 'id="invSumInactive"',
                   'id="inviteListCard"', 'id="inviteSearch"', 'id="inviteStatusSelect"',
                   'id="inviteChannelSelect"', 'id="btn-purge-invites"',
                   'id="btn-open-invite-modal"', 'id="inviteListScroll"', 'id="invites-table"',
                   'id="inviteActionMenu"', 'data-inv-action="copy"', 'data-inv-action="revoke"',
                   'data-inv-action="delete"', 'id="inviteModal"', 'id="inv-count"',
                   'id="inv-uses"', 'id="inv-days"', 'id="inv-channel"', 'id="inv-note"',
                   'id="btn-create-invites"', 'id="inviteResult"', 'id="inviteListSummary"',
                   'id="inviteListBadge"', 'id="inviteSummary"'):
        assert marker in panel, f"邀请码管理缺少 {marker}"
    for label in ("总邀请码", "可用", "已使用", "已过期 / 已撤销", "一键清除已过期",
                  "生成邀请码", "全部状态", "全部通道", "星空助手", "FRP助手", "通用"):
        assert label in panel, f"邀请码管理缺少文案 {label}"
    # 旧的胶囊筛选按钮与抽屉列表已移除
    assert "data-inv-filter" not in panel and 'id="invitesBody"' not in panel
    # 零内联脚本（严格 CSP）
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []

    # 前端脚本钩子（Gate 17A：专属脚本 invites.js）
    js = _static("invites.js")
    for token in ("data-inv-kpi", "setInviteFilter", "syncInviteKpiActive", "inviteStatusSelect",
                  "inviteChannelSelect", "inviteSearch", "openInviteModal", "closeInviteModal",
                  "openInviteMenu", "closeInviteMenu", "data-inv-menu", "data-inv-action",
                  "inviteActionMenu", "inviteQuery", "inviteChannel", "doRevokeInvite",
                  "doDeleteInvite", "inviteModal"):
        assert token in js, f"invites.js 缺少邀请码重构逻辑 {token}"
    # 样式：KPI 卡复用用户管理样式 + 列表隐藏滚动条
    css = _static("app.css")
    for cls in (".invite-toolbar", ".invite-list-scroll", ".invite-list-foot",
                ".invite-modal-card", ".invite-row"):
        assert cls in css, f"app.css 缺少 {cls}"
    scroll_block = css[css.index(".invite-list-scroll {"):]
    scroll_block = scroll_block[:scroll_block.index("}")]
    assert "scrollbar-width: none" in scroll_block or ".user-list-scroll" in css


# ================================================================ 6) 用户设置「界面显示」开关
def test_show_onboarding_nav_setting_default_true_and_hide(client, helpers):
    _register(client, helpers, "g14d-nav@example.com", bind=True)
    # 默认值 true
    settings = client.get("/api/v1/settings/user").json()["settings"]
    assert settings["show_onboarding_nav"] is True
    assert user_settings.DEFAULTS["show_onboarding_nav"] is True
    assert user_settings.show_onboarding_nav(helpers.user_id("g14d-nav@example.com")) is True
    # 默认侧边栏显示连接向导（首项）
    html = client.get("/app/status").text
    assert _rail_hrefs(html)[0] == "/app/onboarding"
    assert "连接向导" in _rail(html)

    # 设置页「界面显示」抽屉 + 开关
    page = client.get("/app/settings").text
    for marker in ('id="displayCard"', 'data-drawer="display"', 'id="displayBody" hidden',
                   'data-drawer-toggle="display"', 'id="u-show-onboarding"',
                   'id="displaySummary"', 'id="displayBadge"', 'for="u-show-onboarding"'):
        assert marker in page, f"用户设置缺少界面显示开关 {marker}"
    for label in ("界面显示", "侧边栏显示「连接向导」"):
        assert label in page, f"用户设置缺少文案 {label}"
    js = _static("settings.js")
    for token in ("show_onboarding_nav", "u-show-onboarding", "applySidebarOnboarding",
                  "railOnboardingLink", "displaySummary", "displayBadge"):
        assert token in js, f"settings.js 缺少侧边栏开关逻辑 {token}"

    # 改为 false：侧边栏隐藏「连接向导」（首项变为服务状态），/app/onboarding 仍可访问
    patched = client.patch("/api/v1/settings/user", json={"show_onboarding_nav": False}).json()
    assert patched["ok"] is True and patched["settings"]["show_onboarding_nav"] is False
    assert db.q1("SELECT 1 FROM users WHERE email = ?", ("g14d-nav@example.com",)) is not None
    html2 = client.get("/app/status").text
    rail2 = _rail(html2)
    hrefs2 = _rail_hrefs(html2)
    assert hrefs2[0] == "/app/status", hrefs2
    assert "/app/onboarding" not in rail2 and "连接向导" not in rail2
    assert 'id="railOnboardingLink"' not in html2
    # 仍保留直连 /app/onboarding
    onboarding = client.get("/app/onboarding")
    assert onboarding.status_code == 200
    assert 'id="onboardingRoot"' in onboarding.text or "连接向导" in onboarding.text
    # 重新开启后恢复显示
    patched2 = client.patch("/api/v1/settings/user", json={"show_onboarding_nav": True}).json()
    assert patched2["ok"] is True
    html3 = client.get("/app/status").text
    assert _rail_hrefs(html3)[0] == "/app/onboarding"
    # 非法类型归一为布尔
    patched3 = client.patch("/api/v1/settings/user", json={"show_onboarding_nav": "off"}).json()
    assert patched3["settings"]["show_onboarding_nav"] is False
    # 普通用户（未绑定）仍可关闭；管理员同样生效
    _register(client, helpers, "g14d-nav-admin@example.com")
    _make_admin("g14d-nav-admin@example.com")
    admin_client = _client_as(client.app, "g14d-nav-admin@example.com")
    admin_client.patch("/api/v1/settings/user", json={"show_onboarding_nav": False})
    admin_html = admin_client.get("/app/status").text
    assert _rail_hrefs(admin_html)[0] == "/app/status"
    assert "/app/users" in _rail_hrefs(admin_html)
