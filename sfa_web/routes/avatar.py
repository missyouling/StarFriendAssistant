"""Gate 14E：本地确定性扁平卡通 SVG 头像只读端点。

  GET /api/v1/avatar/{seed}.svg   返回 image/svg+xml（public, max-age=86400）

- 100% 本地 SHA-256 派生，零外部头像 API / CDN，严格遵守零外链 CSP；
- seed 严格白名单校验（[A-Za-z0-9_-]{1,64}），非法直接 400 拒绝，防 XSS / 属性注入；
- 公开可访问（不含任何隐私），浏览器与 CDN 可长期缓存。
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from .. import avatar

router = APIRouter()

_CACHE_HEADERS = {
    "Cache-Control": "public, max-age=86400",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
}


@router.get("/api/v1/avatar/{seed}.svg")
async def avatar_svg(seed: str):
    if not avatar.is_valid_seed(seed):
        return JSONResponse({"ok": False, "msg": "头像标识不合法"}, status_code=400)
    try:
        svg = avatar.render_svg(seed)
    except ValueError:
        return JSONResponse({"ok": False, "msg": "头像标识不合法"}, status_code=400)
    return Response(content=svg, media_type="image/svg+xml; charset=utf-8",
                    headers=dict(_CACHE_HEADERS))
