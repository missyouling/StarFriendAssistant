"""Gate 14A：管理员「用户管理」聚合层（列表 / 裂变树 / 详情 / 封禁 / AI 诊断）。

列表视图字段：古诗昵称 + 邮箱 + 客户端类型徽章、在线/封禁状态 + 异常标签、
注册日期、下游裂变人数、本次/累计在线时长、累计流量。
裂变树视图：以邀请关系（invite_codes.used_by_user_id → owner_user_id）构建完整森林，
节点带客户端徽章、古诗昵称与封禁标记，点击任意节点打开右侧详情抽屉。
"""
from __future__ import annotations

from typing import Any

from . import anomaly, avatar, channels, db, moderation, tunnel
from .services import presence

STATUS_FILTERS = ("all", "online", "anomaly", "banned", "app", "frp", "unbound")

# Gate 14C：用户管理列表排序字段（前端下拉值 → 列表项字段）
SORT_FIELDS = {
    "created_at": "created_at",
    "total_seconds": "total_seconds",
    "online_seconds": "total_seconds",
    "total_down_bytes": "total_down_bytes",
    "traffic": "total_down_bytes",
    "downstream_count": "downstream_count",
    "downstream": "downstream_count",
}
SORT_DEFAULT = "created_at"


def _user_client_channel(row: dict[str, Any], device: dict[str, Any] | None) -> str:
    """客户端类型通道：优先 active_channel；存量已绑定 App 设备按心跳版本兜底为 app。"""
    channel = str(row.get("active_channel") or "")
    if channel in {"app", "frp"}:
        return channel
    if device and int(device.get("app_version_code") or 0) > 0:
        return "app"
    return ""


def _client_badge(channel: str) -> dict[str, str]:
    return channels.client_badge(channel)


def _is_online(device: dict[str, Any] | None) -> bool:
    if not device:
        return False
    try:
        return bool(tunnel.device_online(device))
    except Exception:  # noqa: BLE001 - 探测异常按离线处理
        return False


def _duration_now(user_id: int, *, running: bool | None = None) -> dict[str, int]:
    """本次 / 累计任务在线时长（与 task_duration 唯一真相源口径一致）。

    session_started_at > 0 表示存在未结束会话：
      - 本次时长 = now - session_started_at（页面加载瞬间的快照值）；
      - 累计时长 = total_seconds + 本次未结算增量（now - last_settle_at）。
    """
    try:
        from . import task_duration

        row = task_duration._row(user_id)  # noqa: SLF001 - 同包内部读取
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        return {"session_seconds": 0, "total_seconds": 0}
    total = int(row.get("total_seconds") or 0)
    started = int(row.get("session_started_at") or 0)
    last = int(row.get("last_settle_at") or 0)
    if started <= 0:
        return {"session_seconds": 0, "total_seconds": total}
    now = db.now()
    session = max(0, now - started)
    live_total = total + max(0, now - (last or started))
    return {"session_seconds": session, "total_seconds": live_total}


def _fission_counts() -> tuple[dict[int, int], dict[int, int]]:
    """返回 (直邀人数 map, 下游总人数 map)：按 invite_codes 已核销记录统计。"""
    rows = db.q(
        "SELECT owner_user_id, used_by_user_id FROM invite_codes"
        " WHERE used_by_user_id > 0 AND owner_user_id > 0"
    )
    children: dict[int, list[int]] = {}
    for row in rows:
        owner = int(row["owner_user_id"] or 0)
        child = int(row["used_by_user_id"] or 0)
        if owner and child and child not in children.setdefault(owner, []):
            children[owner].append(child)
    direct = {uid: len(kids) for uid, kids in children.items()}
    total: dict[int, int] = {}
    for uid in list(children.keys()):
        stack = list(children.get(uid, []))
        seen: set[int] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(children.get(node, []))
        total[uid] = len(seen)
    return direct, total


def _batch_metrics(now: int) -> dict[int, dict[str, Any]]:
    """批量收集异常规则所需指标（避免逐用户多次查询）。"""
    since = now - 24 * 3600
    devices: dict[int, dict[str, Any]] = {}
    for row in db.q("SELECT * FROM devices WHERE revoked_at = 0 ORDER BY id DESC"):
        devices.setdefault(int(row["user_id"]), row)
    durations = {int(r["user_id"]): r for r in db.q("SELECT * FROM task_duration")}
    reconnect: dict[int, int] = {}
    for row in db.q(
        "SELECT target, COUNT(*) AS n FROM audit_log WHERE action = 'frp.login'"
        " AND created_at >= ? GROUP BY target", (since,),
    ):
        target = str(row.get("target") or "")
        if target.startswith("u") and target[1:].isdigit():
            reconnect[int(target[1:])] = int(row["n"] or 0)
    errors: dict[int, int] = {}
    for row in db.q(
        "SELECT actor_id, COUNT(*) AS n FROM audit_log WHERE created_at >= ? AND ("
        " (action = 'notify.sent' AND detail = 'task_error')"
        " OR action = 'farm.reconcile.failed') GROUP BY actor_id", (since,),
    ):
        errors[int(row["actor_id"] or 0)] = int(row["n"] or 0)
    invitees_24h: dict[int, int] = {}
    invitees_total: dict[int, int] = {}
    for row in db.q(
        "SELECT owner_user_id, COUNT(*) AS n,"
        " SUM(CASE WHEN used_at >= ? THEN 1 ELSE 0 END) AS recent"
        " FROM invite_codes WHERE used_by_user_id > 0 AND owner_user_id > 0"
        " GROUP BY owner_user_id", (since,),
    ):
        owner = int(row["owner_user_id"] or 0)
        invitees_total[owner] = int(row["n"] or 0)
        invitees_24h[owner] = int(row["recent"] or 0)
    out: dict[int, dict[str, Any]] = {}
    for row in db.q("SELECT id, role, created_at FROM users"):
        uid = int(row["id"])
        device = devices.get(uid)
        duration = durations.get(uid) or {}
        out[uid] = {
            "user_id": uid,
            "role": str(row.get("role") or "user"),
            "total_down_bytes": int((device or {}).get("total_down_bytes") or 0),
            "total_online_seconds": int((device or {}).get("total_online_seconds") or 0),
            "task_total_seconds": int(duration.get("total_seconds") or 0),
            "reconnect_24h": reconnect.get(uid, 0),
            "error_24h": errors.get(uid, 0),
            "invitee_24h": invitees_24h.get(uid, 0),
            "invitee_total": invitees_total.get(uid, 0),
            "fission_depth": 0,
            "account_days": max(1, (now - int(row.get("created_at") or now)) // 86400 + 1),
        }
    return out


def list_users(*, q: str = "", status: str = "all", sort_by: str = SORT_DEFAULT,
               order: str = "desc", now: int | None = None) -> dict[str, Any]:
    """用户管理列表 + 顶部 4 张汇总 KPI 卡数据（Gate 14C：支持筛选与排序）。"""
    moment = db.now() if now is None else int(now)
    moderation.expire_due(now=moment)
    query = str(q or "").strip().lower()
    status = str(status or "all").strip().lower()
    if status not in STATUS_FILTERS:
        status = "all"
    sort_key = SORT_FIELDS.get(str(sort_by or "").strip().lower(), SORT_DEFAULT)
    order = "asc" if str(order or "").strip().lower() == "asc" else "desc"
    rows = db.q("SELECT * FROM users ORDER BY id ASC")
    devices: dict[int, dict[str, Any]] = {}
    for row in db.q("SELECT * FROM devices WHERE revoked_at = 0 ORDER BY id DESC"):
        devices.setdefault(int(row["user_id"]), row)
    direct, downstream = _fission_counts()
    metrics_map = _batch_metrics(moment)
    dismissed_map = anomaly.active_dismissals_map(now=moment)
    # Gate 20I-Hotfix：与状态页 / 聊天绿点共用 presence 唯一口径（隧道在线 ∪ 网页在线）
    tunnel_ids = presence.tunnel_online_user_ids()
    web_ids = presence.web_online_user_ids()
    online_counts = presence.counts(tunnel_ids=tunnel_ids, web_ids=web_ids)
    items: list[dict[str, Any]] = []
    summary = {"total": len(rows), "online": 0, "tunnel_online_count": 0, "anomaly": 0, "banned": 0}
    for row in rows:
        uid = int(row["id"])
        device = devices.get(uid)
        channel = _user_client_channel(row, device)
        badge = _client_badge(channel)
        online_fields = presence.presence_fields(uid, tunnel_ids=tunnel_ids, web_ids=web_ids)
        online = bool(online_fields["online"])
        ban = moderation.ban_info(row, now=moment)
        tags = anomaly.rule_tags_from_metrics(metrics_map.get(uid) or {"user_id": uid},
                                               dismissed=dismissed_map.get(uid))
        cached = anomaly.cached_ai(uid, now=moment)
        ai_tags = list((cached or {}).get("tags") or [])
        duration = _duration_now(uid)
        if online:
            summary["online"] += 1
        if ban["banned"]:
            summary["banned"] += 1
        if tags or ai_tags:
            summary["anomaly"] += 1
        item = {
            "id": uid,
            "nickname": str(row.get("nickname") or ""),
            "avatar_seed": avatar.seed_for(row),
            "email": str(row.get("email") or ""),
            "role": str(row.get("role") or "user"),
            "is_admin": str(row.get("role") or "") == "admin",
            "is_initial_admin": bool(int(row.get("is_initial_admin") or 0)),
            "created_at": int(row.get("created_at") or 0),
            "last_login_at": int(row.get("last_login_at") or 0),
            "channel": channel,
            "client_label": badge["label"],
            "client_kind": badge["kind"],
            "allowed_channel": channels.allowed_channel_of(uid),
            "online": online,
            "tunnel_online": bool(online_fields["tunnel_online"]),
            "web_online": bool(online_fields["web_online"]),
            "online_state": str(online_fields["online_state"]),
            "banned": ban["banned"],
            "ban": ban,
            "tags": tags,
            "ai_tags": ai_tags,
            "ai_advice": str((cached or {}).get("advice") or ""),
            "downstream_count": int(direct.get(uid, 0)),
            "downstream_total": int(downstream.get(uid, 0)),
            "session_seconds": duration["session_seconds"],
            "total_seconds": duration["total_seconds"],
            "total_down_bytes": int((device or {}).get("total_down_bytes") or 0),
            "session_down_bytes": tunnel.session_down_bytes(device) if device else 0,
            "total_online_seconds": int((device or {}).get("total_online_seconds") or 0),
        }
        items.append(item)
    # 过滤
    if query:
        items = [it for it in items
                 if query in it["email"].lower() or query in it["nickname"].lower()
                 or query in str(it["id"])]
    if status == "online":
        items = [it for it in items if it["online"]]
    elif status == "anomaly":
        items = [it for it in items if it["tags"] or it["ai_tags"]]
    elif status == "banned":
        items = [it for it in items if it["banned"]]
    elif status in {"app", "frp"}:
        items = [it for it in items if it["channel"] == status]
    elif status == "unbound":
        items = [it for it in items if it["channel"] not in ("app", "frp")]
    # Gate 14C：稳定排序（数值相同按用户 ID 兜底，升/降序均确定）
    items.sort(key=lambda it: (int(it.get(sort_key) or 0), int(it["id"])),
               reverse=(order == "desc"))
    summary["online"] = int(online_counts["online_count"])
    summary["tunnel_online_count"] = int(online_counts["tunnel_online_count"])
    return {"items": items, "summary": summary, "filtered": len(items),
            "status": status, "q": query, "sort_by": sort_key, "order": order}


def downstream_overview(user_id: int, limit: int = 20) -> dict[str, Any]:
    """用户详情抽屉「下游裂变概览」：直邀列表 + 下游总数。"""
    uid = int(user_id)
    rows = db.q(
        "SELECT i.used_by_user_id, i.used_at, i.code, u.email, u.nickname,"
        " u.active_channel, u.banned_until, u.created_at"
        " FROM invite_codes i LEFT JOIN users u ON u.id = i.used_by_user_id"
        " WHERE i.owner_user_id = ? AND i.used_by_user_id > 0"
        " ORDER BY i.used_at DESC LIMIT ?",
        (uid, max(1, min(100, int(limit)))),
    )
    direct, total = _fission_counts()
    children: list[dict[str, Any]] = []
    for row in rows:
        child_id = int(row["used_by_user_id"] or 0)
        channel = str(row.get("active_channel") or "")
        badge = _client_badge(channel)
        children.append({
            "user_id": child_id,
            "email": str(row.get("email") or ""),
            "nickname": str(row.get("nickname") or ""),
            "avatar_seed": avatar.seed_for({"id": child_id, "role": "user",
                                            "nickname": row.get("nickname") or ""}),
            "channel": channel,
            "client_label": badge["label"],
            "client_kind": badge["kind"],
            "registered_at": int(row.get("created_at") or 0),
            "used_at": int(row.get("used_at") or 0),
            "banned": moderation.is_banned({"banned_until": row.get("banned_until") or 0}),
        })
    return {"direct_count": int(direct.get(uid, 0)),
            "downstream_total": int(total.get(uid, 0)),
            "children": children}


def user_detail(user_id: int, *, now: int | None = None) -> dict[str, Any] | None:
    """用户详情抽屉：完整指标、设备与通道、封禁历史、下游概览、AI 异常诊断缓存。"""
    moment = db.now() if now is None else int(now)
    uid = int(user_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        return None
    device = db.q1(
        "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    channel = _user_client_channel(row, device)
    badge = _client_badge(channel)
    online_fields = presence.presence_fields(uid)
    online = bool(online_fields["online"])
    ban = moderation.ban_info(row, now=moment)
    metrics = anomaly.gather_metrics(uid, now=moment)
    tags = anomaly.rule_tags(uid, now=moment, metrics=metrics)
    cached = anomaly.cached_ai(uid, now=moment)
    duration = _duration_now(uid)
    link = tunnel.link_status(uid) if device else {"state": "unbound", "online": False}
    invite = db.q1(
        "SELECT code, used_count, max_uses, used_by_user_id, allowed_channel, source"
        " FROM invite_codes WHERE owner_user_id = ? AND source = 'user_personal'"
        " ORDER BY id ASC LIMIT 1", (uid,),
    )
    device_info = None
    if device:
        device_info = {
            "id": int(device["id"]),
            "name": str(device.get("name") or ""),
            "platform": str(device.get("platform") or ""),
            "remote_port": int(device.get("remote_port") or 0),
            "local_ip": str(device.get("local_ip") or ""),
            "hdc_port": device.get("hdc_port"),
            "last_seen_at": int(device.get("last_seen_at") or 0),
            "app_version_code": int(device.get("app_version_code") or 0),
            "app_version_name": str(device.get("app_version_name") or ""),
            "total_online_seconds": int(device.get("total_online_seconds") or 0),
            "total_down_bytes": int(device.get("total_down_bytes") or 0),
            "revoked_at": int(device.get("revoked_at") or 0),
            "revoked_reason": str(device.get("revoked_reason") or ""),
        }
    return {
        "user": {
            "id": uid,
            "nickname": str(row.get("nickname") or ""),
            "avatar_seed": avatar.seed_for(row),
            "email": str(row.get("email") or ""),
            "role": str(row.get("role") or "user"),
            "is_admin": str(row.get("role") or "") == "admin",
            "is_initial_admin": bool(int(row.get("is_initial_admin") or 0)),
            "created_at": int(row.get("created_at") or 0),
            "last_login_at": int(row.get("last_login_at") or 0),
            "active_channel": str(row.get("active_channel") or ""),
            "allowed_channel": channels.allowed_channel_of(uid),
            "allowed_channel_label": channels.allowed_label(channels.allowed_channel_of(uid)),
            "has_password": bool(str(row.get("password_hash") or "")),
        },
        "client": {"channel": channel, "label": badge["label"], "kind": badge["kind"]},
        "online": online,
        "tunnel_online": bool(online_fields["tunnel_online"]),
        "web_online": bool(online_fields["web_online"]),
        "online_state": str(online_fields["online_state"]),
        "tunnel_state": str(link.get("state") or "unbound"),
        "ban": ban,
        "metrics": {
            "session_seconds": duration["session_seconds"],
            "total_seconds": duration["total_seconds"],
            "total_online_seconds": int(metrics.get("total_online_seconds") or 0),
            "total_down_bytes": int(metrics.get("total_down_bytes") or 0),
            "session_down_bytes": tunnel.session_down_bytes(device) if device else 0,
            "reconnect_24h": int(metrics.get("reconnect_24h") or 0),
            "error_24h": int(metrics.get("error_24h") or 0),
            "invitee_24h": int(metrics.get("invitee_24h") or 0),
            "invitee_total": int(metrics.get("invitee_total") or 0),
            "fission_depth": int(metrics.get("fission_depth") or 0),
            "account_days": int(metrics.get("account_days") or 1),
        },
        "device": device_info,
        "invite": dict(invite) if invite else None,
        "tags": tags,
        "ai": cached,
        "ban_history": moderation.history(uid),
        "downstream": downstream_overview(uid),
    }


def fission_tree(*, now: int | None = None) -> dict[str, Any]:
    """完整人员裂变森林：根节点为无上级的用户（含管理员），子节点为被邀请人。"""
    moment = db.now() if now is None else int(now)
    rows = db.q("SELECT * FROM users ORDER BY id ASC")
    devices: dict[int, dict[str, Any]] = {}
    for row in db.q("SELECT * FROM devices WHERE revoked_at = 0 ORDER BY id DESC"):
        devices.setdefault(int(row["user_id"]), row)
    users: dict[int, dict[str, Any]] = {}
    parent: dict[int, int] = {}
    for row in rows:
        uid = int(row["id"])
        users[uid] = row
    for row in db.q(
        "SELECT owner_user_id, used_by_user_id, used_at, code FROM invite_codes"
        " WHERE used_by_user_id > 0 ORDER BY id ASC"
    ):
        child = int(row["used_by_user_id"] or 0)
        owner = int(row["owner_user_id"] or 0)
        if child and child not in parent:
            parent[child] = owner
    direct, downstream = _fission_counts()
    tunnel_ids = presence.tunnel_online_user_ids()
    web_ids = presence.web_online_user_ids()
    nodes: dict[int, dict[str, Any]] = {}
    for uid, row in users.items():
        device = devices.get(uid)
        channel = _user_client_channel(row, device)
        badge = _client_badge(channel)
        ban = moderation.ban_info(row, now=moment)
        online_fields = presence.presence_fields(uid, tunnel_ids=tunnel_ids, web_ids=web_ids)
        nodes[uid] = {
            "user_id": uid,
            "nickname": str(row.get("nickname") or ""),
            "avatar_seed": avatar.seed_for(row),
            "email": str(row.get("email") or ""),
            "role": str(row.get("role") or "user"),
            "is_admin": str(row.get("role") or "") == "admin",
            "is_initial_admin": bool(int(row.get("is_initial_admin") or 0)),
            "channel": channel,
            "client_label": badge["label"],
            "client_kind": badge["kind"],
            "online": bool(online_fields["online"]),
            "tunnel_online": bool(online_fields["tunnel_online"]),
            "web_online": bool(online_fields["web_online"]),
            "online_state": str(online_fields["online_state"]),
            "banned": ban["banned"],
            "ban": ban,
            "registered_at": int(row.get("created_at") or 0),
            "invitee_count": int(direct.get(uid, 0)),
            "downstream_total": int(downstream.get(uid, 0)),
            "children": [],
        }
    roots: list[int] = []
    for uid in nodes:
        owner = parent.get(uid)
        if owner and owner in nodes and owner != uid:
            nodes[owner]["children"].append(nodes[uid])
        else:
            roots.append(uid)

    def _sort_tree(node: dict[str, Any]) -> dict[str, Any]:
        node["children"].sort(key=lambda n: (0 if n.get("is_admin") else 1, n["user_id"]))
        for child in node["children"]:
            _sort_tree(child)
        node["child_total"] = len(node["children"])
        return node

    # 管理员置顶，其次按注册时间
    ordered = sorted(
        (nodes[uid] for uid in roots),
        key=lambda n: (0 if n["is_admin"] else 1, n["registered_at"], n["user_id"]),
    )
    return {"roots": [_sort_tree(n) for n in ordered], "total": len(nodes)}
