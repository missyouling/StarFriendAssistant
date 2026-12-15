"""WireGuard 入网：为每个用户分配 10.66.0.x 与一对密钥，出 .conf 和二维码。"""
import io
import os
import subprocess
import time
from pathlib import Path

import qrcode
from qrcode.image.svg import SvgPathImage

from . import config, db

SERVER_PUB = Path(os.environ.get("SFA_WG_PUB", str(Path.home() / ".config/sfa/wg_server.pub")))
SUBNET_PREFIX = "10.66.0."


def server_pubkey() -> str:
    return SERVER_PUB.read_text().strip()


def _keypair() -> tuple[str, str]:
    priv = subprocess.run(["wg", "genkey"], capture_output=True, text=True, check=True).stdout.strip()
    pub = subprocess.run(["wg", "pubkey"], input=priv, capture_output=True, text=True, check=True).stdout.strip()
    return priv, pub


def _next_ip() -> str:
    rows = db.q("SELECT ip FROM wg_peers")
    used = {r["ip"] for r in rows}
    for n in range(2, 250):
        ip = f"{SUBNET_PREFIX}{n}"
        if ip not in used:
            return ip
    raise RuntimeError("地址池已用完")


def ensure_peer(user_id: int) -> dict:
    row = db.q1("SELECT * FROM wg_peers WHERE user_id = ?", (user_id,))
    if row:
        return row
    priv, pub = _keypair()
    ip = _next_ip()
    db.ex(
        "INSERT INTO wg_peers(user_id, priv, pub, ip, created_at) VALUES (?,?,?,?,?)",
        (user_id, priv, pub, ip, db.now()),
    )
    apply_peer(pub, ip)
    return db.q1("SELECT * FROM wg_peers WHERE user_id = ?", (user_id,))


def apply_peer(pub: str, ip: str) -> None:
    subprocess.run(
        ["sudo", "-n", "wg", "set", "wg0", "peer", pub, "allowed-ips", f"{ip}/32"],
        capture_output=True, text=True, check=False,
    )


def peer_status(pub: str) -> dict:
    """从 `wg show wg0 dump` 读该 peer 的握手时间与流量，判断手机是否真的连上了。"""
    try:
        p = subprocess.run(
            ["sudo", "-n", "wg", "show", "wg0", "dump"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return {"connected": False, "age": None, "rx": 0, "tx": 0}
    for line in (p.stdout or "").splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) >= 8 and parts[0] == pub:
            try:
                handshake = int(parts[4])
            except ValueError:
                handshake = 0
            age = None if handshake <= 0 else max(0, int(time.time()) - handshake)
            return {
                "connected": age is not None and age < 180,
                "age": age,
                "rx": int(parts[5] or 0),
                "tx": int(parts[6] or 0),
            }
    return {"connected": False, "age": None, "rx": 0, "tx": 0}


def conf_text(peer: dict) -> str:
    # 用 /24 而不是 /32：部分移动端客户端（含鸿蒙 vpnExtension 实现）只有拿到带前缀的
    # 地址才会把 10.66.0.0/24 注册成 on-link 路由，否则云端主动发来的包会被直接丢掉。
    return "\n".join([
        "[Interface]",
        f"PrivateKey = {peer['priv']}",
        f"Address = {peer['ip']}/24",
        "DNS = 223.5.5.5",
        "",
        "[Peer]",
        f"PublicKey = {server_pubkey()}",
        f"Endpoint = {config.WG_ENDPOINT}",
        # 只把 10.66.0.0/24 走隧道，不影响手机正常上网
        "AllowedIPs = 10.66.0.0/24",
        "PersistentKeepalive = 25",
        "",
    ])


def conf_qr_svg(peer: dict) -> bytes:
    img = qrcode.make(conf_text(peer), image_factory=SvgPathImage, box_size=8, border=1)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()

