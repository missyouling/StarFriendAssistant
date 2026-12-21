"""邮箱验证码：签发、冷却、校验、作废。

安全约束
--------
- 只存摘要，不存明文。
- 同一邮箱同用途 60 秒冷却、每小时最多 5 次；错 5 次立即作废。
- 校验成功即删除该行，一次性使用。
"""
from __future__ import annotations

import secrets

from . import config, db, mailer, security

PURPOSES = {"register", "login", "change_email", "admin_reset"}
MAX_TRIES = 5
HOURLY_LIMIT = 5
DAILY_LIMIT = 10


class CodeError(Exception):
    """验证码相关的可展示错误。"""


def issue(email: str, purpose: str, *, ip: str = "") -> None:
    email = security.normalize_email(email)
    if purpose not in PURPOSES:
        raise CodeError("未知的验证码用途")
    if purpose == "register":
        from . import system_settings

        if not system_settings.registration_policy()["registration_enabled"]:
            raise CodeError("当前已关闭新用户注册")
    if not security.valid_email(email):
        raise CodeError("邮箱格式不正确")
    if not mailer.ready():
        raise CodeError("邮件服务未配置，暂时无法发送验证码")
    if not security.limiter.allow("code-ip", ip or "-", 20, 3600):
        raise CodeError("请求过于频繁，请稍后再试")

    cfg = config.get()
    if _fixed_code_for(email):
        # 测试邮箱不发信，避免干扰真实收件人；核销时按固定码放行
        db.ex(
            "INSERT INTO verify_codes(email, purpose, code_hash, expires_at, tries, created_at) "
            "VALUES (?,?,?,?,0,?) ON CONFLICT(email, purpose) DO UPDATE SET "
            "code_hash = excluded.code_hash, expires_at = excluded.expires_at, "
            "tries = 0, created_at = excluded.created_at",
            (email, purpose, security.digest(f"{purpose}:{_fixed_code_for(email)}"),
             db.now() + cfg.code_ttl, db.now()),
        )
        db.audit("code.issue", actor_type="email", target=email, ip=ip, detail=f"{purpose}:fixed")
        return

    existing = db.q1(
        "SELECT created_at FROM verify_codes WHERE email = ? AND purpose = ?", (email, purpose)
    )
    if existing and db.now() - existing["created_at"] < cfg.code_cooldown:
        wait = cfg.code_cooldown - (db.now() - existing["created_at"])
        raise CodeError(f"请 {max(1, wait)} 秒后再获取验证码")

    recent = db.q1(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'code.issue' AND target = ? "
        "AND created_at > ?",
        (email, db.now() - 3600),
    )
    if recent and recent["n"] >= HOURLY_LIMIT:
        raise CodeError("该邮箱一小时内获取次数过多，请稍后再试")

    daily = db.q1(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'code.issue' AND target = ? "
        "AND created_at > ?",
        (email, db.now() - 86400),
    )
    if daily and daily["n"] >= DAILY_LIMIT:
        raise CodeError("该邮箱今日获取次数已达上限，请明天再试")

    code = f"{secrets.randbelow(1_000_000):06d}"
    db.ex(
        "INSERT INTO verify_codes(email, purpose, code_hash, expires_at, tries, created_at) "
        "VALUES (?,?,?,?,0,?) ON CONFLICT(email, purpose) DO UPDATE SET "
        "code_hash = excluded.code_hash, expires_at = excluded.expires_at, "
        "tries = 0, created_at = excluded.created_at",
        (email, purpose, security.digest(f"{purpose}:{code}"), db.now() + cfg.code_ttl, db.now()),
    )
    db.audit("code.issue", actor_type="email", target=email, ip=ip, detail=purpose)
    mailer.send_code(email, code, purpose)


def _fixed_code_for(email: str) -> str:
    """开发/联调用的固定验证码。默认关闭：两个环境变量都为空时不生效。"""
    cfg = config.get()
    if not cfg.dev_fixed_code or not cfg.dev_fixed_code_emails:
        return ""
    return cfg.dev_fixed_code if email in cfg.dev_fixed_code_emails else ""


def verify(email: str, purpose: str, code: str) -> None:
    email = security.normalize_email(email)
    code = (code or "").strip()
    fixed = _fixed_code_for(email)
    if fixed and code == fixed:
        db.audit("code.verify", actor_type="email", target=email, detail=f"{purpose}:fixed")
        return
    row = db.q1("SELECT * FROM verify_codes WHERE email = ? AND purpose = ?", (email, purpose))
    if not row:
        raise CodeError("验证码不正确或已失效")
    if row["expires_at"] < db.now():
        db.ex("DELETE FROM verify_codes WHERE email = ? AND purpose = ?", (email, purpose))
        raise CodeError("验证码已过期，请重新获取")
    if row["tries"] >= MAX_TRIES:
        db.ex("DELETE FROM verify_codes WHERE email = ? AND purpose = ?", (email, purpose))
        raise CodeError("尝试次数过多，请重新获取验证码")
    if not security.matches(row["code_hash"], f"{purpose}:{code}"):
        db.ex(
            "UPDATE verify_codes SET tries = tries + 1 WHERE email = ? AND purpose = ?",
            (email, purpose),
        )
        raise CodeError("验证码不正确或已失效")
    db.ex("DELETE FROM verify_codes WHERE email = ? AND purpose = ?", (email, purpose))