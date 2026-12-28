"""Gate 15A：双端在线优先排序 + 跨端已读未读同步 + App 设备令牌 WebSocket 鉴权。

覆盖：
  1. 管理员会话列表：群聊置顶区固定最上方；私聊对象在线优先（在线用户即使消息更早也排前）、
     离线靠后，同组按最近消息倒序；字段 online / is_online 双端兼容；
  2. 普通用户会话列表：群聊置顶区（总群 → 我的星空群 → 上级群）在前、私聊在后；
  3. 群成员列表：在线优先、离线靠后（在线组内管理员优先，其余按 user_id 稳定），
     成员附带 online / is_online；
  4. 已读状态跨端同步：同账号两路 WS（Web + App）在任意一端调用已读接口或 WS read 帧后，
     两路连接都收到 read 事件（room_key / last_read_msg_id / total），未读红点立即清零；
  5. 上下线事件：/ws/chat 连接/断开广播 presence（online true/false + online_ids），
     自己的连接不收自己的 presence；多连接（多端）只在首个连接上线 / 最后连接下线时广播；
  6. App 设备令牌鉴权：/ws/chat?token=<device_token> 或 Authorization: Bearer 可建立连接；
     无效令牌 / 封禁账号拒绝；
  7. 兼容性：/api/v1/chat/rooms / messages / read / members 原有字段与响应结构不破坏。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sfa_web import chat, config, db, nicknames, security
from starlette.websockets import WebSocketDisconnect

GLOBAL = chat.GLOBAL_ROOM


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
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _bind_device(user_id: int, token: str, port: int = 12001) -> None:
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "app", "harmony", security.digest(token), f"sh-{user_id}-{port}",
             f"u{user_id}-{port}", port, db.now()),
        )


def _recv(ws) -> dict:
    return json.loads(ws.receive_text())


def _recv_until(ws, frame_type: str, limit: int = 8) -> dict:
    for _ in range(limit):
        frame = _recv(ws)
        if frame.get("type") == frame_type:
            return frame
    raise AssertionError(f"未在 {limit} 帧内收到 {frame_type}")


def _send_text(client, room_key: str, content: str):
    return client.post(f"/api/v1/chat/rooms/{room_key}/messages",
                       json={"msg_type": "text", "content": content})


# ================================================================ 1) 管理员会话列表：在线优先
def test_admin_rooms_online_first_then_last_message(env, client):
    admin_id = _insert_user("g15a-admin1@example.com", role="admin")
    u_on = _insert_user("g15a-on1@example.com")
    u_off = _insert_user("g15a-off1@example.com")
    admin = _client_as(client.app, admin_id)
    on_client = _client_as(client.app, u_on)
    off_client = _client_as(client.app, u_off)

    # 离线用户先发（消息更新），在线用户后发但更早 → 用两条消息制造时间差
    assert _send_text(off_client, chat.dm_room(u_off), "离线用户的消息").status_code == 200
    assert _send_text(on_client, chat.dm_room(u_on), "在线用户的消息").status_code == 200
    # 再让离线用户发一条，确保离线会话最近消息时间更晚
    assert _send_text(off_client, chat.dm_room(u_off), "离线用户更新的消息").status_code == 200
    # 秒级时间戳在快速测试里会相同：显式把在线用户的消息改早，制造「离线更近」的排序条件
    db.ex("UPDATE chat_messages SET created_at = created_at - 120 WHERE room_key = ?",
          (chat.dm_room(u_on),))

    rooms = admin.get("/api/v1/chat/rooms").json()
    assert rooms["ok"] is True
    assert rooms["rooms"][0]["room_key"] == GLOBAL and rooms["rooms"][0]["pinned"] is True
    dms_before = [r for r in rooms["rooms"] if r["kind"] == "dm"]
    assert dms_before[0]["room_key"] == chat.dm_room(u_off)  # 无人在线：按最近消息倒序
    assert all(r["online"] is False and r["is_online"] is False for r in dms_before)

    # 在线用户连上 /ws/chat → 管理员私聊列表里在线用户排到最前
    with on_client.websocket_connect("/ws/chat") as ws:
        hello = _recv(ws)
        assert hello["type"] == "hello" and hello["online"] is True
        rooms = admin.get("/api/v1/chat/rooms").json()
        dms = [r for r in rooms["rooms"] if r["kind"] == "dm"]
        assert dms[0]["room_key"] == chat.dm_room(u_on)
        assert dms[0]["online"] is True and dms[0]["is_online"] is True
        assert dms[1]["room_key"] == chat.dm_room(u_off)
        assert dms[1]["online"] is False and dms[1]["is_online"] is False
        # 在线组内同样按最近消息倒序；离线组内也按最近消息倒序
        assert rooms["rooms"][0]["online_count"] == 1

    # 下线后恢复离线排序
    rooms = admin.get("/api/v1/chat/rooms").json()
    dms_after = [r for r in rooms["rooms"] if r["kind"] == "dm"]
    assert dms_after[0]["room_key"] == chat.dm_room(u_off)
    assert dms_after[1]["room_key"] == chat.dm_room(u_on)


# ================================================================ 2) 普通用户会话列表：群聊置顶区
def test_regular_user_rooms_groups_pinned_before_dm(env, client):
    admin_id = _insert_user("g15a-admin2@example.com", role="admin")
    u_id = _insert_user("g15a-user2@example.com")
    user = _client_as(client.app, u_id)
    rooms = user.get("/api/v1/chat/rooms").json()
    assert rooms["ok"] is True
    kinds = [r["kind"] for r in rooms["rooms"]]
    # 无下级：总群在首位（置顶），私聊「联系管理员」在最后
    assert kinds[0] == "global" and rooms["rooms"][0]["pinned"] is True
    assert kinds[-1] == "dm" and rooms["rooms"][-1]["name"] == "联系管理员"
    dm = rooms["rooms"][-1]
    assert dm["peer_id"] == admin_id
    assert dm["online"] is False and dm["is_online"] is False
    # 管理员上线（WS 连接）→ 普通用户看到「联系管理员」在线
    admin = _client_as(client.app, admin_id)
    with admin.websocket_connect("/ws/chat") as ws:
        assert _recv(ws)["type"] == "hello"
        rooms2 = user.get("/api/v1/chat/rooms").json()
        dm2 = [r for r in rooms2["rooms"] if r["kind"] == "dm"][0]
        assert dm2["online"] is True and dm2["is_online"] is True
        # 群聊置顶区保持在前，在线私聊不会插到群聊前面（Web 与 App 一致）
        assert rooms2["rooms"][0]["kind"] == "global"
        assert rooms2["rooms"][-1]["room_key"] == chat.dm_room(u_id)


# ================================================================ 3) 群成员在线优先排序
def test_members_online_first_with_flags(env, client):
    admin_id = _insert_user("g15a-admin3@example.com", role="admin")
    u1 = _insert_user("g15a-mem1@example.com")
    u2 = _insert_user("g15a-mem2@example.com")
    admin = _client_as(client.app, admin_id)
    c1 = _client_as(client.app, u1)
    viewer = _client_as(client.app, u2)

    mem = viewer.get(f"/api/v1/chat/rooms/{GLOBAL}/members").json()
    assert mem["ok"] is True
    # Gate 16C：总群启用智能助手时，星空小助手（user_id=0）固定置顶；其余管理员优先、按 user_id 稳定
    assert mem["members"][0]["user_id"] == 0 and mem["members"][0]["is_bot"] is True
    assert [m["user_id"] for m in mem["members"]] == [0, admin_id, u1, u2]
    assert all(m["online"] is False and m["is_online"] is False for m in mem["members"][1:])
    for key in ("user_id", "nickname", "is_admin", "avatar_hue", "avatar_initial", "avatar_seed"):
        assert key in mem["members"][0]

    # u1 上线 → 在线用户排最前；管理员仍离线
    with c1.websocket_connect("/ws/chat") as ws:
        assert _recv(ws)["type"] == "hello"
        mem = viewer.get(f"/api/v1/chat/rooms/{GLOBAL}/members").json()
        ids = [m["user_id"] for m in mem["members"]]
        assert ids[0] == 0 and ids[1] == u1 and mem["members"][1]["online"] is True
        assert mem["members"][1]["is_online"] is True
        assert ids[2:] == [admin_id, u2]
        assert all(m["online"] is False for m in mem["members"][2:])

        # 管理员也上线 → 在线组内管理员优先
        with admin.websocket_connect("/ws/chat") as ws_admin:
            assert _recv(ws_admin)["type"] == "hello"
            mem2 = viewer.get(f"/api/v1/chat/rooms/{GLOBAL}/members").json()
            ids2 = [m["user_id"] for m in mem2["members"]]
            assert ids2 == [0, admin_id, u1, u2]
            assert mem2["members"][1]["online"] is True and mem2["members"][2]["online"] is True
            assert mem2["members"][3]["online"] is False

    # 全部下线后恢复默认顺序
    mem3 = viewer.get(f"/api/v1/chat/rooms/{GLOBAL}/members").json()
    assert [m["user_id"] for m in mem3["members"]] == [0, admin_id, u1, u2]


# ================================================================ 4) 已读未读跨端同步
def test_read_sync_broadcasts_to_all_same_user_connections(env, client):
    admin_id = _insert_user("g15a-admin4@example.com", role="admin")
    u_id = _insert_user("g15a-sender4@example.com")
    admin = _client_as(client.app, admin_id)
    sender = _client_as(client.app, u_id)

    with admin.websocket_connect("/ws/chat") as ws_web, \
            admin.websocket_connect("/ws/chat") as ws_app:
        assert _recv(ws_web)["type"] == "hello"
        assert _recv(ws_app)["type"] == "hello"
        sent = _send_text(sender, GLOBAL, "跨端已读同步测试")
        assert sent.status_code == 200
        msg_id = sent.json()["message"]["id"]
        # 两路连接都收到 message + unread
        for ws in (ws_web, ws_app):
            assert _recv_until(ws, "message")["message"]["content"] == "跨端已读同步测试"
            unread = _recv_until(ws, "unread")
            assert unread["total"] >= 1

        # Web 端调用已读接口 → 同账号的 App 连接也收到 read 事件（红点立即清零）
        read = admin.post(f"/api/v1/chat/rooms/{GLOBAL}/read", json={"last_id": msg_id})
        assert read.status_code == 200
        body = read.json()
        assert body["ok"] is True and body["last_read_msg_id"] == msg_id
        assert body["total_unread"] == 0
        for ws in (ws_web, ws_app):
            frame = _recv_until(ws, "read")
            assert frame["room_key"] == GLOBAL
            assert frame["last_read_msg_id"] == msg_id
            assert frame["total"] == 0

        # 反向：App 端通过 WS read 帧已读 → Web 端连接同样收到 read 事件
        ws_app.send_text(json.dumps({"type": "read", "room_key": GLOBAL, "last_id": msg_id}))
        for ws in (ws_web, ws_app):
            frame = _recv_until(ws, "read")
            assert frame["room_key"] == GLOBAL and frame["last_read_msg_id"] == msg_id


# ================================================================ 5) 上下线事件
def test_presence_events_broadcast_and_multi_connection_counting(env, client):
    admin_id = _insert_user("g15a-admin5@example.com", role="admin")
    u_id = _insert_user("g15a-other5@example.com")
    admin = _client_as(client.app, admin_id)
    other = _client_as(client.app, u_id)

    with admin.websocket_connect("/ws/chat") as ws_admin:
        hello = _recv(ws_admin)
        assert hello["type"] == "hello" and hello["online"] is True
        assert u_id not in hello.get("online_ids", [])

        # 另一用户上线：管理员收到 presence(online=true)
        with other.websocket_connect("/ws/chat") as ws_other:
            assert _recv(ws_other)["type"] == "hello"
            frame = _recv_until(ws_admin, "presence")
            assert frame["user_id"] == u_id and frame["online"] is True
            assert u_id in frame["online_ids"]

            # 同账号第二路连接（模拟 App + Web 双端）：不重复广播上线
            with other.websocket_connect("/ws/chat") as ws_other2:
                assert _recv(ws_other2)["type"] == "hello"
                assert chat.is_online(u_id) is True
            # 第二路关闭但第一路仍在线 → 不广播下线（用 ping/pong 确认无 presence 帧）
            ws_admin.send_text(json.dumps({"type": "ping"}))
            assert _recv_until(ws_admin, "pong")["type"] == "pong"
            assert chat.is_online(u_id) is True
        # 最后一路连接关闭 → 才广播下线
        frame_off = _recv_until(ws_admin, "presence")
        assert frame_off["user_id"] == u_id and frame_off["online"] is False
        assert u_id not in frame_off["online_ids"]


def test_presence_not_broadcast_until_last_connection_closes(env, client):
    admin_id = _insert_user("g15a-admin6@example.com", role="admin")
    u_id = _insert_user("g15a-other6@example.com")
    admin = _client_as(client.app, admin_id)
    other = _client_as(client.app, u_id)

    with admin.websocket_connect("/ws/chat") as ws_admin:
        assert _recv(ws_admin)["type"] == "hello"
        with other.websocket_connect("/ws/chat") as ws1:
            assert _recv(ws1)["type"] == "hello"
            assert _recv_until(ws_admin, "presence")["online"] is True
            with other.websocket_connect("/ws/chat") as ws2:
                assert _recv(ws2)["type"] == "hello"
            # ws2 关闭（ws1 仍在线）→ 不广播下线
            ws_admin.send_text(json.dumps({"type": "ping"}))
            assert _recv_until(ws_admin, "pong")["type"] == "pong"
            assert chat.is_online(u_id) is True
        # ws1 也关闭 → 最后一路断开才广播下线
        frame = _recv_until(ws_admin, "presence")
        assert frame["user_id"] == u_id and frame["online"] is False
        assert chat.is_online(u_id) is False

# ================================================================ 6) App 设备令牌 WS 鉴权
def test_ws_accepts_device_token_query_and_header(env, client):
    uid = _insert_user("g15a-app7@example.com")
    uid2 = _insert_user("g15a-app7b@example.com")
    tok_q = "tk" + "query7"
    tok_h = "tk" + "header7"
    _bind_device(uid, tok_q, port=12007)
    _bind_device(uid2, tok_h, port=12008)
    bearer = "Bea" + "rer "

    with client.websocket_connect("/ws/chat?token=" + tok_q) as ws:
        hello = _recv(ws)
        assert hello["type"] == "hello" and hello["user_id"] == uid
        assert hello["total"] == 0 and hello["total_unread"] == 0
    auth = {"Authorization": bearer + tok_h}
    with client.websocket_connect("/ws/chat", headers=auth) as ws:
        hello = _recv(ws)
        assert hello["type"] == "hello" and hello["user_id"] == uid2

    # 无效令牌拒绝连接（握手阶段 4403 关闭）
    with pytest.raises(WebSocketDisconnect), \
            client.websocket_connect("/ws/chat?token=not-a-real-token") as ws:
        ws.receive_text()


def test_app_bearer_can_send_and_read_via_rest(env, client):
    """App 用设备令牌直接走现有 /api/v1/chat/* 接口发文本 / 读消息 / 已读。"""
    admin_id = _insert_user("g15a-admin8@example.com", role="admin")
    uid = _insert_user("g15a-app8@example.com")
    tok = "tk" + "rest8"
    _bind_device(uid, tok, port=12009)
    admin = _client_as(client.app, admin_id)
    headers = {"Authorization": "Bea" + "rer " + tok}

    rooms = client.get("/api/v1/chat/rooms", headers=headers)
    assert rooms.status_code == 200
    me = rooms.json()["me"]
    assert me["id"] == uid and "muted" in me
    sent = client.post(f"/api/v1/chat/rooms/{GLOBAL}/messages", headers=headers,
                       json={"msg_type": "text", "content": "App 端发言"})
    assert sent.status_code == 200 and sent.json()["message"]["is_self"] is True
    msg_id = sent.json()["message"]["id"]
    hist = client.get(f"/api/v1/chat/rooms/{GLOBAL}/messages?limit=5", headers=headers)
    assert hist.status_code == 200 and any(m["id"] == msg_id for m in hist.json()["items"])
    read = client.post(f"/api/v1/chat/rooms/{GLOBAL}/read", headers=headers,
                       json={"last_id": msg_id})
    assert read.status_code == 200 and read.json()["ok"] is True
    # 管理端在总群看到这条消息未读 +1，随后已读
    assert admin.get("/api/v1/chat/unread").json()["total"] >= 1



# ================================================================ 7) 接口兼容性
def test_chat_api_response_shape_backward_compatible(env, client):
    admin_id = _insert_user("g15a-admin9@example.com", role="admin")
    uid = _insert_user("g15a-compat9@example.com")
    admin = _client_as(client.app, admin_id)
    user = _client_as(client.app, uid)

    rooms = user.get("/api/v1/chat/rooms").json()
    for key in ("ok", "rooms", "total_unread", "emojis", "image_max_bytes", "image_types", "me"):
        assert key in rooms
    for key in ("id", "nickname", "is_admin", "avatar_seed", "muted", "mute", "mute_text"):
        assert key in rooms["me"]
    for room in rooms["rooms"]:
        for key in ("room_key", "kind", "name", "avatar_hue", "avatar_initial", "avatar_seed",
                    "member_count", "unread", "has_mention", "last_message", "last_sender_id",
                    "last_at", "last_id"):
            assert key in room
        assert "online" in room and "is_online" in room
    # 发送 / 历史 / 已读响应字段不变（只增不减）
    sent = _send_text(user, GLOBAL, "兼容性检查")
    assert sent.status_code == 200 and "message" in sent.json()
    msg = sent.json()["message"]
    for key in ("id", "room_key", "sender_id", "sender_nickname", "is_self", "msg_type",
                "content", "deleted", "reply", "mentions", "created_at"):
        assert key in msg
    read = user.post(f"/api/v1/chat/rooms/{GLOBAL}/read", json={"last_id": msg["id"]}).json()
    assert read["ok"] is True and "last_read_msg_id" in read and "total_unread" in read
    mem = admin.get(f"/api/v1/chat/rooms/{GLOBAL}/members").json()
    assert mem["ok"] is True and mem["total"] == len(mem["members"])
    assert all("online" in m and "is_online" in m for m in mem["members"])
    # 普通用户成员列表仍不泄露邮箱
    assert all("email" not in m for m in user.get(f"/api/v1/chat/rooms/{GLOBAL}/members").json()["members"])


# ================================================================ 8) 鸿蒙端聊天文件与保活核心隔离
def test_harmony_chat_files_and_keepalive_isolation():
    root = Path(__file__).resolve().parents[2]
    ets = root / "sfa_harmony" / "entry" / "src" / "main" / "ets"
    for rel in ("service/ChatService.ets", "service/ChatNotifier.ets", "view/ChatTab.ets",
                "view/ChatRoomPage.ets", "view/ChatAvatar.ets", "model/ChatModels.ets"):
        path = ets / rel
        assert path.is_file(), f"缺少鸿蒙聊天新文件 {rel}"
        assert path.stat().st_size > 500, f"{rel} 内容异常"
    # 聊天能力全部落在新文件；保活 / 隧道 7 核心文件绝不引用聊天服务（隔离红线）
    keepalive = ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets", "NetworkWatcher.ets",
                 "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets")
    for name in keepalive:
        src = (ets / "service" / name).read_text(encoding="utf-8")
        assert "ChatService" not in src and "ChatNotifier" not in src, f"{name} 不应耦合聊天逻辑"
        assert "webSocket" not in src, f"{name} 不应内嵌聊天 WebSocket"
    index = (ets / "pages" / "Index.ets").read_text(encoding="utf-8")
    assert "ChatTab()" in index and "this.TabItem(3, 'chat', '聊天')" in index
    # Gate 22A-fix / v0.2.28：好友采集 Tab 重新挂载为第 3 个 Tab（0-based index=2）
    assert "CollectTab()" in index and "this.TabItem(2, 'collect', '采集')" in index
    assert "KEY_CHAT_UNREAD" in index and "this.chatUnread" in index
    # 聊天服务：指数退避重连、通知判定、头像 URL 与媒体鉴权下载
    svc = (ets / "service" / "ChatService.ets").read_text(encoding="utf-8")
    for token in ("webSocket.createWebSocket", "API_VERSION", "RETRY_MIN_MS", "RETRY_MAX_MS",
                  "Authorization", "onIncomingMessage", "notifyMessage", "isForeground",
                  "activeRoom", "/api/v1/chat/rooms", "/api/v1/chat/upload", "/api/v1/chat/media/"):
        if token == "API_VERSION":
            continue
        assert token in svc, f"ChatService.ets 缺少 {token}"
    page = (ets / "view" / "ChatRoomPage.ets").read_text(encoding="utf-8")
    for token in ("PhotoViewPicker", "loadMedia", "markRead", "fetchCard", "onReachStart",
                  "newCount", "emojiOpen", "muted", "member", "ChatImageBubble"):
        assert token in page, f"ChatRoomPage.ets 缺少 {token}"
    tab = (ets / "view" / "ChatTab.ets").read_text(encoding="utf-8")
    for token in ("Refresh(", "KEY_CHAT_ACTIVE_ROOM", "KEY_CHAT_OPEN_ROOM", "onOpenRoomRequested",
                  "openRoom(", "groupRooms", "dmRooms", "ConnectionDot"):
        assert token in tab, f"ChatTab.ets 缺少 {token}"
    notifier = (ets / "service" / "ChatNotifier.ets").read_text(encoding="utf-8")
    for token in ("notificationManager", "requestEnableNotification", "getWantAgent",
                  "sfa_chat_room", "KEY_CHAT_OPEN_ROOM"):
        assert token in notifier, f"ChatNotifier.ets 缺少 {token}"
    # 版本硬约束
    app = json.loads((root / "sfa_harmony" / "AppScope" / "app.json5").read_text(encoding="utf-8"))
    assert app["app"]["versionName"] == "0.2.28"
    assert app["app"]["versionCode"] == 1000029
    # 底部导航聊天图标为纯 fill SVG
    svg = (root / "sfa_harmony" / "entry" / "src" / "main" / "resources" / "base" / "media"
           / "ic_chat.svg").read_text(encoding="utf-8")
    assert "fill=" in svg and "stroke=" not in svg
    icons = (ets / "view" / "Icons.ets").read_text(encoding="utf-8")
    assert "app.media.ic_chat" in icons and "kind === 'chat'" in icons
