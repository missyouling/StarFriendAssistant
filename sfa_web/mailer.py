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
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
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


def _deliver(smtp: dict, email: str, subject: str, body: str, html: str = "",
             inline_images: list[tuple[str, bytes, str]] | None = None) -> None:
    """按生效 SMTP 配置投递一封邮件。

    - html 为空：纯文本；
    - html 非空：multipart/alternative（纯文本 fallback + HTML）；
    - Gate 13A：inline_images 非空（[(cid, bytes, subtype), ...]）时外层改 multipart/related，
      HTML 内用 `<img src="cid:xxx">` 内联图片（异常截图等）。
    """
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

    if html and inline_images:
        # Gate 13A：multipart/related 外层承载 CID 内联图片
        message = MIMEMultipart("related")
        alternative = MIMEMultipart("alternative")
        alternative.attach(MIMEText(body, "plain", "utf-8"))
        alternative.attach(MIMEText(html, "html", "utf-8"))
        message.attach(alternative)
        for cid, data, subtype in inline_images:
            if not data:
                continue
            image = MIMEImage(data, _subtype=(subtype or "jpeg"))
            image.add_header("Content-ID", f"<{cid}>")
            image.add_header("Content-Disposition", "inline", filename=f"{cid}.jpg")
            message.attach(image)
    elif html:
        # multipart/alternative：客户端不支持 HTML 时回落到纯文本 fallback
        message = MIMEMultipart("alternative")
        message.attach(MIMEText(body, "plain", "utf-8"))
        message.attach(MIMEText(html, "html", "utf-8"))
    else:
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


def send(email: str, subject: str, body: str, html: str = "",
         inline_images: list[tuple[str, bytes, str]] | None = None) -> None:
    cfg = config.get()
    smtp = _smtp_settings()
    # Gate 9C：登录/注册验证码优先走数据库 system_settings 的 SMTP 配置；
    # 仅当数据库未显式配置 SMTP 且运行在 console 模式时，才写入 mail.log 本地验收。
    if smtp.get("source") != "db" and cfg.mail_mode != "smtp":
        _console_log(email, subject, body)
        return
    if not ready():
        raise RuntimeError("SMTP 未配置，无法发送邮件")
    if html:
        # 兼容旧测试/调用方 monkeypatch 的 _deliver（4/5 参）：TypeError 时逐级降级
        try:
            _deliver(smtp, email, subject, body, html=html, inline_images=inline_images)
        except TypeError as exc:
            message = str(exc)
            if "inline_images" not in message:
                if "html" in message:
                    _deliver(smtp, email, subject, body)
                else:
                    raise
                return
            try:
                _deliver(smtp, email, subject, body, html=html)
            except TypeError as exc2:
                if "html" not in str(exc2):
                    raise
                _deliver(smtp, email, subject, body)
    else:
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


RISK_NOTICE = (
    "本服务涉及高权限远程控制，严禁在存放大额资金或敏感信息的主力机上运行，"
    "也严禁用于控制他人设备；自动化操作可能违反第三方应用规则，后果由使用者自行承担。"
)

# 两套场景模板：注册（活泼开心游戏风）/ 登录（轻松快捷风）
_MAIL_SCENES: dict[str, dict[str, str]] = {
    "register": {
        "title": "注册验证码",
        "badge": "🌻 欢迎加入星空花园",
        "headline": "欢迎加入星空花园！",
        "lead": "你的星空通行证已准备就绪，快把下面这枚验证码填进注册页，开启你的种植小天地～",
        "code_label": "你的注册验证码",
        "closing": "愿你种下的每一颗星星，都在夜里开出花来。",
    },
    "login": {
        "title": "登录验证码",
        "badge": "✨ 欢迎回到星空花园",
        "headline": "欢迎回到星空花园",
        "lead": "老园丁回来啦～ 输入下面这枚验证码，马上回到你的小花园。",
        "code_label": "你的登录验证码",
        "closing": "花园里的作物都在等你，回来就好。",
    },
}


def render_code_html(code: str, purpose: str, minutes: int, disclaimer_url: str,
                     app_name: str) -> str:
    """Gate 11B：活泼醒目的 HTML 验证码邮件（内联样式，兼容主流邮箱客户端）。"""
    scene = _MAIL_SCENES.get(purpose, _MAIL_SCENES["login"])
    safe_code = "".join(ch for ch in str(code) if ch.isdigit()) or str(code)
    safe_name = str(app_name).replace("<", "&lt;").replace(">", "&gt;")
    safe_url = str(disclaimer_url).replace('"', "&quot;")
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<title>{scene["title"]}</title></head>'
        '<body style="margin:0;padding:24px 12px;background:#070B18;'
        'font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',\'Microsoft YaHei\',sans-serif;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">'
        '<tr><td align="center">'
        '<table role="presentation" width="520" cellspacing="0" cellpadding="0" border="0" '
        'style="max-width:520px;width:100%;background:#101828;border-radius:18px;'
        'border:1px solid rgba(91,141,239,.35);overflow:hidden;">'
        # 顶部渐变横幅
        '<tr><td style="padding:28px 28px 18px;background:linear-gradient(135deg,#1B3A6B 0%,#5B8DEF 100%);">'
        f'<div style="font-size:13px;letter-spacing:.06em;color:#EAF3FF;opacity:.92;">{scene["badge"]}</div>'
        f'<div style="margin-top:8px;font-size:24px;font-weight:700;color:#FFFFFF;">{scene["headline"]}</div>'
        '</td></tr>'
        # 正文
        '<tr><td style="padding:26px 28px 8px;">'
        f'<p style="margin:0 0 18px;font-size:14px;line-height:1.75;color:#C4D6F2;">{scene["lead"]}</p>'
        # 验证码卡片
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" '
        'style="margin:0 0 20px;"><tr><td align="center" '
        'style="padding:20px 12px;background:#070B18;border-radius:14px;'
        'border:2px dashed #5B8DEF;">'
        f'<div style="font-size:12px;letter-spacing:.08em;color:#8CC3FF;margin-bottom:8px;">{scene["code_label"]}</div>'
        f'<div style="font-family:\'SF Mono\',\'Cascadia Mono\',Consolas,\'Courier New\',monospace;'
        f'font-size:40px;font-weight:800;letter-spacing:.22em;color:#F5C46A;'
        f'padding-left:.22em;">{safe_code}</div>'
        f'<div style="margin-top:10px;font-size:12px;color:#9AA8C2;">{minutes} 分钟内有效 · 仅限本次使用</div>'
        '</td></tr></table>'
        f'<p style="margin:0 0 20px;font-size:13px;line-height:1.7;color:#9AA8C2;">{scene["closing"]}</p>'
        '</td></tr>'
        # 风险提示
        '<tr><td style="padding:0 28px 22px;">'
        '<div style="padding:12px 14px;border-radius:10px;background:rgba(245,185,66,.10);'
        'border-left:3px solid #F5B942;font-size:12px;line-height:1.7;color:#C4D6F2;">'
        f'<b style="color:#F5B942;">风险提示：</b>{RISK_NOTICE}'
        f'<br><a href="{safe_url}" style="color:#8CC3FF;">查看完整免责声明</a>'
        '</div></td></tr>'
        # 页脚
        '<tr><td style="padding:16px 28px 24px;border-top:1px solid rgba(255,255,255,.08);'
        'font-size:12px;line-height:1.7;color:#63708C;">'
        '如果不是你本人操作，请忽略本邮件，不要把它转发给任何人。<br>'
        f'{safe_name} · 星空花园'
        '</td></tr>'
        '</table></td></tr></table></body></html>'
    )


def render_code_text(code: str, purpose: str, minutes: int, disclaimer_url: str,
                     app_name: str) -> str:
    """纯文本 fallback（与 HTML 同一套场景文案）。"""
    scene = _MAIL_SCENES.get(purpose, _MAIL_SCENES["login"])
    return (
        f"{scene['headline']}\n\n"
        f"{scene['lead']}\n\n"
        f"{scene['code_label']}：{code}\n"
        f"（{minutes} 分钟内有效，仅限本次使用）\n\n"
        f"{scene['closing']}\n\n"
        f"风险提示：{RISK_NOTICE}\n"
        f"免责声明全文：{disclaimer_url}\n\n"
        "如果不是你本人操作，请忽略本邮件，不要把它转发给任何人。\n"
        f"{app_name}"
    )


def send_code(email: str, code: str, purpose: str) -> None:
    scene = _MAIL_SCENES.get(purpose, _MAIL_SCENES["login"])
    title = scene["title"]
    minutes = max(1, config.get().code_ttl // 60)
    cfg = config.get()
    disclaimer_url = (cfg.public_url or "").rstrip("/") + "/disclaimer"
    body = render_code_text(code, purpose, minutes, disclaimer_url, cfg.app_name)
    html = render_code_html(code, purpose, minutes, disclaimer_url, cfg.app_name)
    send(email, f"{cfg.app_name} · {title}", body, html=html)