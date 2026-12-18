"""客户端版本库与远程升级接口（Gate 7A）。

  GET  /api/v1/app/release/latest  Web 登录态与 App 设备令牌均可访问
  POST /api/v1/app/release/upload  仅管理员 Web 会话：流式写入 + sha256 + 体积校验
  POST /api/v1/app/upgrade/push    触发两段式 HDC 异步推送（Web 登录态与 App 设备令牌均可）
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

from .. import app_release, db, security, upgrade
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
    import json
    import time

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
        temp.replace(target)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    app_info = app_release._read_app_json5()
    code = int(kwargs.get("version_code") or 0) or int(app_info.get("versionCode") or 0)
    name = (str(kwargs.get("version_name") or "")
            or str(app_info.get("versionName") or "")).strip()
    meta = {
        "version_code": code,
        "version_name": name,
        "bundle_name": (str(kwargs.get("bundle") or "") or app_release.bundle_name()).strip(),
        "sha256": digest.hexdigest(),
        "size_bytes": size,
        "release_notes": str(kwargs.get("release_notes") or "")[:500],
        "updated_at": int(time.time()),
    }
    app_release.meta_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    return {"available": True, **meta}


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
