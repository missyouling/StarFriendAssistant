"""邮件发送：只做一件事 —— 把验证码投递出去。

两种模式
--------
- `smtp`：生产模式，走 STARTTLS 或 SSL。
- `console`：本地验收模式，验证码写到 `<data_dir>/mail.log` 并打到 stderr，便于 curl 脚本自动取码。
"""
from __future__ import annotations

import smtplib
import ssl
import sys
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

from . import config


def ready() -> bool:
    cfg = config.get()
    if cfg.mail_mode == "console":
        return True
    return bool(cfg.smtp_host and cfg.smtp_from)


def _console_log(email: str, subject: str, body: str) -> None:
    path = config.get().data_dir / "mail.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"---\nto: {email}\nsubject: {subject}\n\n{body}\n")
    print(f"[mail:console] to={email} subject={subject}\n{body}", file=sys.stderr, flush=True)


def send(email: str, subject: str, body: str) -> None:
    cfg = config.get()
    if cfg.mail_mode != "smtp":
        _console_log(email, subject, body)
        return
    if not ready():
        raise RuntimeError("SMTP 未配置，无法发送邮件")

    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = Header(subject, "utf-8")
    message["From"] = formataddr((str(Header(cfg.app_name, "utf-8")), cfg.smtp_from))
    message["To"] = email

    if cfg.smtp_tls == "none":
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as client:
            if cfg.smtp_user:
                client.login(cfg.smtp_user, cfg.smtp_pass)
            client.sendmail(cfg.smtp_from, [email], message.as_string())
        return

    if cfg.smtp_tls == "starttls":
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as client:
            client.starttls(context=ssl.create_default_context())
            if cfg.smtp_user:
                client.login(cfg.smtp_user, cfg.smtp_pass)
            client.sendmail(cfg.smtp_from, [email], message.as_string())
        return

    with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=15,
                          context=ssl.create_default_context()) as client:
        if cfg.smtp_user:
            client.login(cfg.smtp_user, cfg.smtp_pass)
        client.sendmail(cfg.smtp_from, [email], message.as_string())


def send_code(email: str, code: str, purpose: str) -> None:
    title = "注册验证码" if purpose == "register" else "登录验证码"
    minutes = max(1, config.get().code_ttl // 60)
    body = (
        f"你的{title}是 {code}，{minutes} 分钟内有效。\n\n"
        "如果不是你本人操作，请忽略本邮件，不要把它转发给任何人。\n"
        f"{config.get().app_name}"
    )
    send(email, f"{config.get().app_name} · {title}", body)