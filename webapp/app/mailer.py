"""邮件：管理员配置 SMTP，注册验证码与推送都走这里。

地址、账号存 app_settings（smtp_*），授权码只从服务端环境变量读（systemd EnvironmentFile），
改完立即生效，不需要重启进程。
"""
from __future__ import annotations

import os
import smtplib
import ssl
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

FIELDS = ("smtp_host", "smtp_port", "smtp_user", "smtp_pass", "smtp_from", "smtp_tls")
ENV_PASS = "SFA_SMTP_PASS"
DEFAULTS = {
    "smtp_host": "",
    "smtp_port": "465",
    "smtp_user": "",
    "smtp_pass": "",
    "smtp_from": "",
    # ssl=465、starttls=587、none=明文（只在内网测试用）
    "smtp_tls": "ssl",
}


def _env_pass() -> str:
    return os.environ.get(ENV_PASS, "").strip()


def settings(with_secret: bool = False) -> dict:
    from . import db

    rows = {r["key"]: r["value"] for r in db.q("SELECT key, value FROM app_settings WHERE key LIKE 'smtp_%'")}
    data = dict(DEFAULTS)
    data.update({k: v for k, v in rows.items() if k in FIELDS})
    env_pass = _env_pass()
    if env_pass:
        data["smtp_pass"] = env_pass
        data["smtp_pass_set"] = "1"
        data["smtp_pass_from_env"] = "1"
    if not with_secret and data["smtp_pass"]:
        data["smtp_pass"] = "••••••"
        data["smtp_pass_set"] = "1"
    return data


def save(patch: dict) -> dict:
    from . import db

    for key, value in patch.items():
        if key not in FIELDS:
            continue
        value = str(value or "").strip()
        if key == "smtp_pass":
            # 环境变量优先；留空或只剩掩码都不改密码。
            if _env_pass() or not value or value == "••••••":
                continue
        db.ex(
            "INSERT INTO app_settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    return settings()


def configured() -> bool:
    cfg = settings(with_secret=True)
    return bool(cfg["smtp_host"] and cfg["smtp_user"] and cfg["smtp_pass"])


def _server(cfg: dict):
    port = int(cfg.get("smtp_port") or 465)
    mode = (cfg.get("smtp_tls") or "ssl").lower()
    if mode == "none":
        srv = smtplib.SMTP(cfg["smtp_host"], port, timeout=12)
    elif mode == "starttls":
        srv = smtplib.SMTP(cfg["smtp_host"], port, timeout=12)
        srv.starttls(context=ssl.create_default_context())
    else:
        srv = smtplib.SMTP_SSL(cfg["smtp_host"], port, timeout=12,
                               context=ssl.create_default_context())
    srv.login(cfg["smtp_user"], cfg["smtp_pass"])
    return srv


def send(to: str, subject: str, text: str) -> tuple[bool, str]:
    """发一封纯文本邮件，返回 (ok, 说明)，不抛异常。"""
    cfg = settings(with_secret=True)
    if not configured():
        return False, "管理员还没有配置 SMTP"
    to = (to or "").strip()
    if "@" not in to:
        return False, "收件邮箱不正确"
    sender = cfg.get("smtp_from") or cfg["smtp_user"]
    msg = MIMEText(text, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("星友助手", "utf-8")), sender))
    msg["To"] = to
    try:
        with _server(cfg) as srv:
            srv.sendmail(sender, [to], msg.as_string())
        return True, "已发送"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:180]


def send_code(to: str, code: str) -> tuple[bool, str]:
    return send(
        to,
        f"星友助手 · 注册验证码 {code}",
        f"你的注册验证码是 {code}，10 分钟内有效。\n\n如果不是你本人在注册，忽略这封邮件即可。",
    )
