"""短链跳转：把「安卓 App 下载」做成不变二维码，换包只改数据库里的目标地址。

配置文件二维码不用短链——它必须逐用户、一次性，直接编码票据。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse

from .. import store

router = APIRouter()


@router.get("/d/app")
async def download_app():
    target = store.short_links()["app"]
    if not target:
        raise HTTPException(status_code=404, detail="下载地址尚未配置")
    return RedirectResponse(target, status_code=302)