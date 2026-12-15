"""短链跳转：优先本地卷直供 APK，其次回落到外部 URL。

为什么优先本地：手机在国内容易连不上 GitHub Release；
APK 由部署脚本放到 /data/app/sfa-client-debug.apk 后，同一个二维码即可高速下载。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from .. import config, store

router = APIRouter()

APK_NAME = "sfa-client-debug.apk"
APK_TYPE = "application/vnd.android.package-archive"


def apk_path():
    return config.get().data_dir / "app" / APK_NAME


def apk_info() -> dict:
    path = apk_path()
    if path.is_file() and path.stat().st_size > 0:
        return {"ready": True, "size": path.stat().st_size, "name": APK_NAME}
    return {"ready": False, "size": 0, "name": APK_NAME}


@router.api_route("/d/app", methods=["GET", "HEAD"])
async def download_app(request: Request = None):
    if apk_info()["ready"]:
        # 同时支持 GET 与 HEAD：验收与客户端探测都常用 HEAD
        return FileResponse(apk_path(), media_type=APK_TYPE, filename=APK_NAME)
    target = store.short_links()["app"]
    if not target:
        raise HTTPException(status_code=404, detail="下载地址尚未配置")
    return RedirectResponse(target, status_code=302)
