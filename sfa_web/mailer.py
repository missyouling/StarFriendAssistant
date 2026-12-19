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


def _smtp_settings() -> dict:
    from . import system_settings

    return system_settings.smtp_settings()


def ready() -> bool:
    cfg = config.get()
    smtp = _smtp_settings()
    # Gate 9C：数据库显式配置并启用了 SMTP 时，以数据库配置为准（不再被 .env 的 console 模式屏蔽）
    if smtp.get("source") == "db":
        return bool(smtp.get("enabled") and smtp.get("host") and smtp.get("from_addr"))
    if cfg.mail_mode == "console":
        return True
    return bool(smtp.get("enabled") and smtp.get("host") and smtp.get("from_addr"))


def _console_log(email: str, subject: str, body: str) -> None:
    path = config.get().data_dir / "mail.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"---\nto: {email}\nsubject: {subject}\n\n{body}\n")
    print(f"[mail:console] to={email} subject={subject}\n{body}", file=sys.stderr, flush=True)


def _deliver(smtp: dict, email: str, subject: str, body: str) -> None:
    """按生效 SMTP 配置投递一封纯文本邮件。"""
    cfg = config.get()
    host = str(smtp.get("host") or "").strip()
    from_addr = str(smtp.get("from_addr") or "").strip()
    if not host or not from_addr:
        raise ValueError("SMTP 服务器与发件人尚未配置")
    port = int(smtp.get("port") or 465)
    # tls_mode: ssl（SMTPS，默认 465）/ starttls（明文连接后升级）/ none（仅本地中继）
    tls_mode = str(smtp.get("tls_mode") or ("ssl" if smtp.get("use_tls") else "none"))
    if tls_mode not in {"ssl", "starttls", "none"}:
        tls_mode = "ssl"
    username = str(smtp.get("username") or "")
    password = str(smtp.get("password") or "")

    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = Header(subject, "utf-8")
    message["From"] = formataddr((str(Header(cfg.app_name, "utf-8")), from_addr))
    message["To"] = email

    if tls_mode == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=15,
                              context=ssl.create_default_context()) as client:
            if username:
                client.login(username, password)
            client.sendmail(from_addr, [email], message.as_string())
        return
    with smtplib.SMTP(host, port, timeout=15) as client:
        if tls_mode == "starttls":
            client.starttls(context=ssl.create_default_context())
        if username:
            client.login(username, password)
        client.sendmail(from_addr, [email], message.as_string())


def send(email: str, subject: str, body: str) -> None:
    cfg = config.get()
    smtp = _smtp_settings()
    # Gate 9C：登录/注册验证码优先走数据库 system_settings 的 SMTP 配置；
    # 仅当数据库未显式配置 SMTP 且运行在 console 模式时，才写入 mail.log 本地验收。
    if smtp.get("source") != "db" and cfg.mail_mode != "smtp":
        _console_log(email, subject, body)
        return
    if not ready():
        raise RuntimeError("SMTP 未配置，无法发送邮件")
    _deliver(smtp, email, subject, body)


def send_test(email: str) -> None:
    """管理员「发送测试邮件」：按已保存的 SMTP 配置投递一封测试邮件。"""
    smtp = _smtp_settings()
    if not str(smtp.get("host") or "").strip() or not str(smtp.get("from_addr") or "").strip():
        raise ValueError("请先保存 SMTP 服务器与发件人")
    _deliver(
        smtp, email, f"{config.get().app_name} · SMTP 测试邮件",
        "这是一封来自星空助手控制台的 SMTP 连通性测试邮件，收到即代表邮件配置可用。",
    )


def send_code(email: str, code: str, purpose: str) -> None:
    title = "注册验证码" if purpose == "register" else "登录验证码"
    minutes = max(1, config.get().code_ttl // 60)
    cfg = config.get()
    disclaimer_url = (cfg.public_url or "").rstrip("/") + "/disclaimer"
    body = (
        f"你的{title}是 {code}，{minutes} 分钟内有效。\n\n"
        "风险提示：本服务涉及高权限远程控制，严禁在存放大额资金或敏感信息的主力机上运行，"
        "也严禁用于控制他人设备；自动化操作可能违反第三方应用规则，后果由使用者自行承担。\n"
        f"免责声明全文：{disclaimer_url}\n\n"
        "如果不是你本人操作，请忽略本邮件，不要把它转发给任何人。\n"
        f"{cfg.app_name}"
    )
    send(email, f"{cfg.app_name} · {title}", body)