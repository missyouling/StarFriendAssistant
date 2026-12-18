"""通道 B 备用接入：为用户生成专属 frpc TOML（Gate 7C）。

面向应用市场的 `frp助手`（通用 frpc 客户端），用户无法扫码，只能手工粘贴配置。
本模块把该用户专属参数拼成一份完整可用的 TOML：

  - 含 `serverAddr` / `serverPort` / `user` / `loginFailExit = false`；
  - `transport.tls.enable` 跟随服务端 TLS 强制开关，`heartbeatInterval/Timeout` 按实测值；
  - 登录 `metadatas.token` 用每设备独立 `tunnel_token`（`sfat_` 开头），**绝不出现全局主密码**；
  - `[[proxies]]` 含用户填写的 `localPort` 与账号唯一的 `remotePort`。

安全红线：返回体仅在本接口内一次性生成，不落日志；`tunnel_token` 明文只存在 `devices`
的 `tunnel_token_plain`（重置即轮换），绝不返回 `SFA_FRP_TOKEN` 等全局密钥。
"""
from __future__ import annotations

import re
from typing import Any

from . import config, tunnel

LOCAL_PORT_MIN = 1024
LOCAL_PORT_MAX = 65535
HEARTBEAT_INTERVAL = 35
HEARTBEAT_TIMEOUT = 90
_PROXY_NAME = "sfa-phone"


def valid_local_port(port: Any) -> bool:
    try:
        value = int(port)
    except (TypeError, ValueError):
        return False
    return LOCAL_PORT_MIN <= value <= LOCAL_PORT_MAX


def ensure_token(user_id: int) -> tuple[dict[str, Any], str]:
    """取设备与当前隧道令牌明文；旧设备（无明文列）自动补发一次新令牌。"""
    device = tunnel.device_for(user_id)
    if not device:
        raise tunnel.TunnelError("尚未绑定设备")
    token = str(device.get("tunnel_token_plain") or "")
    if not token:
        token = tunnel.reset_tunnel_token(user_id)
        device = tunnel.device_for(user_id)
    return device, token


def _toml_str(value: str) -> str:
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_toml(device: dict[str, Any], token: str, local_port: int) -> str:
    """生成完整 TOML 文本（纯函数，便于测试逐行断言）。"""
    cfg = config.get()
    server_addr = cfg.frp_server or "127.0.0.1"
    lines = [
        "# 星友助手 · 备用接入配置（frp助手）",
        "# 把下面内容整体复制到 frp助手 的配置框里保存并启动；请勿转发给任何人。",
        "",
        f"serverAddr = {_toml_str(server_addr)}",
        f"serverPort = {int(cfg.frp_server_port)}",
        f"user = {_toml_str(str(device['frp_user']))}",
        "loginFailExit = false",
        "",
        "transport.tls.enable = true",
        f"transport.heartbeatInterval = {HEARTBEAT_INTERVAL}",
        f"transport.heartbeatTimeout = {HEARTBEAT_TIMEOUT}",
        "",
        "# 每设备独立隧道令牌（Login 回调校验）；重置凭证后旧配置立即失效",
        f"metadatas.token = {_toml_str(token)}",
        "",
        "[[proxies]]",
        f"name = {_toml_str(_PROXY_NAME)}",
        'type = "tcp"',
        'localIP = "127.0.0.1"',
        f"localPort = {int(local_port)}",
        f"remotePort = {int(device['remote_port'])}",
        f"metadatas.user = {_toml_str(str(device['frp_user']))}",
        f"metadatas.token = {_toml_str(token)}",
        "",
    ]
    # 安全红线：绝不输出 SFA_FRP_TOKEN 等全局主密码，只用每设备独立 tunnel_token。
    return "\n".join(lines)


def mask_toml(text: str) -> str:
    """给展示/日志用的脱敏版：所有 token/secret 值替换为 ***。"""
    return re.sub(r"(token|secret)(\s*=\s*)\"[^\"]*\"",
                  lambda m: f'{m.group(1)}{m.group(2)}"***"', text)
