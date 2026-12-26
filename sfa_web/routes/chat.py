"""Gate 14B：聊天交流接口与 WebSocket 实时推送。

  GET    /api/v1/chat/rooms                  会话列表（含未读总数）
  GET    /api/v1/chat/rooms/{room_key}/messages  历史分页（before_id + limit）
  POST   /api/v1/chat/rooms/{room_key}/messages  发送文本 / 图片消息
  POST   /api/v1/chat/rooms/{room_key}/read      推进已读游标
  GET    /api/v1/chat/rooms/{room_key}/members   群成员（古诗昵称，不泄露邮箱）
  POST   /api/v1/chat/upload                 图片上传（PNG/JPG/WEBP/GIF ≤5MB，EXIF 剥离）
  GET    /api/v1/chat/media/{key}            鉴权读取聊天图片（防盗链）
  POST   /api/v1/chat/rooms/{room_key}/clear  Gate 16A：管理员一键清空群聊全部历史消息
  DELETE /api/v1/chat/messages/{msg_id}      管理员撤回/删除任意消息
  GET    /api/v1/chat/unread                 侧边栏未读总数
  WS     /ws/chat                            Cookie 鉴权实时推送（新消息 / 未读 / 撤回；封禁立即断开）
"""
from __future__ import annotations

import asyncio
import json
import urllib.parse
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketState

from .. import chat, chat_guard, db, moderation, security
from ..services import presence
from . import deps

router = APIRouter()


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400, **payload: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message, **payload}, status_code=status)


# ---------------------------------------------------------------- WebSocket 连接管理

class ChatHub:
    """进程内 WebSocket 连接表：按 user_id 分组，支持单播与按房间广播。"""

    def __init__(self) -> None:
        self._conns: dict[int, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def add(self, user_id: int, ws: WebSocket) -> None:
        async with self._lock:
            self._conns.setdefault(int(user_id), set()).add(ws)

    async def remove(self, user_id: int, ws: WebSocket) -> None:
        async with self._lock:
            bucket = self._conns.get(int(user_id))
            if bucket and ws in bucket:
                bucket.discard(ws)
                if not bucket:
                    self._conns.pop(int(user_id), None)

    def online_ids(self) -> list[int]:
        return list(self._conns.keys())

    async def send_user(self, user_id: int, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self._conns.get(int(user_id), ()))
        await self._send_many(targets, payload)

    async def _send_many(self, targets: list[WebSocket], payload: dict[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        for ws in targets:
            try:
                if ws.application_state == WebSocketState.CONNECTED:
                    await ws.send_text(text)
            except Exception:  # noqa: BLE001 - 单个连接失败不影响其他连接
                pass

    async def broadcast_room(self, room_key: str, payload: dict[str, Any]) -> None:
        """按房间成员（普通用户视角：总群=全员；私聊=双方；裂变群=递归成员）推送。"""
        kind, target = chat.parse_room(room_key)
        if kind == "global":
            members = [int(r["id"]) for r in db.q("SELECT id FROM users")]
        elif kind == "dm":
            admins = [int(r["id"]) for r in db.q("SELECT id FROM users WHERE role = 'admin'")]
            members = list({int(target), *admins})
        elif kind == "tree":
            members = chat.tree_members(int(target))
            admins = [int(r["id"]) for r in db.q("SELECT id FROM users WHERE role = 'admin'")]
            members = list({*members, *admins})
        else:
            members = []
        for uid in members:
            await self.send_user(uid, payload)

    async def broadcast_unread_all(self) -> None:
        """通知所有在线用户刷新未读红点（轻量事件，前端按需拉取会话列表）。"""
        async with self._lock:
            ids = list(self._conns.keys())
        for uid in ids:
            row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
            if not row or moderation.is_banned(row):
                continue
            await self.send_user(uid, {"type": "unread", "total": chat.total_unread(row)})

    async def broadcast_presence(self, user_id: int, online: bool) -> None:
        """Gate 15A：向其他在线用户广播上下线事件（不含本人连接），供双端实时重排与刷新绿点。"""
        payload = {"type": "presence", "user_id": int(user_id), "online": bool(online),
                   "online_ids": sorted(presence.online_user_ids())}
        async with self._lock:
            targets = [ws for uid, conns in self._conns.items()
                       if int(uid) != int(user_id) for ws in conns]
        await self._send_many(targets, payload)

    async def disconnect_user(self, user_id: int, reason: str = "banned") -> None:
        async with self._lock:
            targets = list(self._conns.pop(int(user_id), set()))
        for ws in targets:
            try:
                await ws.send_text(json.dumps({"type": "kicked", "reason": reason}, ensure_ascii=False))
                await ws.close(code=4403)
            except Exception:  # noqa: BLE001
                pass

    async def disconnect_non_exempt(self, reason: str = "maintenance") -> int:
        """Gate 13C：维护开启时断开全部非豁免用户的 WebSocket，返回关闭数量。"""
        from .. import maintenance

        pairs: list[tuple[int, list[WebSocket]]] = []
        async with self._lock:
            for uid in list(self._conns.keys()):
                try:
                    blocked = maintenance.blocked_user_id(uid)
                except Exception:  # noqa: BLE001
                    blocked = False
                if blocked:
                    pairs.append((uid, list(self._conns.pop(uid, set()))))
        closed = 0
        for _uid, conns in pairs:
            for ws in conns:
                try:
                    await ws.send_text(json.dumps({"type": "kicked", "reason": reason},
                                                  ensure_ascii=False))
                    await ws.close(code=1013)
                    closed += 1
                except Exception:  # noqa: BLE001
                    pass
        return closed


hub = ChatHub()


def reset_hub() -> None:
    """测试用：清空连接表。"""
    hub._conns.clear()  # noqa: SLF001


# ---------------------------------------------------------------- REST 接口

class MessageIn(BaseModel):
    msg_type: str = Field(default="text", max_length=16)
    content: str = Field(default="", max_length=4000)
    media_key: str = Field(default="", max_length=200)
    media_storage: str = Field(default="", max_length=16)
    media_mime: str = Field(default="", max_length=64)
    # Gate 14E：引用回复原消息 ID 与客户端 @ 提示成员 ID 列表（服务端仍做房间成员校验）
    reply_to: int = Field(default=0, ge=0)
    mentions: list[int] = Field(default_factory=list)


class ReadIn(BaseModel):
    last_id: int = Field(default=0, ge=0)


def _room_key(raw: str) -> str:
    return urllib.parse.unquote(str(raw or "")).strip()


@router.get("/api/v1/chat/rooms")
async def chat_rooms(request: Request):
    user = deps.actor_user(request)
    rooms = await asyncio.to_thread(chat.rooms_for, user)
    from .. import avatar as _avatar

    mute = moderation.mute_info(user)
    return ok(rooms=rooms, total_unread=sum(int(r.get("unread") or 0) for r in rooms),
              emojis=chat.EMOJI_LIST,
              # Gate 14I：前端上传预检使用的单图上限与允许格式（与后端硬校验一致）
              image_max_bytes=chat_guard.image_max_bytes(),
              image_types=["image/jpeg", "image/png", "image/webp", "image/gif"],
              me={
                  "id": int(user["id"]),
                  "nickname": str(user.get("nickname") or ""),
                  "is_admin": str(user.get("role") or "") == "admin",
                  "avatar_seed": _avatar.seed_for(user),
                  # Gate 14I：禁言状态（聊天页首屏即显示提示条并禁用输入区）
                  "muted": bool(mute["muted"]),
                  "mute": mute,
                  "mute_text": moderation.mute_text(mute),
              })


@router.get("/api/v1/chat/unread")
async def chat_unread(request: Request):
    user = deps.actor_user(request)
    return ok(total=await asyncio.to_thread(chat.total_unread, user))


@router.get("/api/v1/chat/rooms/{room_key}/messages")
async def chat_messages(request: Request, room_key: str, before_id: int = 0, limit: int = 30):
    user = deps.actor_user(request)
    key = _room_key(room_key)
    try:
        payload = await asyncio.to_thread(chat.list_messages, user, key,
                                          before_id=before_id, limit=limit)
    except PermissionError as exc:
        return fail(str(exc), 403)
    return ok(**payload)


async def _run_chat_bot(user: dict[str, Any], room_key: str, message: dict[str, Any]) -> None:
    """Gate 16B：后台运行总群智能助手（绝不影响正常聊天响应；失败静默忽略）。"""
    if str(room_key) != chat.GLOBAL_ROOM:
        return
    try:
        from ..services import chat_bot

        reply, notice = await asyncio.to_thread(chat_bot.maybe_reply_detail, user, room_key, message)
        if notice:
            # Gate 17A：冷却 / 每日上限 / 并发占用 → 仅向提问者本人下发轻量临时提示，不落库
            await hub.send_user(int(user["id"]), notice)
        if not reply:
            return
        bot_msg = await asyncio.to_thread(chat_bot.post_bot_message, room_key, reply)
        await hub.broadcast_room(room_key, {"type": "message", "room_key": room_key,
                                            "message": bot_msg})
        await hub.broadcast_unread_all()
    except Exception:  # noqa: BLE001 - 助手异常不影响聊天主流程
        pass


@router.post("/api/v1/chat/rooms/{room_key}/messages")
async def chat_send(request: Request, room_key: str, body: MessageIn,
                    background: BackgroundTasks):
    deps.browser_guard(request)
    user = deps.actor_user(request)
    key = _room_key(room_key)
    try:
        message = await asyncio.to_thread(
            chat.send_message, user, key, msg_type=body.msg_type, content=body.content,
            media_key=body.media_key, media_storage=body.media_storage,
            media_mime=body.media_mime, reply_to=body.reply_to, mentions=body.mentions)
    except chat.ChatMutedError as exc:
        return fail(str(exc), 403, code="muted", mute=exc.info,
                    mute_text=moderation.mute_text(exc.info))
    except chat_guard.ChatRateLimited as exc:
        return JSONResponse({"ok": False, "msg": str(exc), "retry_after": exc.retry_after},
                            status_code=429, headers={"Retry-After": str(exc.retry_after)})
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc), 400)
    except RuntimeError as exc:
        return fail(str(exc), 429)
    await hub.broadcast_room(key, {"type": "message", "room_key": key, "message": message})
    await hub.broadcast_unread_all()
    # Gate 16B：总群消息发送后，由后台任务判断并生成「星空小助手」回复（不阻塞响应）
    if key == chat.GLOBAL_ROOM and str(body.msg_type or "text") == "text":
        background.add_task(_run_chat_bot, user, key, message)
    return ok(message=message)


@router.post("/api/v1/chat/rooms/{room_key}/read")
async def chat_read(request: Request, room_key: str, body: ReadIn):
    deps.browser_guard(request)
    user = deps.actor_user(request)
    key = _room_key(room_key)
    mark = await asyncio.to_thread(chat.mark_read, user, key, body.last_id)
    total = await asyncio.to_thread(chat.total_unread, user)
    # Gate 15A：已读状态跨端同步 —— 同一账号的 Web / App 所有在线连接立即清零该会话红点
    await hub.send_user(int(user["id"]), {"type": "read", "room_key": key,
                                          "last_read_msg_id": mark, "total": total})
    return ok(last_read_msg_id=mark, total_unread=total)


@router.post("/api/v1/chat/rooms/{room_key}/clear")
async def chat_clear_room(request: Request, room_key: str):
    """Gate 16A：管理员一键清空群聊消息（仅群聊；广播 room_cleared 让在线端立即清空消息流）。"""
    deps.browser_guard(request)
    user = deps.actor_user(request)
    if str(user.get("role") or "") != "admin":
        return fail("仅管理员可清空群消息", 403)
    key = _room_key(room_key)
    try:
        result = await asyncio.to_thread(chat.clear_room, user, key)
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc), 400)
    await hub.broadcast_room(key, {"type": "room_cleared", "room_key": key})
    await hub.broadcast_unread_all()
    return ok(**result, msg=f"已清空 {result['deleted_messages']} 条群消息")


@router.get("/api/v1/chat/rooms/{room_key}/members")
async def chat_members(request: Request, room_key: str):
    user = deps.actor_user(request)
    key = _room_key(room_key)
    if not chat.can_access(user, key):
        return fail("无权访问该会话", 403)
    members = await asyncio.to_thread(chat.room_members, user, key)
    return ok(members=members, total=len(members))


@router.get("/api/v1/chat/member-card/{user_id}")
async def chat_member_card(request: Request, user_id: int, room: str = ""):
    """Gate 14E：页内个人信息卡片（按调用者角色严格隐私分级）。"""
    user = deps.actor_user(request)
    key = _room_key(room)
    card = await asyncio.to_thread(chat.member_card, user, user_id, key)
    if card is None:
        return fail("用户不存在", 404)
    return ok(card=card)


@router.post("/api/v1/chat/upload")
async def chat_upload(request: Request):
    """Gate 14I：上传图片（前端格式预检 + 后端流式限长 + 魔数/Pillow 校验 + 内容审核）。"""
    deps.browser_guard(request)
    user = deps.actor_user(request)
    max_bytes = chat_guard.image_max_bytes()
    max_mb = max(1, max_bytes // (1024 * 1024))
    try:
        declared = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared and declared > max_bytes + 64 * 1024:
        return fail(f"图片不能超过 {max_mb}MB", 413)
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return fail("请选择要上传的图片", 400)
    # 流式分块读取：超限立即中断，绝不把超大文件整块读进内存
    chunks = bytearray()
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > max_bytes:
            return fail(f"图片不能超过 {max_mb}MB", 413)
    data = bytes(chunks)
    try:
        result = await asyncio.to_thread(chat.save_upload, user, data,
                                         filename=str(getattr(upload, "filename", "") or ""))
    except chat.ChatMutedError as exc:
        return fail(str(exc), 403, code="muted", mute=exc.info,
                    mute_text=moderation.mute_text(exc.info))
    except chat_guard.ChatRateLimited as exc:
        return JSONResponse({"ok": False, "msg": str(exc), "retry_after": exc.retry_after},
                            status_code=429, headers={"Retry-After": str(exc.retry_after)})
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**result)


@router.get("/api/v1/chat/media/{key:path}")
async def chat_media(request: Request, key: str):
    """鉴权读取聊天图片（Cookie 或设备 Bearer 均可；未登录 401，越权 403）。"""
    user = deps.actor_user(request)
    try:
        data, mime = await asyncio.to_thread(chat.read_media, user, key)
    except PermissionError as exc:
        return fail(str(exc), 403)
    except FileNotFoundError as exc:
        return fail(str(exc), 404)
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600",
                             "X-Content-Type-Options": "nosniff"})


@router.delete("/api/v1/chat/messages/{msg_id}")
async def chat_delete_message(request: Request, msg_id: int):
    deps.browser_guard(request)
    user = deps.actor_user(request)
    if str(user.get("role") or "") != "admin":
        return fail("仅管理员可撤回消息", 403)
    try:
        message = await asyncio.to_thread(chat.delete_message, user, msg_id)
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc), 404)
    # Gate 17A：撤回彻底无痕 —— 广播最小化撤回事件（room_key + msg_id），双端直接删除节点；
    # 同时保留旧版 message_deleted 事件，兼容尚未升级的客户端（新端同样按删除处理）。
    await hub.broadcast_room(message["room_key"], {"type": "message_recalled",
                                                   "room_key": message["room_key"],
                                                   "msg_id": int(message["id"])})
    await hub.broadcast_room(message["room_key"], {"type": "message_deleted",
                                                   "room_key": message["room_key"],
                                                   "msg_id": int(message["id"]),
                                                   "message": message})
    await hub.broadcast_unread_all()
    return ok(message=message)


# ---------------------------------------------------------------- WebSocket

def _ws_device_user(websocket: WebSocket) -> dict[str, Any] | None:
    """Gate 15A：鸿蒙 App 端聊天 WebSocket 鉴权（设备令牌 Bearer 或 ?token=）。"""
    header = str(websocket.headers.get("authorization") or "").strip()
    token = ""
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
    if not token:
        token = str(websocket.query_params.get("token") or "").strip()
    if not token:
        return None
    try:
        from .. import tunnel

        device = tunnel.device_by_token(token)
    except Exception:  # noqa: BLE001 - 令牌解析失败按未登录处理
        device = None
    if not device:
        return None
    user = db.q1("SELECT * FROM users WHERE id = ?", (int(device["user_id"]),))
    if not user or user["status"] != "active":
        return None
    user = moderation.refresh(user)
    if not user:
        return None
    return user


def _ws_user(websocket: WebSocket) -> tuple[dict[str, Any] | None, str]:
    """WebSocket 鉴权：登录 Cookie（Web）或设备令牌（App）；封禁账号立即拒绝并返回原因。"""
    raw = websocket.cookies.get(deps.SESSION_COOKIE)
    data = security.read_session(raw)
    if data:
        user = db.q1("SELECT * FROM users WHERE id = ?", (data.get("uid"),))
        if user and user["status"] == "active" and user["session_ver"] == data.get("ver"):
            user = moderation.refresh(user)
            if not user:
                return None, "未登录或会话已失效"
            if moderation.is_banned(user):
                return None, "账号已被封禁"
            return user, ""
    device_user = _ws_device_user(websocket)
    if device_user is not None:
        if moderation.is_banned(device_user):
            return None, "账号已被封禁"
        return device_user, ""
    return None, "未登录或会话已失效"


@router.websocket("/ws/chat")
async def ws_chat(websocket: WebSocket):
    user, reason = _ws_user(websocket)
    if not user:
        # 握手阶段拒绝：101 前 close 让浏览器收到 403/关闭
        await websocket.close(code=4403, reason=reason[:100])
        return
    # Gate 13C：维护模式期间拒绝普通用户建立 WebSocket（管理员豁免）
    from .. import maintenance as _maintenance

    if _maintenance.blocked_user(user):
        await websocket.close(code=1013, reason="系统维护中")
        return
    await websocket.accept()
    uid = int(user["id"])
    await hub.add(uid, websocket)
    # Gate 15A：登记在线连接；该用户由离线 → 在线时向其他在线用户广播上下线事件
    became_online = chat.mark_online(uid)
    try:
        unread_total = chat.total_unread(user)
        mute_initial = moderation.mute_info(user)
        await websocket.send_text(json.dumps({
            "type": "hello", "user_id": uid,
            # Gate 14H：total 与 total_unread 同时下发，避免侧栏红点被 hello 帧误清零
            "total": unread_total,
            "total_unread": unread_total,
            # Gate 14I：禁言状态随握手帧下发（前端首屏即恢复提示条）
            "muted": bool(mute_initial["muted"]),
            "mute": mute_initial,
            "mute_text": moderation.mute_text(mute_initial),
            # Gate 15A / 20I-Hotfix：当前在线用户 ID 列表（统一 presence 口径，客户端据此刷新绿点）
            "online": True,
            "online_ids": sorted(presence.online_user_ids()),
        }, ensure_ascii=False))
        if became_online:
            await hub.broadcast_presence(uid, True)
        while True:
            # 客户端心跳/已读通知；封禁账号下一帧立即断开
            raw = await websocket.receive_text()
            fresh = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
            if not fresh or moderation.is_banned(fresh):
                await websocket.send_text(json.dumps({"type": "kicked", "reason": "banned"}))
                await websocket.close(code=4403)
                break
            if _maintenance.blocked_user(fresh):
                await websocket.send_text(json.dumps({"type": "kicked", "reason": "maintenance"}))
                await websocket.close(code=1013)
                break
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                frame = {}
            if isinstance(frame, dict) and frame.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}, ensure_ascii=False))
            elif isinstance(frame, dict) and frame.get("type") == "send":
                # Gate 14I：WebSocket 发送通道与 HTTP 共用 chat.send_message 校验（禁言 / 限频 / 敏感词）
                room_key = str(frame.get("room_key") or "")
                content = str(frame.get("content") or "")
                try:
                    msg = await asyncio.to_thread(
                        chat.send_message, fresh, room_key, msg_type="text", content=content,
                        reply_to=int(frame.get("reply_to") or 0),
                        mentions=[int(x) for x in (frame.get("mentions") or []) if str(x).isdigit()])
                except chat.ChatMutedError as exc:
                    await hub.send_user(uid, {"type": "muted", "mute": exc.info,
                                              "mute_text": moderation.mute_text(exc.info),
                                              "msg": str(exc)})
                except chat_guard.ChatRateLimited as exc:
                    await hub.send_user(uid, {"type": "chat_error", "code": "rate_limit",
                                              "msg": str(exc), "retry_after": exc.retry_after})
                except (PermissionError, ValueError, RuntimeError) as exc:
                    await hub.send_user(uid, {"type": "chat_error", "msg": str(exc)})
                else:
                    await hub.broadcast_room(room_key, {"type": "message", "room_key": room_key,
                                                        "message": msg})
                    await hub.broadcast_unread_all()
            elif isinstance(frame, dict) and frame.get("type") == "read":
                room = str(frame.get("room_key") or "")
                last_id = int(frame.get("last_id") or 0)
                if room and chat.can_access(fresh, room):
                    mark = await asyncio.to_thread(chat.mark_read, fresh, room, last_id)
                    total = await asyncio.to_thread(chat.total_unread, fresh)
                    # Gate 15A：已读状态跨端同步（同账号 Web / App 全部连接立即清零红点）
                    await hub.send_user(uid, {"type": "read", "room_key": room,
                                              "last_read_msg_id": mark, "total": total})
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 - 连接异常统一清理
        pass
    finally:
        await hub.remove(uid, websocket)
        # Gate 15A：移除在线连接；该用户完全离线时广播下线事件
        if chat.mark_offline(uid):
            await hub.broadcast_presence(uid, False)
