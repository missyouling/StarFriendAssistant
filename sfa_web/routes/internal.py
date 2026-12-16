"""内部私有下载：给 CI 拉取 Command Line Tools 这类大文件。

为什么单独做一个路由而不是放静态目录：
1. 文件在 /srv/sfa/private 下，不在容器的 /data 卷里，避免被静态路由意外暴露；
2. 只认 Bearer Token，无 Token 或错误 Token 一律 404（不返回 401，避免探测出端点存在）；
3. 走 FileResponse 流式返回，不占内存。
"""
from __future__ import annotations

import hmac

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from .. import config

router = APIRouter(prefix="/internal")

CLI_NAME = "commandline-tools.zip"


def _private_dir():
    # 显式配置，不用 data_dir 推算：容器里 SFA_DATA_DIR=/data，
    # 推算出来的 /private 与实际挂载点 /srv/sfa/private 不一致（已踩过）。
    return config.get().private_dir


def _token_ok(request: Request) -> bool:
    expected = config.get().internal_token
    if not expected:
        return False
    supplied = request.headers.get("authorization") or ""
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:]
    return hmac.compare_digest(expected, supplied.strip())


@router.api_route("/ohos-cli.zip", methods=["GET", "HEAD"])
async def ohos_cli(request: Request):
    if not _token_ok(request):
        # 统一 404：不泄露"该端点存在但鉴权失败"
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    path = _private_dir() / CLI_NAME
    if not path.is_file():
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return FileResponse(path, media_type="application/zip", filename=CLI_NAME)
