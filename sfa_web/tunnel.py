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

from . import config, db, security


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


def device_by_token(plain: str) -> dict | None:
    if not plain:
        return None
    row = db.q1("SELECT * FROM devices WHERE token_hash = ? AND revoked_at = 0", (security.digest(plain),))
    return row


def touch(device_id: int, *, online_seconds: int = 0, down_bytes: int = 0) -> None:
    """心跳/上报：更新 last_seen_at，并按安全增量累加累计在线时长与累计下行流量。

    增量参数由客户端或调用方给出（非负整数，单次上限防异常写入）；
    旧客户端不传时等价于只更新心跳，完全向后兼容。
    """
    add_seconds = max(0, min(int(online_seconds or 0), 86400))
    add_bytes = max(0, min(int(down_bytes or 0), 1 << 40))
    db.ex(
        "UPDATE devices SET last_seen_at = ?,"
        " total_online_seconds = total_online_seconds + ?,"
        " total_down_bytes = total_down_bytes + ? WHERE id = ?",
        (db.now(), add_seconds, add_bytes, device_id),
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
    plain = (ticket or "").strip()
    # 客户端可能把扫码原文整串回传，这里同时接受 `sfa://bind/<t>` 与裸票据。
    if plain.startswith("sfa://bind/"):
        plain = plain[len("sfa://bind/"):]
    if len(plain) < 16:
        raise TunnelError("票据无效")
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
            "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (row["user_id"],)
        ).fetchone()
        if not device:
            raise TunnelError("该账号没有可用设备，请联系管理员")

        device_token = security.new_secret(32, security.DEVICE_PREFIX)
        secret = security.new_secret(24)
        conn.execute(
            "UPDATE devices SET token_hash = ?, secret_hash = ?, last_seen_at = ? WHERE id = ?",
            (security.digest(device_token), security.digest(secret), moment, device["id"]),
        )
        device_id = device["id"]
        user_id = row["user_id"]

    device = db.q1("SELECT * FROM devices WHERE id = ?", (device_id,))
    db.audit("device.claim", actor_type="user", actor_id=user_id, target=str(device_id), ip=ip)
    return {
        "device_id": device_id,
        "device_name": device["name"],
        "device_token": device_token,
        "api_base": config.get().public_url,
        "tunnel": frp_params(device, secret),
    }


def frp_params(device: dict, secret: str) -> dict:
    cfg = config.get()
    mode = config.frp_auth_mode()
    proxy_meta = {"user": device["frp_user"], "secret": secret} if mode == "plugin" else {}
    return {
        "mode": mode,
        "server": cfg.frp_server,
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


def link_status(user_id: int) -> dict:
    device = device_for(user_id)
    if not device:
        return {"state": "unbound", "online": False, "device": None}
    up = online(device["remote_port"])
    return {
        "state": "online" if up else "waiting",
        "online": up,
        "device": {
            "id": device["id"],
            "name": device["name"],
            "remote_port": device["remote_port"],
            "local_ip": device["local_ip"],
            "hdc_port": device["hdc_port"],
            "last_seen_at": device["last_seen_at"],
        },
    }


def revoke_device(user_id: int) -> bool:
    device = device_for(user_id)
    if not device:
        return False
    db.ex(
        "UPDATE devices SET revoked_at = ?, token_hash = ?, secret_hash = ? WHERE id = ?",
        (db.now(), security.digest(security.new_secret(8)), security.digest(security.new_secret(8)),
         device["id"]),
    )
    db.audit("device.revoke", actor_type="user", actor_id=user_id, target=str(device["id"]))
    return True


# ---------------------------------------------------------------- frps 插件

def _plugin_device(user: str, secret: str) -> dict | None:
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
    return None


def plugin_login(user: str, secret: str, *, ip: str = "") -> tuple[bool, str]:
    device = _plugin_device(user, secret)
    if not device:
        return False, "未知用户"
    if not security.matches(device["secret_hash"], secret):
        return False, "凭据无效"
    touch(device["id"])
    return True, ""


def plugin_new_proxy(user: str, remote_port: int, secret: str = "") -> tuple[bool, str]:
    device = _plugin_device(user, secret)
    if not device:
        return False, "未知用户"
    if secret and not security.matches(device["secret_hash"], secret):
        return False, "凭据无效"
    try:
        port = int(remote_port)
    except (TypeError, ValueError):
        return False, "端口缺失"
    if port != int(device["remote_port"]):
        return False, "端口不属于该账号"
    return True, ""