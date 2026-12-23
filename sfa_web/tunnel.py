"""隧道与设备凭据：端口池、一次性票据、设备令牌、在线探测。

流程
----
注册成功 → `create_device()` 建一条设备记录并占用一个 remote_port
         → `issue_ticket()` 出 300 秒一次性票据（二维码里只有这个）
扫码     → `claim()` 核销票据，轮换设备令牌与隧道密钥，返回一次性配置
运行中   → `online()` 探测 127.0.0.1:<remote_port>，通即视为隧道在线
"""
from __future__ import annotations

import socket
import sqlite3

from . import config, crypto, db, security


class TunnelError(Exception):
    """隧道相关的可展示错误。"""


def frp_user_for(user_id: int) -> str:
    return f"u{int(user_id)}"


def _used_ports(exclude_device: int = 0) -> set[int]:
    rows = db.q("SELECT remote_port FROM devices WHERE revoked_at = 0 AND id != ?", (exclude_device,))
    return {row["remote_port"] for row in rows}


def free_port_count() -> int:
    """注册前先看池子够不够，避免「用户建好了却没有端口」。"""
    cfg = config.get()
    span = cfg.frp_port_end - cfg.frp_port_start + 1
    if span <= 0:
        return 0
    used = {port for port in _used_ports() if cfg.frp_port_start <= port <= cfg.frp_port_end}
    return max(0, span - len(used))


def allocate_port(user_id: int, *, name: str = "我的手机") -> dict:
    """一个用户一条活动设备；已有则直接返回，不重复占用端口。"""
    existing = db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,))
    if existing:
        return existing

    cfg = config.get()
    if cfg.frp_port_start > cfg.frp_port_end:
        raise TunnelError("端口区间配置有误：起始端口大于结束端口")

    device_token = security.new_secret(32, security.DEVICE_PREFIX)
    secret = security.new_secret(24)
    try:
        with db.tx() as conn:
            # 事务内二次确认：并发首刷/重连时已有活动设备直接复用，避免撞唯一索引
            existing = conn.execute(
                "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,)
            ).fetchone()
            if existing:
                return dict(existing)
            used = {
                row[0]
                for row in conn.execute("SELECT remote_port FROM devices WHERE revoked_at = 0")
            }
            port = next(
                (p for p in range(cfg.frp_port_start, cfg.frp_port_end + 1) if p not in used), None
            )
            if port is None:
                raise TunnelError("穿透端口池已用完，请联系管理员扩容")
            conn.execute(
                "INSERT INTO devices(user_id, name, token_hash, secret_hash, frp_user, remote_port, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (user_id, name[:32], security.digest(device_token), security.digest(secret),
                 frp_user_for(user_id), port, db.now()),
            )
    except sqlite3.IntegrityError as exc:
        raise TunnelError("设备分配冲突，请重试") from exc
    return db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,))


def device_for(user_id: int) -> dict | None:
    return db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,))


def is_bound(user_id: int) -> bool:
    """设备是否已被手机扫码认领（Gate 8B 首页分流依据）。

    allocate_port 在注册时就会预建一条空设备（last_seen_at=0 / rebind_count=0 /
    tunnel_token_hash 为空），此时只能算「占位」；只有 claim() 写入过令牌或心跳，
    或重新生成配置后设备仍保留认领痕迹，才算真正完成绑定。
    """
    device = device_for(user_id)
    if not device:
        return False
    return bool(
        int(device["last_seen_at"] or 0)
        or int(device["rebind_count"] or 0)
        or (device["tunnel_token_hash"] or "")
        or (device["tunnel_token_plain"] or "")
    )


def tunnel_token_of(device: dict | None) -> str:
    """取设备隧道令牌明文（Gate 10C：库里存密文，读取时透明解密并兼容旧明文）。"""
    if not device:
        return ""
    raw = str(device.get("tunnel_token_plain") or "")
    return crypto.decrypt(raw) if raw else ""


def device_by_token(plain: str) -> dict | None:
    if not plain:
        return None
    row = db.q1("SELECT * FROM devices WHERE token_hash = ? AND revoked_at = 0", (security.digest(plain),))
    return row


# 会话边界判定：超过该秒数没有心跳即视为上一会话结束、下一次心跳开启新会话
SESSION_GAP_SECONDS = 120
# Gate 11A：权威在线兜底 —— 设备令牌心跳/插件登录在最近该秒数内到达即视为在线
# （解决容器内 TCP 探测瞬断导致 Web 显示离线、App 看门狗误判重启 frpc 的抖动）
HEARTBEAT_ONLINE_SECONDS = 45
FRP_LOGIN_ONLINE_SECONDS = 90


def _session_down_base_key(device_id: int) -> str:
    return f"down_base_{int(device_id)}"


def _session_start_key(device_id: int) -> str:
    return f"session_start_{int(device_id)}"


def _hb_seen_key(device_id: int) -> str:
    return f"hb_seen_{int(device_id)}"


def _frp_login_key(device_id: int) -> str:
    return f"frp_login_{int(device_id)}"


def mark_heartbeat(device_id: int, kind: str = "api") -> None:
    """Gate 11A：记录设备最近一次存活信号（API 心跳 / 插件登录 / frps 建代理）。"""
    if not device_id:
        return
    stamp = str(db.now())
    key = _hb_seen_key(device_id) if kind != "frp" else _frp_login_key(device_id)
    try:
        db.set_setting(key, stamp)
    except Exception:  # noqa: BLE001 - 存活标记失败不影响主流程
        pass


def _recent(key: str, window: int, now: int) -> bool:
    raw = db.setting(key, "")
    try:
        stamp = int(raw) if raw else 0
    except (TypeError, ValueError):
        stamp = 0
    return stamp > 0 and 0 <= (now - stamp) <= window


def session_started_at(device: dict | None) -> int:
    """Gate 11A：本次会话起点（epoch 秒）；缺失返回 0。"""
    if not device:
        return 0
    raw = db.setting(_session_start_key(device["id"]), "")
    try:
        return int(raw) if raw else 0
    except (TypeError, ValueError):
        return 0


def ensure_session_start(device: dict | None) -> int:
    """Gate 11A：确保会话起点存在；首次在线时懒写入当前时刻。"""
    if not device:
        return 0
    started = session_started_at(device)
    if started <= 0:
        started = db.now()
        db.set_setting(_session_start_key(device["id"]), str(started))
    return started


def session_online_seconds(device: dict | None, online_flag: bool | None = None) -> int:
    """Gate 11A：本次会话在线时长 = now - 会话起点；离线返回 0。"""
    if not device:
        return 0
    up = device_online(device) if online_flag is None else bool(online_flag)
    if not up:
        return 0
    started = ensure_session_start(device)
    return max(0, db.now() - started)


def session_down_bytes(device: dict | None) -> int:
    """Gate 10A：本次会话下行流量 = 累计下行 - 会话开始时的基线。

    没有基线记录（例如老库/首次心跳尚未落基线）时按 0 基线处理，
    等价于展示当前累计值，绝不返回 None 让前端显示「—」。
    """
    if not device:
        return 0
    total = int(device.get("total_down_bytes") or 0)
    raw = db.setting(_session_down_base_key(device["id"]), "")
    try:
        base = int(raw) if raw else 0
    except (TypeError, ValueError):
        base = 0
    return max(0, total - max(0, base))


def touch(device_id: int, *, online_seconds: int = 0, down_bytes: int = 0) -> None:
    """心跳/上报：更新 last_seen_at，并按安全增量累加累计在线时长与累计下行流量。

    增量参数由客户端或调用方给出（非负整数，单次上限防异常写入）；
    旧客户端不传时等价于只更新心跳，完全向后兼容。
    Gate 10A：会话首跳（last_seen=0 或距上次心跳超过 SESSION_GAP_SECONDS）时
    记录当前累计下行作为基线，供「下行流量」展示本次会话增量。
    """
    add_seconds = max(0, min(int(online_seconds or 0), 86400))
    add_bytes = max(0, min(int(down_bytes or 0), 1 << 40))
    moment = db.now()
    row = db.q1("SELECT last_seen_at, total_down_bytes FROM devices WHERE id = ?", (device_id,))
    if row is not None:
        last = int(row["last_seen_at"] or 0)
        if last <= 0 or moment - last > SESSION_GAP_SECONDS:
            db.set_setting(_session_down_base_key(device_id),
                           str(int(row["total_down_bytes"] or 0)))
            # Gate 11A：新会话开始 → 记录会话起点，供「本次时长」累加
            db.set_setting(_session_start_key(device_id), str(moment))
    db.ex(
        "UPDATE devices SET last_seen_at = ?,"
        " total_online_seconds = total_online_seconds + ?,"
        " total_down_bytes = total_down_bytes + ? WHERE id = ?",
        (moment, add_seconds, add_bytes, device_id),
    )


# ---------------------------------------------------------------- 票据

def issue_ticket(user_id: int, purpose: str = "bind") -> dict:
    cfg = config.get()
    plain = security.new_secret(security.TICKET_BYTES)
    expires_at = db.now() + cfg.ticket_ttl
    with db.tx() as conn:
        conn.execute(
            "UPDATE tickets SET used_at = ? WHERE user_id = ? AND purpose = ? AND used_at = 0",
            (db.now(), user_id, purpose),
        )
        conn.execute(
            "INSERT INTO tickets(ticket_hash, user_id, purpose, expires_at, created_at) "
            "VALUES (?,?,?,?,?)",
            (security.digest(plain), user_id, purpose, expires_at, db.now()),
        )
    return {
        "ticket": plain,
        "expires_at": expires_at,
        "ttl": cfg.ticket_ttl,
        "payload": security.ticket_payload(cfg.public_url, plain),
    }


def claim(ticket: str, *, ip: str = "") -> dict:
    """Gate 16C：扫码认领 —— 单事务原子吊销旧设备 / 旧 Token，写入唯一活跃设备。

    显式写入 platform='HarmonyOS'、users.active_channel='app'（即使此前为 frp 也会切回 A，
    避免 App 读到 channel='frp' 误判「已切换至其他通道」而自踢死循环）。
    """
    plain = (ticket or "").strip()
    # 客户端可能把扫码原文整串回传，这里同时接受 `sfa://bind/<t>` 与裸票据。
    if plain.startswith("sfa://bind/"):
        plain = plain[len("sfa://bind/"):]
    if len(plain) < 16:
        raise TunnelError("票据无效")
    # Gate 10H：解绑（尤其是 App 侧 /api/v1/unbind）后 devices 表可能没有活动记录，
    # 这里按票据所属账号幂等补建占位设备，避免重新扫码永远 400「该账号没有可用设备」。
    ticket_row = db.q1(
        "SELECT user_id FROM tickets WHERE ticket_hash = ?", (security.digest(plain),)
    )
    if ticket_row is not None:
        # Gate 14A：被封禁账号禁止继续绑定 / 重绑设备
        from . import moderation

        owner = db.q1("SELECT * FROM users WHERE id = ?", (int(ticket_row["user_id"]),))
        owner = moderation.refresh(owner)
        if owner and moderation.is_banned(owner):
            raise TunnelError("账号已被封禁，暂时无法绑定设备")
        # Gate 13B：账号被限定仅 FRP 通道时，禁止通过通道 A（App 扫码/票据）绑定
        from . import channels

        allowed = channels.allowed_channel_of(int(ticket_row["user_id"]))
        if allowed == "frp":
            raise TunnelError(channels.allowed_gate_message(allowed))
        allocate_port(int(ticket_row["user_id"]))
    moment = db.now()
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM tickets WHERE ticket_hash = ?", (security.digest(plain),)
        ).fetchone()
        if not row:
            raise TunnelError("票据无效或已被使用")
        if row["used_at"]:
            raise TunnelError("票据已被使用，请刷新二维码")
        if row["expires_at"] < moment:
            raise TunnelError("票据已过期，请刷新二维码")
        conn.execute("UPDATE tickets SET used_at = ? WHERE id = ?", (moment, row["id"]))
        device = conn.execute(
            "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id ASC",
            (row["user_id"],),
        ).fetchone()
        if not device:
            raise TunnelError("该账号没有可用设备，请联系管理员")

        # 单账号单设备顶号：新扫码立即原子吊销该账号其他所有活动设备（旧 token / 旧隧道令牌作废）
        kicked = conn.execute(
            "SELECT id, token_hash FROM devices WHERE user_id = ? AND revoked_at = 0 AND id != ?",
            (row["user_id"], device["id"]),
        ).fetchall()
        for old in kicked:
            if old["token_hash"]:
                conn.execute(
                    "INSERT INTO kicked_tokens(token_hash, reason, created_at) VALUES (?,?,?)"
                    " ON CONFLICT(token_hash) DO UPDATE SET reason = excluded.reason,"
                    " created_at = excluded.created_at",
                    (old["token_hash"], "KICKED_OUT", moment),
                )
            conn.execute(
                "UPDATE devices SET revoked_at = ?, revoked_reason = 'KICKED_OUT',"
                " token_hash = ?, secret_hash = ?, tunnel_token_hash = '',"
                " tunnel_token_plain = '', local_ip = '', hdc_port = NULL WHERE id = ?",
                (moment, security.digest(security.new_secret(8)),
                 security.digest(security.new_secret(8)), old["id"]),
            )
        # 记录当前设备旧令牌哈希：旧 App 收到 401 时据此识别 KICKED_OUT 并弹窗退出
        if device["token_hash"]:
            conn.execute(
                "INSERT INTO kicked_tokens(token_hash, reason, created_at) VALUES (?,?,?)"
                " ON CONFLICT(token_hash) DO UPDATE SET reason = excluded.reason,"
                " created_at = excluded.created_at",
                (device["token_hash"], "KICKED_OUT", moment),
            )
        # 每日重绑频控：同一设备 24 小时内最多 5 次扫码换票（防多人共享互踢）
        window_start = int(device["rebind_window_at"] or 0)
        count = int(device["rebind_count"] or 0)
        if moment - window_start >= 86400:
            window_start = moment
            count = 0
        if count >= 5:
            raise TunnelError("该账号 24 小时内重新绑定次数过多，请稍后再试")
        device_token = security.new_secret(32, security.DEVICE_PREFIX)
        secret = security.new_secret(24)
        tunnel_token = security.new_secret(32, TUNNEL_PREFIX)
        conn.execute(
            "UPDATE devices SET token_hash = ?, secret_hash = ?, tunnel_token_hash = ?,"
            " tunnel_token_plain = ?, last_seen_at = ?, revoked_at = 0, revoked_reason = '',"
            " platform = 'HarmonyOS', local_ip = '127.0.0.1',"
            " rebind_count = ?, rebind_window_at = ? WHERE id = ?",
            (security.digest(device_token), security.digest(secret),
             security.digest(tunnel_token), crypto.encrypt(tunnel_token), moment,
             count + 1, window_start, device["id"]),
        )
        # Gate 16C：扫码绑定即切回通道 A（即使账号历史 active_channel 为 frp），
        # 消除 App linkStatus 读到 channel='frp' 触发的「已切换至其他通道」死循环。
        conn.execute("UPDATE users SET active_channel = 'app' WHERE id = ?", (int(row["user_id"]),))
        device_id = device["id"]
        user_id = row["user_id"]

    device = db.q1("SELECT * FROM devices WHERE id = ?", (device_id,))
    db.audit("device.claim", actor_type="user", actor_id=user_id, target=str(device_id), ip=ip)
    return {
        "device_id": device_id,
        "device_name": device["name"],
        "device_token": device_token,
        "platform": "HarmonyOS",
        "channel": "app",
        "api_base": config.get().public_url,
        "tunnel": frp_params(device, secret, tunnel_token),
    }


TUNNEL_PREFIX = "sfat_"


def frp_params(device: dict, secret: str, tunnel_token: str = "") -> dict:
    cfg = config.get()
    mode = config.frp_auth_mode()
    # Gate 10H：下发给 App 的隧道令牌必须是明文；即使上游误传了 enc:v1: 密文也在此透明解密。
    if tunnel_token and crypto.is_encrypted(tunnel_token):
        tunnel_token = crypto.decrypt(tunnel_token)
    proxy_meta = {"user": device["frp_user"], "secret": secret} if mode == "plugin" else {}
    login_meta = {}
    if mode == "plugin":
        login_meta = {"secret": secret}
        if tunnel_token:
            login_meta["token"] = tunnel_token
            # NewProxy 回调读代理级 metadatas：同时带上每设备令牌，refresh 场景（无 secret 明文）也能放行
            proxy_meta = dict(proxy_meta, token=tunnel_token)
    return {
        "mode": mode,
        "server": cfg.frp_server,
        # 兼容别名：部分客户端/文档使用 server_addr
        "server_addr": cfg.frp_server,
        "server_port": cfg.frp_server_port,
        "user": device["frp_user"],
        "remote_port": device["remote_port"],
        "local_ip": device["local_ip"] or "127.0.0.1",
        "hdc_port": device["hdc_port"],
        # plugin 模式：密钥放在 frpc 的 metadatas 里，由 frps 回调本服务校验；
        # legacy 模式：退回 frps 全局 token。
        "secret": secret if mode == "plugin" else None,
        # 实测：frps 的 auth.token 与 httpPlugins 是**叠加**关系，不是替代。
        # 只要 frps 还留着 auth.token，客户端就必须同时带上全局 token。
        "token": cfg.frp_global_token or None,
        # 实测：frps 开 transport.tls.force 时客户端必须开 transport.tls.enable。
        "tls": cfg.frp_tls_force,
        # 实测 frp 0.72 的 NewProxy 回调不一定带 content.user，
        # 因此客户端必须把 user/secret 同时写到代理级 metadatas 里。
        "proxy_metadatas": proxy_meta,
        # Gate 7B：每设备独立隧道令牌（明文仅在本次 claim 下发，库里只存 SHA-256）。
        "tunnel_token": tunnel_token or None,
        # frpc 顶层 metadatas（Login 回调读 content.metas）：secret + token。
        "metadatas": login_meta,
    }


# ---------------------------------------------------------------- 在线状态

def online(remote_port: int) -> bool:
    """frps 只有在 frpc 上线后才会监听这个端口，连得上即在线。"""
    if not remote_port:
        return False
    try:
        with socket.create_connection(
            ("127.0.0.1", int(remote_port)), timeout=config.get().frp_probe_timeout
        ):
            return True
    except OSError:
        return False


def device_online(device: dict | None) -> bool:
    """Gate 11A 权威在线判定（Web 与 App 共用同一真相源）。

    1. 优先 TCP 探测 frps 代理端口（最直接）；
    2. 探测瞬断/容器回环抖动时，回退到设备最近存活信号：
       - 最近 HEARTBEAT_ONLINE_SECONDS 内到达的设备令牌心跳（/link/ping 或 /link/status）；
       - 最近 FRP_LOGIN_ONLINE_SECONDS 内通过 frps 插件鉴权的 Login / NewProxy。
    避免 App 实际在线、Web 却显示「未启动 / 在线人数 0」的分叉。
    """
    if not device:
        return False
    # Gate 13C：维护模式期间非豁免设备一律视为离线（隧道已被要求断开且拒绝重连）
    try:
        from . import maintenance

        if maintenance.blocked_device(device):
            return False
    except Exception:  # noqa: BLE001 - 判定异常不误杀正常在线状态
        pass
    port = int(device.get("remote_port") or 0)
    if port and online(port):
        return True
    now = db.now()
    device_id = int(device.get("id") or 0)
    return bool(device_id) and (
        _recent(_hb_seen_key(device_id), HEARTBEAT_ONLINE_SECONDS, now)
        or _recent(_frp_login_key(device_id), FRP_LOGIN_ONLINE_SECONDS, now)
    )


def _active_channel(user_id: int) -> str:
    """Gate 10D：当前生效通道（'' / 'app' / 'frp'），供 App 检测网页切到通道 B。"""
    row = db.q1("SELECT active_channel FROM users WHERE id = ?", (int(user_id),))
    value = str((row or {}).get("active_channel") or "")
    return value if value in {"app", "frp"} else ""


def link_status(user_id: int) -> dict:
    device = device_for(user_id)
    if not device:
        return {"state": "unbound", "online": False, "bound": False,
                "channel": _active_channel(user_id), "device": None}
    up = device_online(device)
    return {
        "state": "online" if up else "waiting",
        "online": up,
        "bound": is_bound(user_id),
        "channel": _active_channel(user_id),
        "device": {
            "id": device["id"],
            "name": device["name"],
            "remote_port": device["remote_port"],
            "local_ip": device["local_ip"],
            "hdc_port": device["hdc_port"],
            "last_seen_at": device["last_seen_at"],
        },
    }


def reset_tunnel_token(user_id: int) -> str:
    """重置该账号的隧道凭证：旧 tunnel_token 立即作废，返回新明文（库里只存哈希）。"""
    device = device_for(user_id)
    if not device:
        raise TunnelError("尚未绑定设备")
    moment = db.now()
    window_start = int(device["rebind_window_at"] or 0)
    count = int(device["rebind_count"] or 0)
    if moment - window_start >= 86400:
        window_start = moment
        count = 0
    if count >= 5:
        raise TunnelError("该账号 24 小时内重置次数过多，请稍后再试")
    token = security.new_secret(32, TUNNEL_PREFIX)
    db.ex(
        "UPDATE devices SET tunnel_token_hash = ?, tunnel_token_plain = ?,"
        " rebind_count = ?, rebind_window_at = ? WHERE id = ?",
        (security.digest(token), crypto.encrypt(token), count + 1, window_start,
         device["id"]),
    )
    db.audit("device.reset_token", actor_type="user", actor_id=user_id,
             target=str(device["id"]))
    return token


def reset_legacy_secret(device: dict) -> str:
    """legacy 模式刷新：重签设备 secret 并落库，返回明文。"""
    secret = security.new_secret(24)
    db.ex("UPDATE devices SET secret_hash = ? WHERE id = ?",
          (security.digest(secret), device["id"]))
    return secret


def ensure_tunnel_token(device: dict) -> str:
    """Gate 10H：取设备当前隧道令牌明文；缺失时补发一次（不消耗 24h 重绑次数）。"""
    token = tunnel_token_of(device)
    if token:
        return token
    token = security.new_secret(32, TUNNEL_PREFIX)
    db.ex(
        "UPDATE devices SET tunnel_token_hash = ?, tunnel_token_plain = ? WHERE id = ?",
        (security.digest(token), crypto.encrypt(token), device["id"]),
    )
    return token


def revoke_device(user_id: int) -> bool:
    """Gate 16C：单事务彻底吊销该账号全部活动设备与旧通道残余状态。

    - 所有活动设备：标记 REVOKED、清空 token / secret / tunnel token / 网络字段；
    - 旧 device_token 记入 kicked_tokens（reason=REVOKED），App 可精准识别 device_unbound；
    - 清空 users.active_channel（不再残留 frp / app 半吊子状态）；
    - 清空期望运行状态（防解绑后对账器自愈拉起）。
    """
    moment = db.now()
    revoked = 0
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT id, token_hash FROM devices WHERE user_id = ? AND revoked_at = 0",
            (int(user_id),),
        ).fetchall()
        for device in rows:
            if device["token_hash"]:
                conn.execute(
                    "INSERT INTO kicked_tokens(token_hash, reason, created_at) VALUES (?,?,?)"
                    " ON CONFLICT(token_hash) DO UPDATE SET reason = excluded.reason,"
                    " created_at = excluded.created_at",
                    (device["token_hash"], "REVOKED", moment),
                )
            conn.execute(
                "UPDATE devices SET revoked_at = ?, revoked_reason = 'REVOKED', token_hash = ?,"
                " secret_hash = ?, tunnel_token_hash = '', tunnel_token_plain = '',"
                " local_ip = '', hdc_port = NULL WHERE id = ?",
                (moment, security.digest(security.new_secret(8)),
                 security.digest(security.new_secret(8)), device["id"]),
            )
            revoked += 1
        conn.execute("UPDATE users SET active_channel = '' WHERE id = ?", (int(user_id),))
    if not revoked:
        return False
    try:
        from . import desired_state

        desired_state.clear(user_id)
    except Exception:  # noqa: BLE001 - 期望状态清理失败不影响吊销
        pass
    db.audit("device.revoke", actor_type="user", actor_id=user_id, target="all")
    return True


# ---------------------------------------------------------------- frps 插件

def _plugin_device(user: str, secret: str, token: str = "") -> dict | None:
    """先按 frp 用户找，找不到再按设备密钥反查。

    frp 0.72 的实测行为：`Login` 的 content 带 `user`，而 `NewProxy` 的 content
    不一定带（取决于客户端是否在代理上写 user/metadatas）。所以身份解析必须有两条路，
    否则建代理阶段会误判成「未知用户」。
    """
    if user:
        device = db.q1("SELECT * FROM devices WHERE frp_user = ? AND revoked_at = 0", (user,))
        if device:
            return device
    if secret:
        return db.q1("SELECT * FROM devices WHERE secret_hash = ? AND revoked_at = 0",
                     (security.digest(secret),))
    if token:
        return db.q1("SELECT * FROM devices WHERE tunnel_token_hash = ? AND revoked_at = 0",
                     (security.digest(token),))
    return None


def _plugin_token_ok(device: dict, secret: str, token: str) -> bool:
    """校验凭据：优先每设备独立 tunnel_token（Gate 7B），向下兼容旧 secret。"""
    stored_token = str(device.get("tunnel_token_hash") or "")
    if token and stored_token:
        return security.matches(stored_token, token)
    if secret:
        return security.matches(device["secret_hash"], secret)
    return False


def plugin_login(user: str, secret: str, *, token: str = "", ip: str = "") -> tuple[bool, str]:
    device = _plugin_device(user, secret, token)
    if not device:
        return False, "未知用户"
    if not _plugin_token_ok(device, secret, token):
        return False, "凭据无效"
    # Gate 14A：被封禁账号拒绝 frps 登录（封禁即时切断隧道）
    if _owner_banned(device):
        return False, "账号已被封禁"
    # Gate 13C：维护模式拒绝非豁免设备的隧道登录（管理员设备可豁免）
    if _owner_maintenance_blocked(device):
        return False, "系统维护中，请稍后再试"
    touch(device["id"])
    mark_heartbeat(device["id"], "frp")
    return True, ""


def _owner_banned(device: dict | None) -> bool:
    """Gate 14A：设备所属账号是否处于封禁中（含到期自动解封判定）。"""
    if not device:
        return False
    try:
        from . import moderation

        owner = db.q1("SELECT * FROM users WHERE id = ?", (int(device["user_id"]),))
        owner = moderation.refresh(owner)
        return bool(owner and moderation.is_banned(owner))
    except Exception:  # noqa: BLE001 - 判定异常不误杀正常登录
        return False


def _owner_maintenance_blocked(device: dict | None) -> bool:
    """Gate 13C：设备所属账号在维护期间是否被拦截（管理员豁免）。"""
    if not device:
        return False
    try:
        from . import maintenance

        return bool(maintenance.blocked_device(device))
    except Exception:  # noqa: BLE001 - 判定异常不误拦正常接入
        return False


def plugin_new_proxy(user: str, remote_port: int, secret: str = "",
                     token: str = "", proxy_type: str = "tcp") -> tuple[bool, str]:
    device = _plugin_device(user, secret, token)
    if not device:
        return False, "未知用户"
    if (secret or token) and not _plugin_token_ok(device, secret, token):
        return False, "凭据无效"
    # Gate 14A：被封禁账号拒绝建立新代理
    if _owner_banned(device):
        return False, "账号已被封禁"
    # Gate 13C：维护模式拒绝非豁免设备建立新代理
    if _owner_maintenance_blocked(device):
        return False, "系统维护中，请稍后再试"
    if proxy_type and str(proxy_type).lower() != "tcp":
        return False, "只允许 TCP 代理"
    try:
        port = int(remote_port)
    except (TypeError, ValueError):
        return False, "端口缺失"
    if port != int(device["remote_port"]):
        return False, "端口不属于该账号"
    # Gate 11A：NewProxy 成功即隧道代理已建立 → 记为在线存活信号
    mark_heartbeat(device["id"], "frp")
    return True, ""