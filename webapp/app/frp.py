"""frp 内网穿透：手机侧主动连服务器，把 hdc 端口映射到 VPS 本地端口。

为什么不用 VPN：鸿蒙 hdc 只在 WLAN 网卡上监听，且不接受来自 VPN 隧道的新连接，
所以云端只能“等”手机连出来 —— frp 正好是这个方向。
"""
import io
import os
import socket
from pathlib import Path

import qrcode
from qrcode.image.svg import SvgPathImage

from . import config, db

FRP_NODE = "frp"
TOKEN_FILE = Path(os.environ.get("SFA_FRP_TOKEN_FILE", str(Path.home() / ".config/sfa/frp_token")))
PORT_START, PORT_END = 10002, 10050


def token() -> str:
    env = os.environ.get("SFA_FRP_TOKEN")
    if env:
        return env.strip()
    return TOKEN_FILE.read_text().strip()


def server_addr() -> str:
    return config.FRP_SERVER or "129.225.138.42"


def server_port() -> int:
    return int(os.environ.get("SFA_FRP_BIND_PORT", "10001"))


def alloc_port(user_id: int) -> dict:
    row = db.q1("SELECT * FROM frp_ports WHERE user_id = ?", (user_id,))
    if row:
        return row
    used = {r["remote_port"] for r in db.q("SELECT remote_port FROM frp_ports")}
    for p in range(PORT_START, PORT_END + 1):
        if p not in used:
            db.ex(
                "INSERT INTO frp_ports(user_id, remote_port, created_at) VALUES (?,?,?)",
                (user_id, p, db.now()),
            )
            return db.q1("SELECT * FROM frp_ports WHERE user_id = ?", (user_id,))
    raise RuntimeError("穿透端口池已用完")


def online(remote_port: int) -> bool:
    """frps 只有在手机端 frpc 上线后才会监听这个远程端口。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            return s.connect_ex(("127.0.0.1", remote_port)) == 0
    except Exception:
        return False


def params(remote_port: int) -> dict:
    return {
        "server": server_addr(),
        "server_port": server_port(),
        "token": token(),
        "local_ip": "192.168.2.70",
        "local_port": "见手机无线调试页",
        "remote_port": remote_port,
    }


def config_text(remote_port: int, local_port: str = "42555", local_ip: str = "127.0.0.1") -> str:
    return "\n".join([
        f'serverAddr = "{server_addr()}"',
        f"serverPort = {server_port()}",
        'auth.method = "token"',
        f'auth.token = "{token()}"',
        "",
        "[[proxies]]",
        'name = "sfa-phone"',
        'type = "tcp"',
        f'localIP = "{local_ip}"',
        f"localPort = {local_port}",
        f"remotePort = {remote_port}",
        "",
    ])


def qr_svg(text: str) -> bytes:
    img = qrcode.make(text, image_factory=SvgPathImage, box_size=8, border=1)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()
