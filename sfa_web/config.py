"""运行配置：全部来自环境变量，代码里不存在任何域名、IP、端口与密钥的硬编码。

设计意图
--------
1. 单实例、单进程。所有可调参数集中在这里，容器里只靠 `.env` 覆盖。
2. `configure()` 是唯一的写入口，测试用它把数据目录指到临时路径。
3. 缺失 `SFA_SECRET_KEY` 时生成一次性随机值，进程重启即失效 —— 宁可掉线也不留弱默认。
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field, replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TRUE_WORDS = {"1", "true", "yes", "on"}


def _str(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _int(key: str, default: int) -> int:
    try:
        return int(_str(key, str(default)))
    except ValueError:
        return default


def _bool(key: str, default: str = "0") -> bool:
    return _str(key, default).lower() in TRUE_WORDS


def _csv(key: str, default: str = "") -> tuple[str, ...]:
    return tuple(x.strip().lower() for x in _str(key, default).split(",") if x.strip())


@dataclass(frozen=True)
class Settings:
    # ---- 存储 ----
    data_dir: Path
    db_path: Path
    # ---- 会话 ----
    secret_key: str
    session_max_age: int
    cookie_secure: bool
    enforce_origin: bool
    public_url: str
    # ---- 隧道（frp）----
    frp_server: str
    frp_server_port: int
    frp_auth_mode: str  # plugin | legacy
    frp_global_token: str
    frp_plugin_token: str
    frp_port_start: int
    frp_port_end: int
    frp_probe_timeout: float
    # ---- 邮件 ----
    mail_mode: str  # smtp | console
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_pass: str
    smtp_from: str
    smtp_tls: str  # ssl | starttls | none
    # ---- 业务 ----
    admin_emails: tuple[str, ...] = field(default_factory=tuple)
    # Gate 13B：默认管理员账号（首次启动或数据库无管理员密码时初始化；数据库修改后优先于 .env）
    admin_email: str = ""
    admin_password: str = ""
    disclaimer_version: str = "v1.0"
    code_ttl: int = 600
    code_cooldown: int = 60
    ticket_ttl: int = 300
    # 并发任务硬上限：0 = 自动（由 Gate 7D 动态水位调度器决定，默认 4~20）
    max_tasks: int = 0
    # ---- 动态水位并发调度与唤醒微错峰（Gate 7D）----
    # min_parallel 下限；max_parallel=0 时按 CPU 核数自动计算 min(max(4, cpu*2), 20)
    min_parallel: int = 4
    max_parallel: int = 0
    # 唤醒时刻随机错峰窗口（秒）：0 可关闭（测试用）
    wake_jitter_seconds: float = 45.0
    app_name: str = "星空助手"
    hdc_bin: str = ""
    ocr_bin: str = ""
    hdc_port_base: int = 20000
    frp_tls_force: bool = False
    plugin_allow_any: bool = False
    allowed_origins: tuple[str, ...] = ()
    dev_fixed_code_emails: tuple[str, ...] = ()
    dev_fixed_code: str = ""
    # ---- 新手向导 / 备用接入 / AGC 自动签发（Gate 7C）----
    # frp 助手应用市场下载地址（可配置二维码内容）；留空时页面只展示文字指引
    frp_helper_url: str = ""
    # AGC Connect API（Provisioning）自动签发：全部来自环境变量，缺任一项即降级为人工队列
    agc_client_id: str = ""
    agc_client_secret: str = ""
    agc_app_id: str = ""
    agc_profile_id: str = ""
    agc_resign_cmd: str = ""
    # 可选覆盖 AGC 接口地址（代理/测试环境用），留空走华为官方地址
    agc_api_base: str = ""
    agc_token_url: str = ""
    # Gate 11A：通道 A 下载白名单（逗号分隔的 UDID；已签发或命中白名单才允许下载 .hap）
    udid_whitelist: tuple[str, ...] = field(default_factory=tuple)


_S: Settings | None = None


def _build() -> Settings:
    data_dir = Path(_str("SFA_DATA_DIR", str(REPO_ROOT / "sfa_web" / "var"))).expanduser()
    secret = _str("SFA_SECRET_KEY")
    return Settings(
        data_dir=data_dir,
        db_path=Path(_str("SFA_DB", str(data_dir / "sfa.db"))).expanduser(),
        secret_key=secret or secrets.token_urlsafe(48),
        session_max_age=_int("SFA_SESSION_MAX_AGE", 14 * 24 * 3600),
        cookie_secure=_bool("SFA_COOKIE_SECURE", "1"),
        enforce_origin=_bool("SFA_ENFORCE_ORIGIN", "1"),
        public_url=_str("SFA_PUBLIC_URL", "http://127.0.0.1:8100").rstrip("/"),
        frp_server=_str("SFA_FRP_SERVER"),
        frp_server_port=_int("SFA_FRP_SERVER_PORT", 7000),
        frp_auth_mode=_str("SFA_FRP_AUTH_MODE", "plugin").lower(),
        frp_global_token=_str("SFA_FRP_TOKEN"),
        frp_plugin_token=_str("SFA_FRP_PLUGIN_TOKEN"),
        frp_port_start=_int("SFA_FRP_PORT_START", 10002),
        frp_port_end=_int("SFA_FRP_PORT_END", 10100),
        frp_probe_timeout=float(_str("SFA_FRP_PROBE_TIMEOUT", "1.0") or 1.0),
        frp_tls_force=_bool("SFA_FRP_TLS_FORCE", "0"),
        plugin_allow_any=_bool("SFA_PLUGIN_ALLOW_ANY", "0"),
        allowed_origins=_csv("SFA_ALLOWED_ORIGINS"),
        dev_fixed_code_emails=_csv("SFA_DEV_FIXED_CODE_EMAILS"),
        dev_fixed_code=_str("SFA_DEV_FIXED_CODE"),
        mail_mode=_str("SFA_MAIL_MODE", "smtp").lower(),
        smtp_host=_str("SFA_SMTP_HOST"),
        smtp_port=_int("SFA_SMTP_PORT", 465),
        smtp_user=_str("SFA_SMTP_USER"),
        smtp_pass=_str("SFA_SMTP_PASS"),
        smtp_from=_str("SFA_SMTP_FROM"),
        smtp_tls=_str("SFA_SMTP_TLS", "ssl").lower(),
        admin_emails=_csv("SFA_ADMIN_EMAILS"),
        admin_email=_str("ADMIN_EMAIL", "").strip().lower(),
        admin_password=_str("ADMIN_PASSWORD", ""),
        disclaimer_version=_str("SFA_DISCLAIMER_VERSION", "v1.0"),
        code_ttl=_int("SFA_CODE_TTL", 600),
        code_cooldown=_int("SFA_CODE_COOLDOWN", 60),
        ticket_ttl=_int("SFA_TICKET_TTL", 300),
        max_tasks=_int("SFA_MAX_TASKS", 0),
        min_parallel=_int("SFA_MIN_PARALLEL", 4),
        max_parallel=_int("SFA_MAX_PARALLEL", 0),
        wake_jitter_seconds=float(_str("SFA_WAKE_JITTER_SECONDS", "45") or 45),
        app_name=_str("SFA_APP_NAME", "星空助手"),
        hdc_bin=_str("SFA_HDC", ""),
        ocr_bin=_str("SFA_OCR", ""),
        hdc_port_base=_int("SFA_HDC_PORT_BASE", 20000),
        frp_helper_url=_str("SFA_FRP_HELPER_URL", ""),
        agc_client_id=_str("AGC_CLIENT_ID", ""),
        agc_client_secret=_str("AGC_CLIENT_SECRET", ""),
        agc_app_id=_str("AGC_APP_ID", ""),
        agc_profile_id=_str("AGC_PROFILE_ID", ""),
        agc_resign_cmd=_str("AGC_RESIGN_CMD", ""),
        agc_api_base=_str("AGC_API_BASE", ""),
        agc_token_url=_str("AGC_TOKEN_URL", ""),
        udid_whitelist=_csv("SFA_UDID_WHITELIST"),
    )


def configure(**overrides: object) -> Settings:
    """重建全局配置；测试用关键字覆盖，例如 configure(db_path=tmp / 'x.db')。"""
    global _S
    base = _build()
    if overrides:
        base = replace(base, **overrides)
    base.data_dir.mkdir(parents=True, exist_ok=True)
    _S = base
    return base


def get() -> Settings:
    if _S is None:
        return configure()
    return _S


def frp_auth_mode() -> str:
    mode = get().frp_auth_mode
    return mode if mode in {"plugin", "legacy"} else "plugin"