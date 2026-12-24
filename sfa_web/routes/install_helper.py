"""Gate 18D：10 分钟接入码 + 无 Cookie 侧载闭环 API。

  POST /api/v1/install-helper/token                 登录态生成 10 分钟接入码
  POST /api/v1/install-helper/submit-udid           接入码鉴权提交 64 位 UDID，触发自动签发
  GET  /api/v1/install-helper/status/{request_id}   接入码鉴权查询签发进度
  GET  /api/v1/install-helper/download/{request_id} 接入码鉴权下载专属 .hap（带 X-File-SHA256）

安全要点：
  - 接入码只存 SHA256；提交 / 校验接口同时按「IP」与「接入码」限频防爆破；
  - `status` / `download` 必须满足「码有效 + request 归属该用户 + 码已绑定时必须一致」；
  - 自动签发失败仍降级 queued_manual（不 500），接入码接口只负责把它如实回报给脚本。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import agc_signing, app_release, channels, config, db, security, tunnel
from ..services import install_helper
from . import deps

router = APIRouter(prefix="/api/v1/install-helper")

HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SUBMIT_CODE_LIMIT = (12, 600)
SUBMIT_IP_LIMIT = (40, 600)
STATUS_LIMIT = (300, 600)
DOWNLOAD_LIMIT = (30, 600)


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, http_status: int = 400, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message, **extra}, status_code=http_status)


class TokenIn(BaseModel):
    model_config = ConfigDict(extra="ignore")


class SubmitIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = Field(default="", max_length=64)
    udid: str = Field(default="", max_length=128)
    device_name: str = Field(default="", max_length=64)


def _code_of(request: Request, query_code: str = "") -> str:
    """接入码可以放在 `X-Helper-Code` 头或 `?code=` 查询参数（头部优先）。"""
    header = request.headers.get("x-helper-code", "")
    return (header or query_code or "").strip()


def _throttled(request: Request, scope: str, account: str, limit: tuple[int, int]) -> bool:
    ip = security.client_ip(request)
    return security.throttle(scope, ip, account[:64], limit[0], limit[1])


def _request_row(request_id: int) -> dict[str, Any] | None:
    return db.q1("SELECT * FROM sign_requests WHERE id = ?", (int(request_id),))


def _udid800(udid: str) -> str:
    return str(udid or "")[:8]


def _hap_file(user_udid: str) -> dict[str, Any] | None:
    """定位可下载的 .hap 并给出文件名 / 大小 / SHA256（与版本库元数据一致）。"""
    hap = app_release.hap_path()
    if not hap.is_file():
        return None
    meta = app_release.latest_release()
    digest = str(meta.get("sha256") or "")
    size = int(meta.get("size_bytes") or 0)
    if hap.stat().st_size != size or not digest:
        digest = app_release.sha256_file(hap)
        size = hap.stat().st_size
    return {
        "path": hap,
        "filename": f"sfa-{_udid800(user_udid)}.hap",
        "sha256": digest,
        "size": size,
    }


def _public_status(status: str) -> str:
    """`queued` 对脚本暴露为 pending，其余保持既有语义。"""
    text = str(status or "").strip().lower()
    if text == "queued":
        return "pending"
    if text in ("pending", "signing", "signed", "queued_manual", "failed"):
        return text
    return text or "pending"


def _kick_queued(user_id: int, device_id: int, udid: str, *, attempts: int = 8,
                 interval: float = 3.0) -> None:
    """Gate 18D：并发签发排队时后台重试，避免轮询永远停在 queued。"""

    def worker() -> None:
        for _ in range(attempts):
            time.sleep(interval)
            try:
                result = agc_signing.submit(user_id, device_id, udid)
            except Exception:  # noqa: BLE001 - 后台重试失败交给下一次轮询/人工
                continue
            if str(result.get("status") or "") in ("signed", "queued_manual"):
                return

    threading.Thread(target=worker, name="sfa-helper-sign", daemon=True).start()


@router.post("/token")
async def create_token(request: Request):
    """登录态生成 10 分钟接入码（单用户新码自动作废旧未用码）。"""
    user = deps.require_user(request)
    if not _throttled(request, "helper-token", str(user["email"]), (30, 3600)):
        return fail("生成过于频繁，请稍后再试", 429)
    record = install_helper.issue_token(int(user["id"]))
    db.audit("install_helper.token", actor_type="user", actor_id=int(user["id"]),
             detail=f"ttl={record['expires_in']}s",
             ip=security.client_ip(request))
    return ok(code=record["code"], expires_in=record["expires_in"],
              api_base=record["api_base"])


@router.post("/submit-udid")
async def submit_udid(request: Request, body: SubmitIn):
    """接入码鉴权提交 64 位 UDID → 触发 AGC 自动签发（无需浏览器 Cookie）。"""
    code = install_helper.normalize_code(body.code)
    if not _throttled(request, "helper-submit-ip", "ip", SUBMIT_IP_LIMIT):
        return fail("请求过于频繁，请稍后再试", 429)
    if not _throttled(request, "helper-submit-code", code or "empty", SUBMIT_CODE_LIMIT):
        return fail("该接入码尝试过于频繁，请稍后再试", 429)
    token, error = install_helper.verify(body.code)
    if token is None:
        return fail(error, 401)
    udid = agc_signing.normalize_udid(body.udid)
    if not HEX64_RE.match(udid):
        return fail("UDID 必须是 64 位十六进制字符串", 400)
    user_id = int(token["user_id"])
    allowed = channels.allowed_channel_of(user_id)
    if allowed == "frp":
        return fail(channels.allowed_gate_message(allowed), 403)
    # 与网页端保持一致：每账号限 1 个 UDID、通道 A 名额上限、单通道互斥需网页确认
    existing_any = db.q1(
        "SELECT udid FROM sign_requests WHERE user_id = ? ORDER BY id ASC LIMIT 1",
        (user_id,))
    if existing_any and str(existing_any["udid"]) != udid:
        return fail("每个账号只能登记 1 个 UDID", 409)
    quota = channels.app_quota()
    existing_udid = db.q1("SELECT 1 FROM sign_requests WHERE udid = ?", (udid,))
    if existing_udid is None and quota["app_quota_used"] >= quota["app_quota_limit"]:
        return fail("通道 A 名额已满，请使用通道 B（frp助手）", 409)
    if channels.switch_required(user_id, channels.APP_CHANNEL):
        payload = channels.switch_payload(user_id, channels.APP_CHANNEL)
        return JSONResponse(
            {"ok": False, "need_confirm": True,
             "msg": "当前账号已绑定其它接入通道，请先到网页「连接向导」确认换绑后再运行本工具",
             **{k: v for k, v in payload.items() if k != "ok"}},
            status_code=409,
        )
    channels.set_channel(user_id, channels.APP_CHANNEL)
    device = tunnel.device_for(user_id)
    device_id = int((device or {}).get("id") or 0)
    try:
        result = agc_signing.submit(user_id, device_id, udid)
    except ValueError as exc:
        return fail(str(exc), 429 if "上限" in str(exc) else 400, error_code="sign_limit")
    install_helper.bind_request(int(token["id"]), int(result.get("request_id") or 0))
    db.audit("install_helper.submit", actor_type="user", actor_id=user_id,
             detail=f"status={result.get('status')} udid={udid[:8]}… "
                    f"device={str(body.device_name or '')[:24]}",
             ip=security.client_ip(request))
    if str(result.get("status") or "") == "queued":
        _kick_queued(user_id, device_id, udid)
    return ok(request_id=int(result.get("request_id") or 0),
              status=_public_status(str(result.get("status") or "")),
              message=str(result.get("message") or ""),
              idempotent=bool(result.get("idempotent")),
              udid=udid)


def _authorize_request(request: Request, request_id: int, *, scope: str,
                       limit: tuple[int, int]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
    """封装 status / download 共用的接入码 + 越权校验。"""
    code = _code_of(request, str(request.query_params.get("code") or ""))
    normalized = install_helper.normalize_code(code)
    if not _throttled(request, f"{scope}-ip", "ip", limit):
        return None, None, fail("请求过于频繁，请稍后再试", 429)
    if not _throttled(request, f"{scope}-code", normalized or "empty", limit):
        return None, None, fail("请求过于频繁，请稍后再试", 429)
    token, error = install_helper.verify(code)
    if token is None:
        return None, None, fail(error, 401)
    row = _request_row(request_id)
    if row is None:
        return None, None, fail("签发请求不存在", 404)
    if not install_helper.owns_request(token, row):
        return None, None, fail("无权访问该签发请求", 403)
    return token, row, None


@router.get("/status/{request_id}")
async def helper_status(request: Request, request_id: int):
    """接入码鉴权查询签发进度（脚本每 3 秒轮询）。"""
    _token, row, failure = _authorize_request(
        request, request_id, scope="helper-status", limit=STATUS_LIMIT)
    if failure is not None:
        return failure
    status = _public_status(str(row.get("status") or ""))
    message = str(row.get("message") or "")
    payload: dict[str, Any] = {
        "request_id": int(row["id"]),
        "status": status,
        "progress_text": install_helper.progress_text(status, message),
        "message": message,
    }
    if status == "signed":
        hap = _hap_file(str(row.get("udid") or ""))
        if hap is not None:
            payload.update(filename=hap["filename"], sha256=hap["sha256"], size=hap["size"])
    return ok(**payload)


@router.get("/download/{request_id}")
async def helper_download(request: Request, request_id: int):
    """接入码鉴权下载专属 .hap（带 X-File-SHA256 响应头），下载后记录 consumed_at。"""
    token, row, failure = _authorize_request(
        request, request_id, scope="helper-download", limit=DOWNLOAD_LIMIT)
    if failure is not None:
        return failure
    status = _public_status(str(row.get("status") or ""))
    if status != "signed":
        return fail("安装包尚未就绪，请等待云端自动签发完成", 409, status=status)
    hap = _hap_file(str(row.get("udid") or ""))
    if hap is None:
        return fail("服务端还没有可下载的安装包", 404)
    install_helper.mark_consumed(int(token["id"]))
    db.audit("install_helper.download", actor_type="user", actor_id=int(token["user_id"]),
             detail=f"request={int(row['id'])} {hap['size']}B",
             ip=security.client_ip(request))
    return FileResponse(
        path=str(hap["path"]),
        media_type="application/octet-stream",
        filename=hap["filename"],
        headers={
            "Cache-Control": "no-store",
            "X-File-SHA256": hap["sha256"],
        },
    )


def issue_for_download(request: Request, event: str) -> tuple[str, str]:
    """Gate 19A：登录态下载安装器/工具包时即时签发 10 分钟接入码；未登录返回空串。"""
    user = deps.current_user(request)
    api_base = str(getattr(config.get(), "public_url", "") or request.base_url).rstrip("/")
    if user is None:
        return "", api_base
    record = install_helper.issue_token(int(user["id"]))
    db.audit(event, actor_type="user", actor_id=int(user["id"]),
             detail=f"ttl={record['expires_in']}s", ip=security.client_ip(request))
    return str(record["code"]), api_base


def helper_zip_payload(request: Request) -> tuple[str, str]:
    """登录态下载工具包时即时签发接入码；未登录返回空串（脚本改用手动粘贴）。"""
    return issue_for_download(request, "install_helper.zip_token")
