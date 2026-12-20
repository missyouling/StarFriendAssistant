"""客户端版本库与远程升级接口（Gate 7A / 7D）。

  GET  /api/v1/app/release/latest  Web 登录态与 App 设备令牌均可访问
  POST /api/v1/app/release/upload  仅管理员 Web 会话：流式写入 + sha256 + 体积校验
  POST /api/v1/app/release/pull    仅管理员：HTTPS 直链秒拉（GitHub Release）+ 校验登记
  POST /api/v1/app/upgrade/push    触发两段式 HDC 异步推送（Web 登录态与 App 设备令牌均可）
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from .. import agc_signing, app_release, db, security, upgrade
from . import deps

router = APIRouter(prefix="/api/v1")


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message}, status_code=status)


@router.get("/app/release/latest")
async def release_latest(request: Request):
    """最新安装包元数据：Web 登录态或设备令牌均可读。"""
    deps.actor_user(request)
    return ok(release=app_release.latest_release(), bundle_name=app_release.bundle_name())


@router.get("/app/release/download")
async def release_download(request: Request):
    """Gate 10A：登录态直接下载版本库最新已签名 HAP（向导 A2 一键侧载用）。

    文件名为 xingkong-assistant-v<version_name>.hap；未登录 401，无包 404。
    """
    user = deps.actor_user(request)
    # Gate 11A：通道 A 状态机门禁 —— 未提交 UDID / 未签发 / 等待管理员签发一律禁止下载，
    # 避免新用户下载到装不上的历史包。
    ready, state, reason = agc_signing.download_ready(int(user["id"]))
    if not ready:
        return JSONResponse(
            {"ok": False, "msg": reason, "udid_state": state}, status_code=409)
    meta = app_release.latest_release()
    hap = app_release.hap_path()
    if not meta.get("available") or not hap.is_file():
        return fail("服务端还没有可下载的安装包", 404)
    version = str(meta.get("version_name") or meta.get("version_code") or "latest")
    safe = "".join(ch for ch in version if ch.isalnum() or ch in "._-") or "latest"
    filename = f"xingkong-assistant-v{safe}.hap"
    db.audit("release.download", actor_type="user", actor_id=deps.actor_user(request)["id"],
             detail=f"v{version} {meta.get('size_bytes', 0)}B",
             ip=security.client_ip(request))
    return FileResponse(
        path=str(hap),
        media_type="application/octet-stream",
        filename=filename,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/app/release/upload")
async def release_upload(
    request: Request,
    file: UploadFile = File(...),
    version_code: int = Form(0),
    version_name: str = Form(""),
    release_notes: str = Form(""),
    bundle_name: str = Form(""),
):
    """管理员上传新包：流式写盘 + 自动算 sha256/size，校验后缀与体积上限。"""
    deps.require_admin(request)
    filename = file.filename or ""

    async def chunks():
        while True:
            piece = await file.read(1024 * 1024)
            if not piece:
                break
            yield piece

    try:
        meta = await _save_stream(filename, chunks(), version_code=version_code,
                                  version_name=version_name,
                                  release_notes=release_notes, bundle=bundle_name)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("release.upload", actor_type="user", actor_id=deps.require_admin(request)["id"],
             detail=f"v{meta.get('version_name', '')}({meta.get('version_code', 0)}) "
                    f"{meta.get('size_bytes', 0)}B",
             ip=security.client_ip(request))
    return ok(release=meta)


async def _save_stream(filename: str, chunks, **kwargs) -> dict[str, Any]:
    """把异步分块转成同步生成器交给 app_release.save_release_stream。

    体积上限在写盘过程中实时检查，超限立刻中止并清理临时文件。
    """
    import hashlib

    if not filename.lower().endswith(".hap"):
        raise ValueError("只接受 .hap 安装包")
    target = app_release.hap_path()
    temp = target.with_suffix(".tmp")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(temp, "wb") as handle:
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > app_release.MAX_HAP_BYTES:
                    raise ValueError("安装包超过体积上限")
                digest.update(chunk)
                handle.write(chunk)
        if size == 0:
            raise ValueError("安装包为空")
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    # 交给版本库统一收口：旧 latest 滚动为 prev、写 release.json、清理多余旧包（Gate 7D）
    return app_release.commit_release_file(
        temp, digest=digest.hexdigest(), size=size,
        version_code=int(kwargs.get("version_code") or 0) or None,
        version_name=str(kwargs.get("version_name") or ""),
        release_notes=str(kwargs.get("release_notes") or ""),
        bundle=str(kwargs.get("bundle") or ""),
    )


class ReleasePullIn(BaseModel):
    """HTTPS 直链秒拉请求（Gate 7D）：GitHub Releases 资产 URL + 可选预期 sha256。"""
    url: str = Field(default="", max_length=2048)
    sha256: str = Field(default="", max_length=64)
    version_code: int = Field(default=0, ge=0, le=10**9)
    version_name: str = Field(default="", max_length=32)
    release_notes: str = Field(default="", max_length=500)


@router.post("/app/release/pull")
async def release_pull(request: Request, body: ReleasePullIn):
    """管理员直链秒拉：VPS 机房流式下载 → 校验 .hap/大小/sha256 → 原子登记 latest+prev。"""
    admin = deps.require_admin(request)
    try:
        meta = await asyncio.to_thread(
            app_release.pull_release,
            url=body.url, sha256=body.sha256,
            version_code=body.version_code or None,
            version_name=body.version_name,
            release_notes=body.release_notes,
        )
    except ValueError as exc:
        return fail(str(exc), 400)
    except Exception as exc:  # noqa: BLE001 - 网络/证书/超时都转成可读错误
        return fail(f"直链拉取失败：{type(exc).__name__}: {exc}", 502)
    db.audit("release.pull", actor_type="user", actor_id=admin["id"],
             detail=f"v{meta.get('version_name', '')}({meta.get('version_code', 0)}) "
                    f"{meta.get('size_bytes', 0)}B",
             ip=security.client_ip(request))
    return ok(release=meta)


@router.post("/app/upgrade/push")
async def upgrade_push(request: Request):
    """触发两段式异步 HDC 推送升级。

    前置门控（隧道在线 / 无执行中动作 / 本地包 sha256 与 release.json 一致）不满足时
    返回 409 与可读中文提示；满足则立刻返回 pushing 状态，后台线程执行传包与安装。
    """
    user = deps.actor_user(request)
    tasks = request.app.state.tasks
    task = tasks.status(user["id"])
    session = tasks.get(user["id"])
    aux = session if session is not None else tasks.aux_logger(user["id"])

    def logger(text: str) -> None:
        # 有任务会话写任务日志；无任务时写系统日志通道，保证 /app/logs 实时可见全过程。
        aux.log(text)
        db.audit("upgrade.log", actor_type="user", actor_id=user["id"], detail=text[:200])

    try:
        state = upgrade.start_upgrade_async(
            user_id=user["id"], task=task, logger=logger)
    except upgrade.UpgradeError as exc:
        return fail(str(exc), exc.status)
    db.audit("app.upgrade.push", actor_type="user", actor_id=user["id"],
             detail=state.get("status", ""), ip=security.client_ip(request))
    return ok(upgrade=state)
