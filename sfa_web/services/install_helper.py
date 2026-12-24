"""Gate 18D：10 分钟一次性接入码（无 Cookie 侧载闭环）。

设计要点：
  - **不存明文**：数据库 `install_helper_tokens` 只存 `SHA256(规范化接入码)`，校验时现算现比；
  - **10 分钟有效期**（默认 600 秒），同用户生成新码自动作废此前未使用的旧码；
  - **闭环绑定**：`submit-udid` 成功后把 `request_id` 绑到接入码，之后的轮询与下载必须
    同时满足「码有效」且「request 归属该用户 / 绑定一致」；
  - 终态可重复下载（`consumed_at` 仅记录首次下载时间，不阻断过期前重下）。
"""
from __future__ import annotations

import secrets
from typing import Any

from .. import config, db, security

# 易读高熵：去掉易混淆的 0/O/1/I，32 字母表，12 位 → 60 bit 熵
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_GROUPS = 3
CODE_GROUP_LEN = 4
CODE_TTL_SECONDS = 600


def normalize_code(code: Any) -> str:
    """规范化：去空格 / 连字符 / 其它分隔，转大写，仅保留字母数字。"""
    text = str(code or "").strip().upper()
    return "".join(ch for ch in text if ch.isalnum())


def format_code(normalized: str) -> str:
    """把 12 位规范码排版成 `XXXX-XXXX-XXXX`。"""
    groups = [normalized[i:i + CODE_GROUP_LEN]
              for i in range(0, len(normalized), CODE_GROUP_LEN)]
    return "-".join(group for group in groups if group)


def code_hash(code: Any) -> str:
    return security.digest(normalize_code(code))


def generate_code() -> str:
    """生成 `XXXX-XXXX-XXXX` 形式的接入码（12 位，约 60 bit 熵）。"""
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_GROUPS * CODE_GROUP_LEN))
    return format_code(raw)


def _row_to_dict(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "request_id": int(row.get("request_id") or 0),
        "created_at": int(row.get("created_at") or 0),
        "expires_at": int(row.get("expires_at") or 0),
        "consumed_at": int(row.get("consumed_at") or 0),
        "last_used_at": int(row.get("last_used_at") or 0),
    }


def issue_token(user_id: int, *, ttl_seconds: int = CODE_TTL_SECONDS,
                now: int | None = None) -> dict[str, Any]:
    """为当前用户签发一个 10 分钟接入码，并作废该用户此前未使用的旧码。"""
    stamp = int(now if now is not None else db.now())
    ttl = int(ttl_seconds or CODE_TTL_SECONDS)
    code = generate_code()
    digest = code_hash(code)
    # 单用户新码自动作废旧未用码（已绑定 request 的码留给历史闭环，直到过期自然失效）
    db.ex(
        "DELETE FROM install_helper_tokens WHERE user_id = ? AND request_id = 0",
        (int(user_id),),
    )
    db.ex(
        "INSERT INTO install_helper_tokens(token_hash, user_id, request_id, created_at,"
        " expires_at, consumed_at, last_used_at) VALUES (?,?,0,?,?,0,0)",
        (digest, int(user_id), stamp, stamp + ttl),
    )
    return {
        "code": code,
        "expires_in": ttl,
        "expires_at": stamp + ttl,
        "api_base": config.get().public_url,
    }


def lookup(code: Any) -> dict[str, Any] | None:
    """按明文接入码查有效记录（哈希匹配，不落明文）。"""
    normalized = normalize_code(code)
    if not normalized:
        return None
    row = db.q1("SELECT * FROM install_helper_tokens WHERE token_hash = ?",
                (code_hash(normalized),))
    return _row_to_dict(row)


def verify(code: Any, *, now: int | None = None, touch: bool = True) -> tuple[dict[str, Any] | None, str]:
    """校验接入码，返回 (记录, 错误说明)。错误说明为空表示通过。

    过期记录直接拒绝（不删除，便于审计与排查）。
    """
    normalized = normalize_code(code)
    if not normalized:
        return None, "请输入接入码"
    row = db.q1("SELECT * FROM install_helper_tokens WHERE token_hash = ?",
                (code_hash(normalized),))
    record = _row_to_dict(row)
    if record is None:
        return None, "接入码无效，请在网页「连接向导」重新生成"
    stamp = int(now if now is not None else db.now())
    if stamp >= int(record["expires_at"]):
        return None, "接入码已过期（有效期 10 分钟），请在网页「连接向导」重新生成"
    if touch:
        db.ex("UPDATE install_helper_tokens SET last_used_at = ? WHERE id = ?",
              (stamp, int(record["id"])))
        record["last_used_at"] = stamp
    return record, ""


def bind_request(token_id: int, request_id: int, *, now: int | None = None) -> dict[str, Any] | None:
    """把签发请求绑定到接入码（同一码重复提交时沿用最新一次绑定）。"""
    stamp = int(now if now is not None else db.now())
    db.ex(
        "UPDATE install_helper_tokens SET request_id = ?, last_used_at = ? WHERE id = ?",
        (int(request_id), stamp, int(token_id)),
    )
    row = db.q1("SELECT * FROM install_helper_tokens WHERE id = ?", (int(token_id),))
    return _row_to_dict(row)


def mark_consumed(token_id: int, *, now: int | None = None) -> None:
    """记录首次下载时间（不阻断过期前的重复下载，便于下载中断后重试）。"""
    stamp = int(now if now is not None else db.now())
    db.ex(
        "UPDATE install_helper_tokens SET consumed_at = CASE WHEN consumed_at = 0 THEN ?"
        " ELSE consumed_at END WHERE id = ?",
        (stamp, int(token_id)),
    )


def owns_request(token: dict[str, Any], request_row: dict[str, Any]) -> bool:
    """越权校验：request 必须归属该码的 user；码已绑定 request 时必须完全一致。"""
    if int(request_row.get("user_id") or 0) != int(token.get("user_id") or 0):
        return False
    bound = int(token.get("request_id") or 0)
    return bound in (0, int(request_row.get("id") or 0))


def progress_text(status: str, message: str = "") -> str:
    """把服务端状态 + 内部 message 翻译成给用户看的中文阶段说明。"""
    text = str(status or "").strip().lower()
    note = str(message or "")
    if text in ("pending", "queued"):
        return "已登记 UDID，排队等待开始签发"
    if text == "signing":
        if "重签" in note:
            return "正在重签专属安装包"
        if "Profile" in note or "profile" in note:
            return "正在更新调试描述文件"
        if "设备" in note:
            return "正在向云端登记调试设备"
        return "正在云端自动签发"
    if text == "signed":
        return "签发完成，专属安装包已就绪"
    if text == "queued_manual":
        return "已转入管理员人工队列，请稍后在网页查看"
    if text == "failed":
        return "签发失败，请查看错误说明"
    return "正在处理"
