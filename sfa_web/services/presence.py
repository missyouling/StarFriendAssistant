"""Gate 17A：全站在线用户口径统一。

服务状态页「在线人数」与聊天列表在线绿点必须同源，避免出现「聊天 2 人亮绿点、状态页只显示 1 人」。

口径 = 当前全站真实在线用户去重总数：
  1. 聊天 `/ws/chat` 在线连接所属用户（`chat.online_ids()`，与绿点完全一致）；
  2. 活跃隧道在线（`tunnel.device_online(device)` 为真）的设备所属用户。

只读聚合，失败时退化为可用的那一部分，绝不影响主接口。
"""
from __future__ import annotations

from .. import chat, db


def tunnel_online_user_ids() -> set[int]:
    """活跃隧道在线的设备所属用户集合（只读探测，异常按空集合处理）。"""
    from .. import tunnel

    ids: set[int] = set()
    try:
        rows = db.q("SELECT * FROM devices WHERE revoked_at = 0")
    except Exception:  # noqa: BLE001 - 表不可用时按空处理
        return ids
    for device in rows:
        try:
            if tunnel.device_online(device):
                uid = int(device.get("user_id") or 0)
                if uid > 0:
                    ids.add(uid)
        except Exception:  # noqa: BLE001 - 单设备探测失败不影响其他设备
            continue
    return ids


def online_user_ids() -> set[int]:
    """当前全站真实在线用户去重总数（聊天 WebSocket 在线 ∪ 活跃隧道在线）。"""
    ids: set[int] = set()
    try:
        ids |= {int(uid) for uid in chat.online_ids() if int(uid) > 0}
    except Exception:  # noqa: BLE001 - 在线连接表异常不影响隧道统计
        pass
    ids |= tunnel_online_user_ids()
    return ids
