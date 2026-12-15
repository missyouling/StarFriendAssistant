"""Tailscale API 封装：签发带 tag:phone 的一次性 auth key，列出 tailnet 设备。"""
import re

import httpx

from . import config

API = f"https://api.tailscale.com/api/v2/tailnet/{config.TAILSCALE_TAILNET}"
HEADERS = {"Authorization": f"Bearer {config.TAILSCALE_API_KEY}"}


def _safe_desc(desc: str) -> str:
    # Tailscale 只接受字母数字、空格、_ 和 - ；@ . 等字符会 400
    return re.sub(r"[^A-Za-z0-9 _\-]", "_", desc)[:50]



def create_phone_key(desc: str, expiry_minutes: int = 120) -> tuple[str, str]:
    """返回 (key_id, key_text)。key_text 形如 tskey-auth-xxxx，只显示一次。"""
    payload = {
        "capabilities": {
            "devices": {
                "create": {
                    "reusable": False,
                    "ephemeral": False,
                    "preauthorized": True,
                    "tags": [config.PHONE_TAG],
                }
            }
        },
        "expirySeconds": expiry_minutes * 60,
        "description": _safe_desc(desc),
    }
    r = httpx.post(f"{API}/keys", headers=HEADERS, json=payload, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data["id"], data["key"]


def list_devices() -> list[dict]:
    r = httpx.get(f"{API}/devices", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("devices", [])


def phone_devices() -> list[dict]:
    out = []
    for d in list_devices():
        tags = d.get("tags") or []
        if config.PHONE_TAG in tags:
            ips = d.get("addresses") or []
            out.append(
                {
                    "id": d.get("id", ""),
                    "name": d.get("name", ""),
                    "hostname": d.get("hostname", ""),
                    "os": d.get("os", ""),
                    "ip": ips[0] if ips else "",
                    "online": bool(d.get("online")),
                    "last_seen": d.get("lastSeen", ""),
                }
            )
    return out
