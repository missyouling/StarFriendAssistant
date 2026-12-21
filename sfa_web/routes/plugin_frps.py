"""frps 回调接口：让 frps 在客户端登录与建立代理时来问本服务。

为什么必须走插件
----------------
frps 自带的 `auth.token` 是全局的：所有用户共用一个密钥，谁泄露谁全泄露。
`httpPlugins` 把判定权交给本服务，于是可以做到「每设备独立密钥 + 端口归属校验」。

请求/响应格式按 frp 服务端插件协议实现；两种字段名（`metas` / `metadatas`）都接受，
因为不同版本的客户端配置键叫 `metadatas`，而插件侧 payload 里叫 `metas`。
"""
from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from .. import config, db, reconciler, security, tunnel

router = APIRouter(prefix="/plugin/frps")

ALLOW = {"reject": False, "unchange": True}


def reject(reason: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"reject": True, "reject_reason": reason}, status_code=status)


def _authorized(request: Request) -> bool:
    expected = config.get().frp_plugin_token
    if not expected:
        return True
    supplied = request.headers.get("x-sfa-plugin-token") or request.query_params.get("k") or ""
    return hmac.compare_digest(expected, supplied)


PLUGIN_HOSTS = {"127.0.0.1", "localhost", "::1"}
PROXY_HEADERS = ("cf-connecting-ip", "cf-ray", "x-forwarded-for", "x-forwarded-host", "x-real-ip")


def _from_loopback(request: Request) -> bool:
    """插件接口只服务本机 frps。

    这里不能只看来源地址：生产入口是 Cloudflare Tunnel，cloudflared 与 sfa-web 同机，
    公网请求打到 8100 时来源同样是 127.0.0.1。因此再叠两道：
      1. 带任何代理头的一律拒绝（frps 直连本机不会带这些头）；
      2. Host 必须是回环地址，反代会把它改成公网域名。
    """
    if config.get().plugin_allow_any:
        return True
    for header in PROXY_HEADERS:
        if request.headers.get(header):
            return False
    host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    if host not in PLUGIN_HOSTS:
        return False
    peer = request.client.host if request.client else ""
    return peer in PLUGIN_HOSTS or peer.startswith("127.")


def _metas(content: dict[str, Any]) -> dict[str, Any]:
    for key in ("metas", "metadatas"):
        value = content.get(key)
        if isinstance(value, dict):
            return {str(k): str(v) for k, v in value.items()}
    return {}


def _user_name(value: Any) -> str:
    """frp 0.72 实测：`Login` 的 content.user 是字符串，`NewProxy` 的却是对象。

    NewProxy 的 user 形如 `{"user": "u1", "metas": {...}, "run_id": "..."}`，
    直接 str() 会把整块内容（含密钥）写进审计，所以这里只取用户名字段。
    """
    if isinstance(value, dict):
        return str(value.get("user") or "")
    return str(value or "")


internal_router = APIRouter(prefix="/internal")


async def _handle_auth(request: Request):
    if not _from_loopback(request):
        # 不返回 403，避免公网探测者确认该路径的存在
        return Response(status_code=404)
    if not _authorized(request):
        return reject("插件令牌校验失败", 403)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - frps 发来非 JSON 时按协议错误处理
        return reject("请求体不是合法 JSON", 400)

    op = str(body.get("op") or request.query_params.get("op") or "")
    content = body.get("content") or {}
    if not isinstance(content, dict):
        return reject("content 字段格式错误", 400)

    if op == "Login":
        metas = _metas(content)
        user = _user_name(content.get("user")) or metas.get("user", "")
        client_ip = str(content.get("client_address") or "")
        # 同 IP 连续失败限流：5 次失败后短暂封禁 5 分钟，防暴力猜测隧道令牌
        ip_key = client_ip or "unknown"
        if not security.limiter.allow("frp-login-fail", ip_key, 5, 300):
            db.audit("frp.login", actor_type="device", target=user or "-",
                     detail="rejected:rate_limited")
            return reject("尝试过于频繁，请稍后再试")
        allowed, reason = tunnel.plugin_login(
            user, metas.get("secret", ""), token=metas.get("token", ""), ip=client_ip
        )
        if allowed:
            db.audit("frp.login", actor_type="device", target=user or "-",
                     ip=client_ip, detail="allowed")
            return JSONResponse(ALLOW)
        db.audit("frp.login", actor_type="device", target=user or "-",
                 detail=f"rejected:{reason}")
        return reject(reason)

    if op == "NewProxy":
        metas = _metas(content)
        # frp 0.72 实测：NewProxy 的 content.user 是对象，代理级 metadatas 里也带 user/secret
        user = _user_name(content.get("user")) or metas.get("user", "")
        allowed, reason = tunnel.plugin_new_proxy(
            user, content.get("remote_port"), metas.get("secret", ""),
            token=metas.get("token", ""),
            proxy_type=str(content.get("proxy_type") or "tcp"),
        )
        if allowed:
            # Gate 10B：隧道刚上线（NewProxy）→ 异步延迟 4 秒触发期望状态对账
            try:
                device = tunnel._plugin_device(user, metas.get("secret", ""),
                                               token=metas.get("token", ""))
                if device is not None:
                    reconciler.schedule_event_reconcile(
                        int(device["user_id"]), reason="tunnel-online")
            except Exception:  # noqa: BLE001 - 对账调度失败不影响代理建立
                pass
            return JSONResponse(ALLOW)
        db.audit("frp.newproxy", actor_type="device", target=user or "-",
                 detail=f"rejected:{reason}")
        return reject(reason)

    # Gate 13C：维护期间拒绝非豁免设备的其余算子（CloseProxy 等带身份字段的算子；
    # Ping / NewWorkConn 不带用户身份，由 frps 在客户端下次重连 Login 时统一拒绝）。
    try:
        from .. import maintenance

        if maintenance.is_enabled():
            metas = _metas(content)
            user = _user_name(content.get("user")) or metas.get("user", "")
            if user or metas.get("secret") or metas.get("token"):
                device = tunnel._plugin_device(user, metas.get("secret", ""),
                                               token=metas.get("token", ""))
                if device is not None and maintenance.blocked_device(device):
                    db.audit("frp.ops", actor_type="device", target=user or "-",
                             detail=f"rejected:maintenance:{op or 'unknown'}")
                    return reject("系统维护中，请稍后再试")
    except Exception:  # noqa: BLE001 - 判定异常不误拦 frps 内部算子
        pass
    # 其他算子（Ping/NewWorkConn 等）不拦，交给 frps 自身逻辑。
    return JSONResponse(ALLOW)


@router.get("/health")
async def health():
    return {"ok": True, "mode": config.frp_auth_mode(),
            "token_required": bool(config.get().frp_plugin_token)}


@router.post("/auth")
async def auth(request: Request):
    """frps httpPlugins 回调（旧路径，向后兼容）。"""
    return await _handle_auth(request)


@internal_router.post("/frp-auth")
async def internal_frp_auth(request: Request):
    """frps httpPlugins 回调（Gate 7B 新路径：POST /internal/frp-auth）。"""
    return await _handle_auth(request)
