"""Gate 17A / 20I-Hotfix：全站在线用户唯一口径（Single Source of Truth）。

服务状态「在线人数」、用户管理「当前在线 + 状态胶囊」、聊天列表/成员/名片绿点必须同源，
避免出现「聊天 2 人亮绿点、状态页只显示 1 人」或「App 隧道在线、用户管理却显示离线」。

统一口径：
  - tunnel_online：FRP 隧道权威在线（`tunnel.device_online(device)` 为真）；
  - web_online：Web / 聊天近期活跃在线（`/ws/chat` 在线连接所属用户）；
  - is_online = tunnel_online or web_online（活跃在线并集）。

只读聚合，失败时退化为可用的那一部分，绝不影响主接口。
"""
from __future__ import annotations

from typing import Any

from .. import chat, db

STATE_TUNNEL = "tunnel"
STATE_WEB = "web"
STATE_OFFLINE = "offline"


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


def web_online_user_ids() -> set[int]:
    """Web / 聊天活跃在线用户集合（`/ws/chat` 在线连接，异常按空集合处理）。"""
    try:
        return {int(uid) for uid in chat.online_ids() if int(uid) > 0}
    except Exception:  # noqa: BLE001 - 在线连接表异常不影响隧道统计
        return set()


def online_user_ids() -> set[int]:
    """当前全站真实在线用户去重集合（聊天 WebSocket 在线 ∪ 活跃隧道在线）。"""
    return tunnel_online_user_ids() | web_online_user_ids()


def is_online(user_id: int) -> bool:
    """统一在线判定：隧道在线或网页/聊天活跃在线。"""
    uid = int(user_id or 0)
    if uid <= 0:
        return False
    return uid in online_user_ids()


def online_state(user_id: int, *, tunnel_ids: set[int] | None = None,
                 web_ids: set[int] | None = None) -> str:
    """三态：tunnel（隧道在线）/ web（仅网页在线）/ offline（离线）。"""
    uid = int(user_id or 0)
    tunnel_set = tunnel_online_user_ids() if tunnel_ids is None else tunnel_ids
    web_set = web_online_user_ids() if web_ids is None else web_ids
    if uid in tunnel_set:
        return STATE_TUNNEL
    if uid in web_set:
        return STATE_WEB
    return STATE_OFFLINE


def presence_fields(user_id: int, *, tunnel_ids: set[int] | None = None,
                    web_ids: set[int] | None = None) -> dict[str, Any]:
    """给列表/详情/树节点复用的在线字段（批量场景请先算好两个集合再传入）。"""
    uid = int(user_id or 0)
    tunnel_set = tunnel_online_user_ids() if tunnel_ids is None else tunnel_ids
    web_set = web_online_user_ids() if web_ids is None else web_ids
    tunnel_on = uid in tunnel_set
    web_on = uid in web_set
    return {
        "online": bool(tunnel_on or web_on),
        "tunnel_online": bool(tunnel_on),
        "web_online": bool(web_on),
        "online_state": STATE_TUNNEL if tunnel_on else (STATE_WEB if web_on else STATE_OFFLINE),
    }


def counts(*, tunnel_ids: set[int] | None = None,
           web_ids: set[int] | None = None) -> dict[str, int]:
    """三页共用汇总计数：在线并集人数 + 其中隧道在线人数 + 仅网页在线人数。"""
    tunnel_set = tunnel_online_user_ids() if tunnel_ids is None else tunnel_ids
    web_set = web_online_user_ids() if web_ids is None else web_ids
    return {
        "online_count": len(tunnel_set | web_set),
        "tunnel_online_count": len(tunnel_set),
        "web_online_count": len(web_set - tunnel_set),
    }
