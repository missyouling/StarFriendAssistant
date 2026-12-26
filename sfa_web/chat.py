"""Gate 14B：聊天交流（微信风实时聊天）数据层、裂变群成员递归、媒体存储与定时清理。

会话模型
--------
- `dm:<user_id>`            普通用户 → 管理员 1v1 私聊（管理员左侧按最新消息倒序展示所有私聊）；
- `group:global`            星空交流总群（全员，管理员为群主）；
- `group:tree:<owner_id>`   裂变层级群：群成员由 SQLite `WITH RECURSIVE` 递归邀请关系实时判定
                            （owner 自己 + 全部逐级下游用户），越顶端群人数越多。

媒体存储
--------
- 图片上传经 Pillow 校验（PNG/JPG/WEBP/GIF ≤ 5MB）、剥离 EXIF 并压缩；
- S3 已启用且配置完整 → 写入 S3 对象存储（`media_storage='s3'`）；
- 否则自动降级本地 `<data_dir>/chat_media/`（`media_storage='local'`），本地读取走鉴权接口防盗链。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import threading
import time
import uuid
from typing import Any

from PIL import Image, ImageOps

from . import (
    avatar,
    channels,
    chat_guard,
    config,
    db,
    moderation,
    s3_storage,
    system_settings,
)

GLOBAL_ROOM = "group:global"
DM_PREFIX = "dm:"
TREE_PREFIX = "group:tree:"
# Gate 16B：总群本地智能助手「星空小助手」只读机器人身份（sender_id = 0，不占用 users 表）
BOT_USER_ID = 0
BOT_NICKNAME = "星空小助手"
BOT_AVATAR_SEED = "bot"
MAX_TEXT_LEN = 2000
# Gate 14I：单图上限改为系统设置可调（1~10MB，默认 5MB）；上传仍保留硬上限兜底
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_IMAGE_EDGE = 2048
ALLOWED_MIME = {"image/png", "image/jpeg", "image/webp", "image/gif"}
RATE_LIMIT_PER_MINUTE = 20


class ChatMutedError(PermissionError):
    """用户处于禁言期，禁止发言 / 上传图片（附带禁言状态，供路由与前端展示提示条）。"""

    def __init__(self, info: dict[str, Any]) -> None:
        self.info = info or {}
        super().__init__(moderation.mute_text(self.info) or "你已被禁言")


def muted_error_info(user: dict[str, Any]) -> dict[str, Any] | None:
    """返回禁言状态（未禁言返回 None）。"""
    info = moderation.mute_info(user)
    return info if info.get("muted") else None
EMOJI_LIST = ["😀", "😄", "😁", "😂", "🤣", "😊", "😍", "🥰", "😘", "😎", "🤔", "😅",
              "😭", "😡", "👍", "👏", "🙏", "🎉", "🌻", "🌙", "⭐", "✨", "❤️", "🔥"]

# ---------------------------------------------------------------- Gate 15A：聊天在线态
# 以 /ws/chat 的在线连接计数为准（同一账号 Web + App 多端连接共享在线态）。
# 用于会话列表 / 群成员列表「在线优先、离线靠后」排序与前端绿点；进程内状态，重启即清空。
_ONLINE_LOCK = threading.RLock()
_ONLINE_CONNS: dict[int, int] = {}


def mark_online(user_id: int) -> bool:
    """登记一条聊天 WebSocket 连接；返回该用户是否刚由离线变为在线。"""
    uid = int(user_id or 0)
    if uid <= 0:
        return False
    with _ONLINE_LOCK:
        before = int(_ONLINE_CONNS.get(uid) or 0)
        _ONLINE_CONNS[uid] = before + 1
        return before == 0


def mark_offline(user_id: int) -> bool:
    """移除一条聊天 WebSocket 连接；返回该用户是否已完全离线。"""
    uid = int(user_id or 0)
    with _ONLINE_LOCK:
        before = int(_ONLINE_CONNS.get(uid) or 0)
        if before <= 1:
            _ONLINE_CONNS.pop(uid, None)
            return before == 1
        _ONLINE_CONNS[uid] = before - 1
        return False


def is_online(user_id: int) -> bool:
    with _ONLINE_LOCK:
        return int(_ONLINE_CONNS.get(int(user_id or 0)) or 0) > 0


def online_ids() -> set[int]:
    with _ONLINE_LOCK:
        return {uid for uid, count in _ONLINE_CONNS.items() if count > 0}


def reset_presence() -> None:
    """测试用：清空在线连接表。"""
    with _ONLINE_LOCK:
        _ONLINE_CONNS.clear()


# ---------------------------------------------------------------- 房间与成员

def global_room() -> str:
    return GLOBAL_ROOM


def dm_room(user_id: int) -> str:
    return f"{DM_PREFIX}{int(user_id)}"


def tree_room(owner_id: int) -> str:
    return f"{TREE_PREFIX}{int(owner_id)}"


def parse_room(room_key: str) -> tuple[str, int]:
    """解析 room_key → (kind, target_id)；非法返回 ('', 0)。"""
    key = str(room_key or "").strip()
    if key == GLOBAL_ROOM:
        return "global", 0
    if key.startswith(DM_PREFIX) and key[len(DM_PREFIX):].isdigit():
        return "dm", int(key[len(DM_PREFIX):])
    if key.startswith(TREE_PREFIX) and key[len(TREE_PREFIX):].isdigit():
        return "tree", int(key[len(TREE_PREFIX):])
    return "", 0


def tree_members(owner_id: int) -> list[int]:
    """裂变群成员：owner 自己 + 通过 invite_codes 递归的全部逐级下游用户。"""
    owner = int(owner_id)
    rows = db.q(
        "WITH RECURSIVE tree(uid) AS ("
        "  SELECT ?"
        "  UNION"
        "  SELECT i.used_by_user_id FROM invite_codes i"
        "  JOIN tree t ON i.owner_user_id = t.uid"
        "  WHERE i.used_by_user_id > 0"
        ") SELECT uid FROM tree ORDER BY uid",
        (owner,),
    )
    return [int(r["uid"]) for r in rows]


def downstream_count(owner_id: int) -> int:
    """直邀人数（用于判断是否解锁「我的星空群」）。"""
    row = db.q1(
        "SELECT COUNT(DISTINCT used_by_user_id) AS n FROM invite_codes"
        " WHERE owner_user_id = ? AND used_by_user_id > 0",
        (int(owner_id),),
    )
    return int((row or {}).get("n") or 0)


def ancestor_owners(user_id: int) -> list[int]:
    """沿邀请关系向上追溯的全部上级（最近优先，去重，最多 12 层）。"""
    cursor = int(user_id)
    seen = {cursor}
    out: list[int] = []
    for _ in range(12):
        row = db.q1(
            "SELECT owner_user_id FROM invite_codes WHERE used_by_user_id = ?"
            " AND owner_user_id > 0 ORDER BY id ASC LIMIT 1", (cursor,),
        )
        owner = int((row or {}).get("owner_user_id") or 0)
        if not owner or owner in seen:
            break
        seen.add(owner)
        out.append(owner)
        cursor = owner
    return out


def can_access(user: dict[str, Any], room_key: str) -> bool:
    """当前用户是否有权进入该房间。"""
    if not user or moderation.is_banned(user):
        return False
    uid = int(user["id"])
    kind, target = parse_room(room_key)
    if kind == "global":
        return True
    if kind == "dm":
        return uid == target or str(user.get("role") or "") == "admin"
    if kind == "tree":
        if str(user.get("role") or "") == "admin":
            return True
        return uid in tree_members(target)
    return False


def _nickname(row: dict[str, Any] | None) -> str:
    if not row:
        return "未知用户"
    name = str(row.get("nickname") or "").strip()
    return name or "未命名"


def avatar_hue(nickname: str) -> int:
    digest = hashlib.sha256(str(nickname or "").encode("utf-8")).digest()
    return int.from_bytes(digest[:2], "big") % 360


def _member_item(row: dict[str, Any], *, is_admin_view: bool = False,
                 online: bool | None = None) -> dict[str, Any]:
    name = _nickname(row)
    is_admin = str(row.get("role") or "") == "admin"
    uid = int(row["id"])
    # Gate 15A / 20I-Hotfix：聊天在线态统一走 presence（隧道在线 ∪ 网页/聊天在线）
    if online is None:
        from .services import presence

        is_on = presence.is_online(uid)
    else:
        is_on = bool(online)
    item = {
        "user_id": uid,
        "nickname": name,
        "is_admin": is_admin,
        "avatar_hue": avatar_hue(name),
        "avatar_initial": name[:1],
        # Gate 14E：本地确定性扁平卡通 SVG 头像种子
        "avatar_seed": avatar.seed_for(row),
        "online": is_on,
        "is_online": is_on,
        "is_bot": False,
    }
    if is_admin_view:
        item["email"] = str(row.get("email") or "")
        item["banned"] = moderation.is_banned(row)
    return item


def room_members(user: dict[str, Any], room_key: str) -> list[dict[str, Any]]:
    """群成员列表（古诗昵称 + 头像种子；自动排除已封禁成员；普通用户视角不返回任何邮箱）。"""
    is_admin = str(user.get("role") or "") == "admin"
    kind, target = parse_room(room_key)
    rows: list[dict[str, Any]] = []
    if kind == "global":
        rows = db.q("SELECT id, nickname, role, email, banned_until FROM users ORDER BY id")
        rows.sort(key=lambda r: (0 if str(r.get("role") or "") == "admin" else 1, int(r["id"])))
    elif kind == "tree":
        ids = tree_members(target)
        if ids:
            marks = ",".join("?" for _ in ids)
            rows = db.q(
                f"SELECT id, nickname, role, email, banned_until FROM users WHERE id IN ({marks})"
                " ORDER BY id", tuple(ids),
            )
    elif kind == "dm":
        pair = {int(user["id"]), target}
        marks = ",".join("?" for _ in pair)
        rows = db.q(
            f"SELECT id, nickname, role, email, banned_until FROM users WHERE id IN ({marks})",
            tuple(sorted(pair)),
        )
    # Gate 14E：群成员栏自动排除已封禁成员
    rows = [r for r in rows if not moderation.is_banned(r)]
    # Gate 15A / 20I-Hotfix：在线优先、离线靠后（统一 presence 口径：隧道在线 ∪ 网页/聊天在线）
    from .services import presence

    online = presence.online_user_ids()
    items = [_member_item(r, is_admin_view=is_admin, online=int(r["id"]) in online) for r in rows]
    # Gate 16C：总群启用智能助手时，成员列表 / @ 提及 / 群成员抽屉顶部置顶「星空小助手」
    if kind == "global" and bot_enabled():
        items.insert(0, bot_member_item())
    items.sort(key=lambda m: (0 if m.get("is_bot") else 1,
                              0 if m["online"] else 1,
                              0 if m["is_admin"] else 1,
                              int(m["user_id"])))
    return items


def bot_enabled() -> bool:
    """总群智能助手是否启用（读取系统设置，失败按启用处理）。"""
    try:
        from .services import chat_bot

        return bool(chat_bot.config().get("enabled"))
    except Exception:  # noqa: BLE001
        return True


def bot_member_item() -> dict[str, Any]:
    """Gate 16C：智能助手成员项（置顶展示，带「助手」徽章与专属头像，不参与用户表/名片）。"""
    return {
        "user_id": BOT_USER_ID,
        "nickname": BOT_NICKNAME,
        "is_admin": False,
        "is_bot": True,
        "avatar_hue": avatar_hue(BOT_NICKNAME),
        "avatar_initial": BOT_NICKNAME[:1],
        "avatar_seed": BOT_AVATAR_SEED,
        "online": True,
        "is_online": True,
    }


# ---------------------------------------------------------------- Gate 14E：页内个人信息卡片

def member_card(viewer: dict[str, Any], target_id: int, room_key: str = "") -> dict[str, Any] | None:
    """页内「个人信息卡片」：按调用者角色严格隐私分级。

    - 普通用户查看他人：仅返回扁平卡通头像 / 古诗昵称 / 角色徽章 / 客户端类型徽章 / 在线状态 /
      注册加入天数，绝不返回邮箱、流量、设备端口或封禁细节；
    - 管理员查看任意成员：额外返回邮箱、本次 / 累计在线时长、累计流量、异常状态标签、
      封禁状态与用户管理裂变树链接字段。
    """
    uid = int(target_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        return None
    is_admin_viewer = str(viewer.get("role") or "") == "admin"
    is_self = int(viewer.get("id") or 0) == uid
    name = _nickname(row)
    is_admin = str(row.get("role") or "") == "admin"
    device = db.q1(
        "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    channel = ""
    try:
        from . import user_admin

        channel = user_admin._user_client_channel(row, device)  # noqa: SLF001
    except Exception:  # noqa: BLE001
        channel = str(row.get("active_channel") or "")
    badge = channels.client_badge(channel)
    # Gate 16C / 20I-Hotfix：名片在线态与聊天绿点、状态页、用户管理统一 presence 口径；
    # 同时保留 tunnel_online 字段，让名片能精准区分「隧道在线 / 仅网页在线 / 离线」。
    from .services import presence

    _presence = presence.presence_fields(uid)
    online = _presence["online"]
    tunnel_online = _presence["tunnel_online"]
    moment = db.now()
    created = int(row.get("created_at") or 0)
    joined_days = max(1, (moment - created) // 86400 + 1) if created else 1
    kind, _target = parse_room(room_key)
    can_mention = kind in {"global", "tree"} and not is_self and not moderation.is_banned(row)
    card: dict[str, Any] = {
        "user_id": uid,
        "nickname": name,
        "avatar_seed": avatar.seed_for(row),
        "is_admin": is_admin,
        "role_label": "管理员" if is_admin else "普通用户",
        "client_channel": channel,
        "client_label": badge["label"],
        "client_kind": badge["kind"],
        "online": bool(online),
        "is_online": bool(online),
        "tunnel_online": bool(tunnel_online),
        "registered_at": created,
        "joined_days": int(joined_days),
        "is_self": is_self,
        "viewer_is_admin": is_admin_viewer,
        "can_mention": bool(can_mention),
        # Gate 14G：普通用户与管理员均可对未封禁的其他成员发起私聊；封禁 / 裂变树入口仅管理员
        "can_dm": bool(not is_self and not moderation.is_banned(row)),
        "can_ban": bool(is_admin_viewer and not is_self and not is_admin),
    }
    if not is_admin_viewer:
        # 严格隐私分级：普通用户不返回任何敏感字段
        return card
    # 管理员视角：完整字段（邮箱 / 在线时长 / 流量 / 异常标签 / 封禁状态）
    try:
        from . import anomaly, user_admin

        duration = user_admin._duration_now(uid)  # noqa: SLF001
        ban = moderation.ban_info(row, now=moment)
        metrics = anomaly.gather_metrics(uid, now=moment)
        tags = anomaly.rule_tags(uid, now=moment, metrics=metrics)
        cached = anomaly.cached_ai(uid, now=moment) or {}
        ai_tags = list(cached.get("tags") or [])
    except Exception:  # noqa: BLE001 - 指标聚合失败不影响名片基础字段
        duration = {"session_seconds": 0, "total_seconds": 0}
        ban = moderation.ban_info(row, now=moment)
        tags, ai_tags = [], []
    card.update({
        "email": str(row.get("email") or ""),
        "session_seconds": int(duration.get("session_seconds") or 0),
        "total_seconds": int(duration.get("total_seconds") or 0),
        "total_online_seconds": int((device or {}).get("total_online_seconds") or 0),
        "total_down_bytes": int((device or {}).get("total_down_bytes") or 0),
        "session_down_bytes": tunnel_session_down(device) if device else 0,
        "tags": tags,
        "ai_tags": ai_tags,
        "banned": bool(ban.get("banned")),
        "ban": ban,
        # Gate 14I：聊天禁言（仅管理员可见 / 可操作；普通用户卡片不含该字段）
        "can_mute": bool(is_admin_viewer and not is_self and not is_admin),
        "muted": bool(moderation.is_muted(row, now=moment)),
        "mute": moderation.mute_info(row, now=moment),
        "mute_text": moderation.mute_text(moderation.mute_info(row, now=moment)),
        "users_link": f"/app/users#users-{uid}",
    })
    return card


def tunnel_session_down(device: dict[str, Any] | None) -> int:
    try:
        from . import tunnel

        return int(tunnel.session_down_bytes(device) if device else 0)
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------- 会话列表

def _last_message(room_key: str) -> dict[str, Any] | None:
    row = db.q1(
        "SELECT id, sender_id, msg_type, content, deleted, created_at FROM chat_messages"
        " WHERE room_key = ? AND deleted = 0 ORDER BY id DESC LIMIT 1", (room_key,),
    )
    return dict(row) if row else None


def _read_mark(user_id: int, room_key: str) -> int:
    row = db.q1(
        "SELECT last_read_msg_id FROM chat_read_state WHERE user_id = ? AND room_key = ?",
        (int(user_id), room_key),
    )
    return int((row or {}).get("last_read_msg_id") or 0)


def unread_count(user_id: int, room_key: str) -> int:
    mark = _read_mark(user_id, room_key)
    row = db.q1(
        "SELECT COUNT(*) AS n FROM chat_messages WHERE room_key = ? AND id > ?"
        " AND sender_id != ? AND deleted = 0",
        (room_key, mark, int(user_id)),
    )
    return int((row or {}).get("n") or 0)


def _preview(msg: dict[str, Any] | None) -> str:
    if not msg:
        return ""
    if int(msg.get("deleted") or 0):
        return "该消息已撤回"
    if str(msg.get("msg_type") or "") == "image":
        return "[图片]"
    text = str(msg.get("content") or "").replace("\n", " ")
    return text[:60]


def has_mention(user_id: int, room_key: str) -> bool:
    """Gate 14E：该会话未读消息中是否存在 @ 当前用户 的消息（打开已读后自动清除）。"""
    uid = int(user_id)
    mark = _read_mark(uid, room_key)
    rows = db.q(
        "SELECT mentions_json FROM chat_messages WHERE room_key = ? AND id > ?"
        " AND sender_id != ? AND deleted = 0 AND mentions_json != '[]' AND mentions_json != ''",
        (room_key, mark, uid),
    )
    for row in rows:
        try:
            ids = json.loads(str(row.get("mentions_json") or "[]"))
        except (TypeError, ValueError):
            continue
        if isinstance(ids, list) and uid in [int(x) for x in ids if str(x).lstrip("-").isdigit()]:
            return True
    return False


def _room_entry(user: dict[str, Any], room_key: str, name: str, kind: str,
                *, member_count: int, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    last = _last_message(room_key)
    uid = int(user["id"])
    entry = {
        "room_key": room_key,
        "kind": kind,
        "name": name,
        "avatar_hue": avatar_hue(name),
        "avatar_initial": name[:1],
        "avatar_seed": f"room-{kind}-{hashlib.sha256(room_key.encode()).hexdigest()[:10]}",
        "member_count": int(member_count),
        "unread": unread_count(uid, room_key),
        "has_mention": has_mention(uid, room_key),
        "last_message": _preview(last),
        "last_sender_id": int((last or {}).get("sender_id") or 0),
        "last_at": int((last or {}).get("created_at") or 0),
        "last_id": int((last or {}).get("id") or 0),
    }
    if extra:
        entry.update(extra)
    return entry


def _dm_sort_key(entry: dict[str, Any]) -> tuple[int, int, int]:
    """Gate 15A：私聊对象排序 —— 在线优先，离线靠后；同组内按最近消息时间倒序。"""
    return (0 if entry.get("online") else 1,
            -int(entry.get("last_at") or 0),
            -int(entry.get("_fallback_at") or 0))


def rooms_for(user: dict[str, Any]) -> list[dict[str, Any]]:
    """会话列表（Gate 15A 双端统一排序）：

    - 群聊置顶区：星空交流总群、裂变小群固定在最上方（总群 → 我的星空群 → 上级裂变群）；
    - 花友 / 私聊对象：在线用户排在前面，离线用户靠后（同组按最近消息时间倒序）。

    管理员：置顶总群 + 全部普通用户私聊（在线优先，再按最近消息倒序）。
    """
    uid = int(user["id"])
    is_admin = str(user.get("role") or "") == "admin"
    total_users = int((db.q1("SELECT COUNT(*) AS n FROM users") or {}).get("n") or 0)
    from .services import presence

    online = presence.online_user_ids()
    entries: list[dict[str, Any]] = []
    if is_admin:
        entries.append(_room_entry(user, GLOBAL_ROOM, "星空交流总群", "global",
                                   member_count=total_users,
                                   extra={"pinned": True, "online_count": len(online),
                                          "online": bool(online), "is_online": bool(online)}))
        # 管理员私聊列表：每个普通用户一条，在线优先 + 最新消息时间倒序
        users = db.q(
            "SELECT id, nickname, email, role, banned_until, created_at FROM users"
            " WHERE id != ? ORDER BY id", (uid,),
        )
        dm_items = []
        for row in users:
            # Gate 14D：左侧会话栏自动隐藏已封禁用户（不显示带「已封禁」标签的私聊入口）
            if moderation.is_banned(row):
                continue
            target = int(row["id"])
            room = dm_room(target)
            peer_online = target in online
            entry = _room_entry(user, room, _nickname(row), "dm", member_count=2, extra={
                "peer_id": target,
                "peer_nickname": _nickname(row),
                "peer_email": str(row.get("email") or ""),
                "peer_banned": moderation.is_banned(row),
                "avatar_seed": avatar.seed_for(row),
                "online": peer_online,
                "is_online": peer_online,
            })
            entry["_fallback_at"] = int(row.get("created_at") or 0)
            dm_items.append(entry)
        dm_items.sort(key=_dm_sort_key)
        for entry in dm_items:
            entry.pop("_fallback_at", None)
        entries.extend(dm_items)
        return entries

    # 普通用户 ① 群聊置顶区：星空交流总群 → 我的星空群（有下级才解锁）→ 上级裂变群
    entries.append(_room_entry(user, GLOBAL_ROOM, "星空交流总群", "global",
                               member_count=total_users,
                               extra={"pinned": True, "online_count": len(online),
                                      "online": bool(online), "is_online": bool(online)}))
    direct = downstream_count(uid)
    if direct >= 1:
        size = len(tree_members(uid))
        members = set(tree_members(uid))
        group_online = len(online & members)
        entries.append(_room_entry(user, tree_room(uid), f"我的星空群（{size}人）", "tree",
                                   member_count=size,
                                   extra={"owner_id": uid, "pinned": True,
                                          "online_count": group_online,
                                          "online": bool(group_online),
                                          "is_online": bool(group_online)}))
    for owner in ancestor_owners(uid):
        if downstream_count(owner) < 1:
            continue
        owner_row = db.q1("SELECT nickname, banned_until FROM users WHERE id = ?", (owner,))
        if owner_row and moderation.is_banned(owner_row):
            continue
        size = len(tree_members(owner))
        members = set(tree_members(owner))
        group_online = len(online & members)
        entries.append(_room_entry(user, tree_room(owner),
                                   f"{_nickname(owner_row)}的星空群（{size}人）", "tree",
                                   member_count=size,
                                   extra={"owner_id": owner, "pinned": True,
                                          "online_count": group_online,
                                          "online": bool(group_online),
                                          "is_online": bool(group_online)}))

    # ② 花友 / 私聊对象：联系管理员（在线优先排序，当前仅管理员一个私聊入口）
    admin_row = db.q1("SELECT id, nickname, role, email FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1")
    dm_items = []
    if admin_row:
        admin_online = int(admin_row["id"]) in online
        dm_items.append(_room_entry(user, dm_room(uid), "联系管理员", "dm", member_count=2, extra={
            "peer_id": int(admin_row["id"]),
            "peer_nickname": _nickname(admin_row),
            "avatar_seed": avatar.seed_for(admin_row),
            "online": admin_online,
            "is_online": admin_online,
        }))
    else:
        dm_items.append(_room_entry(user, dm_room(uid), "联系管理员", "dm", member_count=2,
                                    extra={"online": False, "is_online": False}))
    dm_items.sort(key=_dm_sort_key)
    entries.extend(dm_items)
    return entries


def total_unread(user: dict[str, Any]) -> int:
    """侧边栏红点：当前用户所有可访问会话的未读总数。"""
    try:
        return sum(int(entry.get("unread") or 0) for entry in rooms_for(user))
    except Exception:  # noqa: BLE001 - 红点统计失败不影响页面渲染
        return 0


# ---------------------------------------------------------------- 消息读写

def _parse_mentions(raw: Any) -> list[int]:
    if isinstance(raw, list):
        items = raw
    else:
        try:
            items = json.loads(str(raw or "[]"))
        except (TypeError, ValueError):
            items = []
    if not isinstance(items, list):
        return []
    out: list[int] = []
    for value in items:
        try:
            uid = int(value)
        except (TypeError, ValueError):
            continue
        if uid > 0 and uid not in out:
            out.append(uid)
    return out


def _sender_profile(sender_id: int, row: dict[str, Any] | None) -> tuple[str, str]:
    """发送者昵称与头像 seed（Gate 16B：sender_id=0 为系统智能助手）。"""
    if int(sender_id or 0) == BOT_USER_ID:
        return BOT_NICKNAME, BOT_AVATAR_SEED
    return _nickname(row), avatar.seed_for(row)


def _quote_summary(row: dict[str, Any]) -> str:
    if int(row.get("deleted") or 0):
        return "原消息已撤回"
    if str(row.get("msg_type") or "") == "image":
        return "[图片]"
    text = str(row.get("content") or "").replace("\n", " ").strip()
    return text[:60] or "（空消息）"


def _reply_payload(room_key: str, reply_to: int, viewer: dict[str, Any]) -> dict[str, Any] | None:
    """引用原消息摘要；原消息已撤回 / 删除时安全返回「原消息已撤回」，绝不泄露正文。"""
    target = int(reply_to or 0)
    if target <= 0:
        return None
    row = db.q1("SELECT * FROM chat_messages WHERE id = ?", (target,))
    if not row or str(row.get("room_key") or "") != str(room_key):
        return None
    sender_id = int(row.get("sender_id") or 0)
    sender = db.q1("SELECT id, nickname, role FROM users WHERE id = ?", (sender_id,))
    sender_name, sender_seed = _sender_profile(sender_id, sender)
    deleted = bool(int(row.get("deleted") or 0))
    return {
        "id": target,
        "sender_id": sender_id,
        "sender_nickname": sender_name,
        "sender_is_bot": sender_id == BOT_USER_ID,
        "sender_avatar_seed": sender_seed,
        "summary": _quote_summary(row),
        "deleted": deleted,
        "is_self": int(row.get("sender_id") or 0) == int(viewer.get("id") or 0),
    }


def _message_dict(row: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    uid = int(user["id"])
    sender_id = int(row.get("sender_id") or 0)
    is_bot = sender_id == BOT_USER_ID
    sender = None if is_bot else db.q1(
        "SELECT id, nickname, role, banned_until FROM users WHERE id = ?", (sender_id,))
    name, sender_seed = _sender_profile(sender_id, sender)
    is_admin = (not is_bot) and str((sender or {}).get("role") or "") == "admin"
    deleted = bool(int(row.get("deleted") or 0))
    reply_to = int(row.get("reply_to_msg_id") or 0)
    reply = _reply_payload(str(row.get("room_key") or ""), reply_to, user) if reply_to else None
    mentions = [] if deleted else _parse_mentions(row.get("mentions_json"))
    return {
        "id": int(row["id"]),
        "room_key": str(row.get("room_key") or ""),
        "sender_id": sender_id,
        "sender_nickname": name,
        "sender_is_admin": is_admin,
        "sender_is_bot": is_bot,
        "sender_avatar_hue": avatar_hue(name),
        "sender_avatar_initial": name[:1],
        "sender_avatar_seed": sender_seed,
        "is_self": sender_id == uid,
        "msg_type": "text" if deleted else str(row.get("msg_type") or "text"),
        "content": "" if deleted else str(row.get("content") or ""),
        "media_key": "" if deleted else str(row.get("media_key") or ""),
        "media_storage": "" if deleted else str(row.get("media_storage") or "local"),
        "media_mime": "" if deleted else str(row.get("media_mime") or ""),
        "deleted": deleted,
        "reply_to_msg_id": 0 if (deleted or reply is None) else reply_to,
        "reply": None if deleted else reply,
        "mentions": mentions,
        "created_at": int(row.get("created_at") or 0),
    }


def resolve_mentions(user: dict[str, Any], room_key: str, text: str,
                     hints: list[int] | None = None) -> list[int]:
    """解析并校验消息中的 @ 群成员：仅保留当前房间有效成员（排除封禁与自己）。

    - 群聊（global / tree）按成员古诗昵称匹配正文中的 `@昵称`（最长昵称优先，避免前缀误匹配）；
    - 私聊（dm）不记录 @ 提及；
    - 客户端可附带被 @ 的 user_id 提示列表（hints），仍必须通过房间成员校验。
    """
    kind, _target = parse_room(room_key)
    if kind not in {"global", "tree"}:
        return []
    members = room_members(user, room_key)
    me = int(user["id"])
    valid: dict[int, str] = {}
    for item in members:
        uid = int(item["user_id"])
        if uid == me or item.get("banned"):
            continue
        valid[uid] = str(item.get("nickname") or "")
    found: list[int] = []
    body = str(text or "")
    for uid, nick in sorted(valid.items(), key=lambda kv: len(kv[1]), reverse=True):
        if nick and f"@{nick}" in body and uid not in found:
            found.append(uid)
    for hint in (hints or []):
        try:
            hid = int(hint)
        except (TypeError, ValueError):
            continue
        if hid in valid and hid not in found:
            found.append(hid)
    return found


def list_messages(user: dict[str, Any], room_key: str, *, before_id: int = 0,
                  limit: int = 30) -> dict[str, Any]:
    """消息历史分页：返回最新 limit 条（时间正序）与 has_more 标记。"""
    if not can_access(user, room_key):
        raise PermissionError("无权访问该会话")
    size = max(1, min(100, int(limit or 30)))
    params: list[Any] = [room_key]
    # Gate 17A：撤回消息双端彻底无痕 —— 历史分页不再返回已撤回（deleted）记录
    sql = "SELECT * FROM chat_messages WHERE room_key = ? AND deleted = 0"
    if int(before_id or 0) > 0:
        sql += " AND id < ?"
        params.append(int(before_id))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(size + 1)
    rows = db.q(sql, tuple(params))
    has_more = len(rows) > size
    rows = rows[:size]
    items = [_message_dict(row, user) for row in reversed(rows)]
    return {"items": items, "has_more": has_more, "room_key": room_key}


def send_message(user: dict[str, Any], room_key: str, *, msg_type: str = "text",
                 content: str = "", media_key: str = "", media_storage: str = "",
                 media_mime: str = "", reply_to: int = 0,
                 mentions: list[int] | None = None) -> dict[str, Any]:
    """发送消息：权限校验 + 封禁拦截 + 限频（每分钟 ≤ 20 条）+ 引用 / @ 校验 + 落库。"""
    if moderation.is_banned(user):
        raise PermissionError("账号已被封禁，无法发送消息")
    if not can_access(user, room_key):
        raise PermissionError("无权访问该会话")
    # Gate 14I：禁言校验（到期自动恢复；被禁言仅影响聊天发言，不影响种植 / 状态等其他功能）
    mute = muted_error_info(user)
    if mute is not None:
        raise ChatMutedError(mute)
    kind = "image" if str(msg_type or "") == "image" else "text"
    text = str(content or "").strip() if kind == "text" else str(content or "").strip()[:300]
    if kind == "text":
        if not text:
            raise ValueError("消息内容不能为空")
        if len(text) > MAX_TEXT_LEN:
            raise ValueError(f"消息最长 {MAX_TEXT_LEN} 字")
    else:
        if not media_key:
            raise ValueError("图片消息缺少媒体标识")
        if media_storage not in {"local", "s3"}:
            media_storage = "local"
    uid = int(user["id"])
    if kind == "text":
        # Gate 14I：敏感词过滤 + 重复内容拦截 + 滑动窗口限频（管理员豁免限频）
        chat_guard.check_text(user, text)
    stamp = db.now()
    # Gate 14E：引用回复仅接受同房间有效消息（跨房间 / 不存在一律忽略为 0）
    reply_id = 0
    if int(reply_to or 0) > 0:
        target_row = db.q1(
            "SELECT id, room_key FROM chat_messages WHERE id = ?", (int(reply_to),))
        if target_row and str(target_row.get("room_key") or "") == str(room_key):
            reply_id = int(target_row["id"])
    mention_ids = resolve_mentions(user, room_key, text, mentions) if kind == "text" else []
    msg_id = db.ex(
        "INSERT INTO chat_messages(room_key, sender_id, msg_type, content, media_key,"
        " media_storage, media_mime, deleted, reply_to_msg_id, mentions_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,0,?,?,?)",
        (room_key, uid, kind, text, str(media_key or "")[:200],
         str(media_storage or "local"), str(media_mime or "")[:64],
         reply_id, json.dumps(mention_ids), stamp),
    )
    row = db.q1("SELECT * FROM chat_messages WHERE id = ?", (int(msg_id),))
    # 发送者自动已读
    mark_read(user, room_key, int(msg_id))
    return _message_dict(row or {}, user)


def bot_message(row: dict[str, Any]) -> dict[str, Any]:
    """Gate 16B：序列化机器人消息（广播用；viewer 使用不存在的负数 id 保证 is_self=False）。"""
    return _message_dict(row, {"id": -1})


def delete_message(admin_user: dict[str, Any], msg_id: int) -> dict[str, Any]:
    """管理员撤回/删除任意消息（软删除：保留占位，展示为「该消息已撤回」）。"""
    if str(admin_user.get("role") or "") != "admin":
        raise PermissionError("仅管理员可撤回消息")
    row = db.q1("SELECT * FROM chat_messages WHERE id = ?", (int(msg_id),))
    if not row:
        raise ValueError("消息不存在")
    if not int(row.get("deleted") or 0):
        db.ex("UPDATE chat_messages SET deleted = 1 WHERE id = ?", (int(msg_id),))
        db.audit("chat.delete", actor_type="user", actor_id=int(admin_user["id"]),
                 target=str(msg_id), detail=str(row.get("room_key") or "")[:80])
    updated = db.q1("SELECT * FROM chat_messages WHERE id = ?", (int(msg_id),))
    return _message_dict(updated or row, admin_user)


def clear_room(admin_user: dict[str, Any], room_key: str) -> dict[str, Any]:
    """Gate 16A：管理员一键清空群聊全部历史消息。

    仅管理员可调用；仅允许群聊（总群 global / 裂变小群 tree），防止误清私聊。
    事务内删除该群消息与已读游标，并尽力清理关联媒体文件（清理异常不阻断主事务）。
    """
    if str(admin_user.get("role") or "") != "admin":
        raise PermissionError("仅管理员可清空群消息")
    key = str(room_key or "").strip()
    kind, _target = parse_room(key)
    if kind not in {"global", "tree"}:
        raise ValueError("仅支持清空群聊消息")
    rows = db.q("SELECT id, media_key, media_storage FROM chat_messages WHERE room_key = ?", (key,))
    with db.tx() as conn:
        conn.execute("DELETE FROM chat_messages WHERE room_key = ?", (key,))
        conn.execute("DELETE FROM chat_read_state WHERE room_key = ?", (key,))
    deleted_media = 0
    for row in rows:
        media_key = str(row.get("media_key") or "").strip()
        if not media_key:
            continue
        try:
            if _delete_media(media_key, str(row.get("media_storage") or "local")):
                deleted_media += 1
        except Exception:  # noqa: BLE001 - 单个媒体清理失败不阻断
            pass
    deleted_messages = len(rows)
    db.audit("chat.clear_room", actor_type="user", actor_id=int(admin_user["id"]),
             target=key[:80], detail=f"messages={deleted_messages} media={deleted_media}")
    return {"room_key": key, "deleted_messages": deleted_messages, "deleted_media": deleted_media}


def mark_read(user: dict[str, Any], room_key: str, last_id: int) -> int:
    """推进已读游标（只增不减）。"""
    if not can_access(user, room_key):
        return 0
    uid = int(user["id"])
    mark = max(int(last_id or 0), _read_mark(uid, room_key))
    if mark <= 0:
        return 0
    db.ex(
        "INSERT INTO chat_read_state(user_id, room_key, last_read_msg_id, updated_at)"
        " VALUES (?,?,?,?) ON CONFLICT(user_id, room_key) DO UPDATE SET"
        " last_read_msg_id = excluded.last_read_msg_id, updated_at = excluded.updated_at",
        (uid, room_key, mark, db.now()),
    )
    return mark


def sync_user_unread(user_id: int) -> None:
    """封禁/解封等状态变化后，向该用户在线连接推送最新未读总数（无在线连接则忽略）。"""
    try:
        from .routes.chat import hub

        ids = hub.online_ids()
        if int(user_id) not in ids:
            return
        row = db.q1("SELECT * FROM users WHERE id = ?", (int(user_id),))
        if not row:
            return
        total = 0 if moderation.is_banned(row) else total_unread(row)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(hub.send_user(int(user_id), {"type": "unread", "total": total}))
        except RuntimeError:
            pass
    except Exception:  # noqa: BLE001 - 推送失败不影响主流程
        pass


def latest_id(room_key: str) -> int:
    row = db.q1("SELECT MAX(id) AS m FROM chat_messages WHERE room_key = ?", (room_key,))
    return int((row or {}).get("m") or 0)


# ---------------------------------------------------------------- 图片上传与媒体读取

def media_dir():
    folder = config.get().data_dir / "chat_media"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _safe_key(key: str) -> str:
    raw = str(key or "").strip().lstrip("/")
    if not raw or ".." in raw or "\\" in raw or len(raw) > 180:
        raise ValueError("媒体标识不合法")
    if not all(ch.isalnum() or ch in "-_./" for ch in raw):
        raise ValueError("媒体标识不合法")
    return raw


def _max_upload_bytes() -> int:
    """Gate 14I：单图大小上限（系统设置 1~10MB，默认 5MB）。"""
    try:
        return int(chat_guard.image_max_bytes())
    except Exception:  # noqa: BLE001
        return MAX_UPLOAD_BYTES


def _magic_format(data: bytes) -> str:
    """按文件头魔数识别真实格式；无法识别返回空串（绝不信任扩展名与 Content-Type）。"""
    if not data:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    return ""


def _process_image(data: bytes, *, max_bytes: int | None = None) -> tuple[bytes, str]:
    """Gate 14I：严格校验图片 → 剥离 EXIF 并重编码 → 返回 (bytes, mime)。

    - 大小硬上限：默认 5MB（系统设置 1~10MB 可调）；超限抛 ValueError 由路由转 413；
    - 真实格式：文件头魔数 + Pillow `Image.open().verify()` 双重校验，仅允许 JPEG / PNG / WEBP / GIF；
      伪造 .jpg 后缀的文本 / SVG / ZIP / PDF / HTML / 视频等一律拒绝；
    - 超过 2048px 的超大图自动等比压缩；无透明通道统一输出 JPEG，透明图输出 PNG（彻底剥离 EXIF）。
    """
    if not data:
        raise ValueError("图片为空")
    limit = int(max_bytes or _max_upload_bytes())
    if len(data) > limit:
        mb = max(1, limit // (1024 * 1024))
        raise ValueError(f"图片不能超过 {mb}MB")
    magic = _magic_format(data)
    if magic not in {"JPEG", "PNG", "WEBP", "GIF"}:
        raise ValueError("仅支持 JPG / PNG / WEBP / GIF 图片文件")
    try:
        # 第一道：Pillow 完整性校验（不解析像素数据，只检查结构）
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        # 第二道：重新打开并确认实际格式与魔数一致
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            if fmt not in {"JPEG", "PNG", "WEBP", "GIF"}:
                raise ValueError("仅支持 JPG / PNG / WEBP / GIF 图片文件")
            if fmt != magic:
                raise ValueError("图片文件内容与真实格式不一致")
            img.seek(0)
            frame = img.convert("RGBA" if img.mode in {"RGBA", "LA", "P"} else "RGB")
            frame = ImageOps.exif_transpose(frame)
            if max(frame.size) > MAX_IMAGE_EDGE:
                frame.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
            # 无透明通道输出 JPEG（体积更小）；有透明通道输出 PNG
            has_alpha = frame.mode == "RGBA" and frame.getchannel("A").getextrema()[0] < 255
            out = io.BytesIO()
            if has_alpha:
                frame.save(out, format="PNG", optimize=True)
                mime = "image/png"
            else:
                frame.convert("RGB").save(out, format="JPEG", quality=82, optimize=True,
                                          progressive=True)
                mime = "image/jpeg"
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow 解码失败统一提示
        raise ValueError(f"图片解析失败：{type(exc).__name__}") from exc
    result = out.getvalue()
    if len(result) > limit:
        raise ValueError("图片压缩后仍超过大小上限，请换一张更小的图片")
    return result, mime


def save_upload(user: dict[str, Any], data: bytes, *, filename: str = "") -> dict[str, Any]:
    """保存聊天图片：优先 S3，未配置自动降级本地 /data/chat_media/。"""
    if moderation.is_banned(user):
        raise PermissionError("账号已被封禁，无法上传图片")
    mute = muted_error_info(user)
    if mute is not None:
        raise ChatMutedError(mute)
    # 先做严格格式 / 大小校验（非法文件不占用上传频率额度）
    payload, mime = _process_image(data)
    # Gate 14I：图片上传限频（每分钟 ≤ 5 张，管理员豁免）
    chat_guard.check_image_rate(user)
    # Gate 14I：图片内容安全审核 —— 不通过的图片在落盘 / 上传 S3 之前即被拒绝
    chat_guard.check_image(user, payload, mime)
    ext = ".png" if mime == "image/png" else ".jpg"
    key = f"u{int(user['id'])}/{time.strftime('%Y%m%d')}/{uuid.uuid4().hex}{ext}"
    cfg = s3_storage.config()
    storage = "local"
    if s3_storage.ready(cfg):
        try:
            s3_storage.put_object(cfg, key, payload, mime)
            storage = "s3"
        except Exception:  # noqa: BLE001 - S3 写入失败时自动降级本地，避免聊天不可用
            storage = "local"
    if storage == "local":
        path = media_dir() / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return {"ok": True, "media_key": key, "media_storage": storage, "media_mime": mime,
            "size": len(payload)}


def read_media(user: dict[str, Any], key: str) -> tuple[bytes, str]:
    """鉴权读取聊天图片：校验登录用户可访问引用该图片的会话（防越权与盗链）。"""
    safe = _safe_key(key)
    row = db.q1(
        "SELECT room_key, media_storage, media_mime FROM chat_messages"
        " WHERE media_key = ? ORDER BY id DESC LIMIT 1", (safe,),
    )
    if row is None:
        raise PermissionError("媒体不存在或已过期")
    if not can_access(user, str(row["room_key"])):
        raise PermissionError("无权访问该图片")
    mime = str(row.get("media_mime") or "image/jpeg")
    if str(row.get("media_storage") or "local") == "s3":
        cfg = s3_storage.config()
        if not s3_storage.ready(cfg):
            raise FileNotFoundError("S3 存储未配置")
        return s3_storage.get_object(cfg, safe), mime
    path = media_dir() / safe
    if not path.is_file():
        raise FileNotFoundError("图片文件不存在")
    return path.read_bytes(), mime


def _delete_media(media_key: str, media_storage: str) -> bool:
    key = str(media_key or "").strip()
    if not key:
        return False
    if str(media_storage or "local") == "s3":
        cfg = s3_storage.config()
        if s3_storage.ready(cfg):
            try:
                s3_storage.delete_object(cfg, key)
                return True
            except Exception:  # noqa: BLE001 - 删除失败不阻断数据库清理
                return False
        return False
    try:
        path = media_dir() / _safe_key(key)
        if path.is_file():
            path.unlink()
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


# ---------------------------------------------------------------- 过期清理与定时任务

def cleanup_expired(*, now: int | None = None, retention_days: int | None = None) -> dict[str, Any]:
    """清理过期聊天记录并同步删除对应 S3 对象 / 本地图片文件（避免孤儿文件占用磁盘）。"""
    moment = db.now() if now is None else int(now)
    days = retention_days
    if days is None:
        try:
            days = int(system_settings.effective().get("chat_retention_days") or 3)
        except (TypeError, ValueError):
            days = 3
    days = days if days in system_settings.CHAT_RETENTION_CHOICES else 3
    cutoff = moment - days * 86400
    rows = db.q(
        "SELECT id, media_key, media_storage FROM chat_messages WHERE created_at < ?",
        (cutoff,),
    )
    deleted_messages = 0
    deleted_media = 0
    ids: list[int] = []
    for row in rows:
        ids.append(int(row["id"]))
        if str(row.get("media_key") or "") and _delete_media(
                str(row["media_key"]), str(row.get("media_storage") or "local")):
            deleted_media += 1
    if ids:
        with db.tx() as conn:
            for msg_id in ids:
                conn.execute("DELETE FROM chat_messages WHERE id = ?", (msg_id,))
        deleted_messages = len(ids)
    # 清理已无对应消息的已读游标（避免历史房间残留）
    try:
        db.ex(
            "DELETE FROM chat_read_state WHERE last_read_msg_id > 0 AND last_read_msg_id NOT IN"
            " (SELECT id FROM chat_messages)"
        )
    except Exception:  # noqa: BLE001
        pass
    # 清理本地孤儿文件（无数据库引用的旧文件）
    orphan_files = 0
    try:
        referenced = {
            str(r["media_key"]) for r in db.q(
                "SELECT media_key FROM chat_messages WHERE media_key != ''")
        }
        folder = media_dir()
        if folder.is_dir():
            for path in folder.rglob("*"):
                if not path.is_file():
                    continue
                rel = str(path.relative_to(folder)).replace("\\", "/")
                if rel not in referenced and path.stat().st_mtime < cutoff:
                    try:
                        path.unlink()
                        orphan_files += 1
                    except OSError:
                        pass
    except Exception:  # noqa: BLE001
        pass
    if deleted_messages or deleted_media or orphan_files:
        db.audit("chat.cleanup", actor_type="system",
                 detail=f"messages={deleted_messages} media={deleted_media} orphan={orphan_files} days={days}")
    db.set_setting("chat_last_cleanup_at", str(moment))
    return {"deleted_messages": deleted_messages, "deleted_media": deleted_media,
            "deleted_orphans": orphan_files, "retention_days": days}


_cleanup_thread: threading.Thread | None = None
_cleanup_lock = threading.Lock()


def cleanup_due(*, now: int | None = None) -> bool:
    """按设定周期判断是否到点自动清理；到点则执行并返回 True。"""
    moment = db.now() if now is None else int(now)
    try:
        interval_days = int(system_settings.effective().get("chat_cleanup_interval_days") or 3)
    except (TypeError, ValueError):
        interval_days = 3
    interval_days = interval_days if interval_days in system_settings.CHAT_CLEANUP_INTERVAL_CHOICES else 3
    raw = db.setting("chat_last_cleanup_at", "")
    try:
        last = int(raw) if raw else 0
    except (TypeError, ValueError):
        last = 0
    if last > 0 and moment - last < interval_days * 86400:
        return False
    cleanup_expired(now=moment)
    return True


def _cleanup_loop() -> None:
    while True:
        time.sleep(3600)
        try:
            cleanup_due()
        except Exception:  # noqa: BLE001 - 定时清理失败下轮再试
            pass


def maybe_start_cleanup_from_env() -> bool:
    """启动聊天过期清理后台线程（每小时检查一次；pytest 环境不启动避免跨用例串扰）。"""
    global _cleanup_thread
    if os.environ.get("SFA_CHAT_CLEANUP", "1") == "0":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    with _cleanup_lock:
        if _cleanup_thread is not None and _cleanup_thread.is_alive():
            return False
        _cleanup_thread = threading.Thread(target=_cleanup_loop, name="sfa-chat-cleanup",
                                           daemon=True)
        _cleanup_thread.start()
        return True
