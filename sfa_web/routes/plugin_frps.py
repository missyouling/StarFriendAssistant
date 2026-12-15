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

from .. import config, db, tunnel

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


def _from_loopback(request: Request) -> bool:
    """插件接口只服务本机 frps。

    服务对外要监听 0.0.0.0:8100，但插件路径不能被公网碰到：frp 0.72 的
    `[[httpPlugins]]` 不支持自定义头，无法用共享令牌替代，只能按来源地址拦。
    """
    if config.get().plugin_allow_any:
        return True
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost"} or host.startswith("127.")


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


@router.post("/auth")
async def auth(request: Request):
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
        allowed, reason = tunnel.plugin_login(
            user, metas.get("secret", ""), ip=str(content.get("client_address") or "")
        )
        if allowed:
            db.audit("frp.login", actor_type="device", target=user or "-",
                     ip=str(content.get("client_address") or ""), detail="allowed")
            return JSONResponse(ALLOW)
        db.audit("frp.login", actor_type="device", target=user or "-",
                 detail=f"rejected:{reason}")
        return reject(reason)

    if op == "NewProxy":
        metas = _metas(content)
        # frp 0.72 实测：NewProxy 的 content.user 是对象，代理级 metadatas 里也带 user/secret
        user = _user_name(content.get("user")) or metas.get("user", "")
        allowed, reason = tunnel.plugin_new_proxy(
            user, content.get("remote_port"), metas.get("secret", "")
        )
        if allowed:
            return JSONResponse(ALLOW)
        db.audit("frp.newproxy", actor_type="device", target=user or "-",
                 detail=f"rejected:{reason}")
        return reject(reason)

    # 其他算子（Ping/NewWorkConn 等）不拦，交给 frps 自身逻辑。
    return JSONResponse(ALLOW)


@router.get("/health")
async def health():
    return {"ok": True, "mode": config.frp_auth_mode(),
            "token_required": bool(config.get().frp_plugin_token)}