"""Gate 17A：`.env` 运行配置可视化与安全护栏（A / B / C 三类注册表）。

设计约束
--------
1. **白名单注册表**：只有 `REGISTRY` 里声明的键才可写；未注册键一律 400 拒绝，杜绝任意键注入；
2. **三档生效语义**：
   - `hot`      写 `.env` 后立即 `os.environ` 同步并重建 `config`（消费方均按 `config.get()` 取值）；
   - `external` 还需同步宿主机 `frps.toml`（端口池 / 服务端地址 / TLS），返回待同步片段与提示；
   - `readonly` B 类基线：仅展示（路径 / 端口 / 密钥指纹 / 安全姿态 / 运维开关），不提供写入；
3. **FRP 端口池双向校验**：范围合法、不含 `bindPort`、不排除任何活跃设备已占用端口（冲突 409）、
   并与 `frps.toml` 的 `allowPorts` 比对给出待同步片段；
4. **写入安全**：临时文件 + `os.replace` 原子替换、保留 0600 权限、最近 5 份快照；绝不自动重启容器；
5. **审计**：只记录键名，永不记录值；密钥类只回显掩码。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from .. import config, db, system_settings

ROOT = Path(__file__).resolve().parents[2]
BACKUP_KEEP = 5
APPLY_HOT = "hot"
APPLY_EXTERNAL = "external"
APPLY_READONLY = "readonly"
_TRUE = {"1", "true", "yes", "on"}
_DEFAULT_FRPS_TOML = "/etc/frp/frps.toml"


class RuntimeEnvError(ValueError):
    """运行配置校验失败（携带 HTTP 状态码与字段级明细）。"""

    def __init__(self, message: str, status: int = 400, *, conflicts: list[int] | None = None,
                 errors: list[dict[str, str]] | None = None):
        super().__init__(message)
        self.status = int(status)
        self.conflicts = list(conflicts or [])
        self.errors = list(errors or [])


# ---------------------------------------------------------------- 注册表

def _spec(key: str, group: str, label: str, default: str, *, kind: str = "str",
          apply: str = APPLY_HOT, editable: bool = True, secret: bool = False,
          danger: bool = False, hint: str = "", **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "key": key, "group": group, "label": label, "default": default, "type": kind,
        "apply": apply, "editable": bool(editable and apply != APPLY_READONLY),
        "secret": bool(secret), "danger": bool(danger), "hint": hint,
    }
    item.update(extra)
    return item


EDITABLE: list[dict[str, Any]] = [
    # ---- 站点与隧道（Gate 17B：站点名称 / 公网地址已归「站点」专属卡片只读对照，
    #      不再在本表单重复提供写入口）
    _spec("SFA_FRP_SERVER", "FRP 隧道与端口池", "FRP 服务地址", "", kind="host",
          apply=APPLY_EXTERNAL, hint="下发给客户端连接的 frps 地址，需与 frps 部署一致"),
    _spec("SFA_FRP_SERVER_PORT", "FRP 隧道与端口池", "FRP 服务端口（bindPort）", "10001", kind="int",
          min=1, max=65535, apply=APPLY_EXTERNAL, hint="frps.toml 的 bindPort，需同步宿主机"),
    _spec("SFA_FRP_PORT_START", "FRP 隧道与端口池", "穿透端口池起点", "10002", kind="int",
          min=1, max=65535, apply=APPLY_EXTERNAL,
          hint="必须与 frps.toml 的 allowPorts 一致，且不得排除活跃设备已占用端口"),
    _spec("SFA_FRP_PORT_END", "FRP 隧道与端口池", "穿透端口池终点", "10501", kind="int",
          min=1, max=65535, apply=APPLY_EXTERNAL,
          hint="收紧区间前请确认没有设备端口落在区间之外"),
    _spec("SFA_FRP_TLS_FORCE", "FRP 隧道与端口池", "强制客户端 TLS", "0", kind="bool",
          apply=APPLY_EXTERNAL, hint="开启后客户端强制 TLS 连接 frps"),
    _spec("SFA_FRP_PROBE_TIMEOUT", "FRP 隧道与端口池", "端口探活超时（秒）", "1.0", kind="float",
          min=0.2, max=10.0, hint="隧道在线判定 TCP 探测超时"),
    _spec("SFA_FRP_HELPER_URL", "FRP 隧道与端口池", "frp 助手下载地址", "", kind="url",
          optional=True, hint="留空时页面只展示文字指引"),
    # ---- 验证码与会话 ----
    _spec("SFA_TICKET_TTL", "验证码与会话", "绑定票据有效期（秒）", "300", kind="int",
          min=30, max=3600, hint="扫码绑定票据的过期时间（秒），过期需重新扫码获取"),
    _spec("SFA_CODE_TTL", "验证码与会话", "邮箱验证码有效期（秒）", "600", kind="int",
          min=60, max=3600, hint="邮箱验证码的有效期（秒），超时需重新发送"),
    _spec("SFA_CODE_COOLDOWN", "验证码与会话", "验证码发送冷却（秒）", "60", kind="int",
          min=0, max=600, hint="同一邮箱重复发送验证码的最小间隔（秒），0 表示不限制"),
    _spec("SFA_SESSION_MAX_AGE", "验证码与会话", "会话有效期（秒）", "1209600", kind="int",
          min=300, max=31536000, hint="默认 14 天"),
    _spec("SFA_DISCLAIMER_VERSION", "验证码与会话", "免责声明版本", "v1.0", kind="text",
          min_len=1, max_len=32, danger=True,
          hint="修改后全部用户会被要求重新确认免责声明"),
    _spec("SFA_UDID_WHITELIST", "验证码与会话", "通道 A 下载白名单（UDID，逗号分隔）", "",
          kind="csv", hint="已签发或命中白名单的设备才允许下载专属安装包"),
]

READONLY: list[dict[str, Any]] = [
    # ---- 存储与路径 ----
    _spec("SFA_DATA_DIR", "存储与路径", "数据根目录", "/data", editable=False,
          apply=APPLY_READONLY, hint="容器挂载路径，修改需重建容器"),
    _spec("SFA_DB", "存储与路径", "数据库文件", "/data/sfa.db", editable=False,
          apply=APPLY_READONLY, hint="SQLite 数据库文件路径，随数据目录持久化"),
    _spec("SFA_FRAME_DIR", "存储与路径", "实时帧临时目录", "/dev/shm 或系统临时目录",
          editable=False, apply=APPLY_READONLY, hint="实时预览帧临时目录（优先内存盘），重启即清空"),
    _spec("SFA_RELEASE_DIR", "存储与路径", "宿主机发布目录候选", "", editable=False,
          apply=APPLY_READONLY, hint="宿主机发布目录候选路径，用于读取安装包与版本元数据"),
    _spec("SFA_HDC", "存储与路径", "hdc 可执行文件", "/usr/local/bin/hdc", editable=False,
          apply=APPLY_READONLY, hint="hdc 可执行文件路径，用于与手机建立调试连接"),
    _spec("SFA_OCR", "存储与路径", "tesseract 可执行文件", "/usr/bin/tesseract", editable=False,
          apply=APPLY_READONLY, hint="Tesseract 可执行文件路径，用于截图文字识别"),
    _spec("SFA_HDC_PORT_BASE", "存储与路径", "设备调试端口基址", "20000", editable=False,
          apply=APPLY_READONLY, hint="每个用户独立 hdc server 的监听端口基数"),
    _spec("SFA_HDC_TOOLS_DIR", "存储与路径", "内置 hdc 工具目录", "/data/tools/hdc",
          editable=False, apply=APPLY_READONLY, hint="内置 hdc 工具目录，容器启动时自动查找"),
    _spec("SFA_BIND_HOST", "存储与路径", "监听地址", "127.0.0.1", editable=False,
          apply=APPLY_READONLY, hint="修改需重启并同步反向代理"),
    _spec("SFA_BIND_PORT", "存储与路径", "监听端口", "8100", editable=False,
          apply=APPLY_READONLY, hint="修改需重启并同步反向代理"),
    _spec("SFA_CHROME_PATH", "存储与路径", "验收用 Chromium 路径", "", editable=False,
          apply=APPLY_READONLY, hint="仅无头验收脚本读取"),
    _spec("SFA_PLAYWRIGHT_DIR", "存储与路径", "验收用 Playwright 目录", "", editable=False,
          apply=APPLY_READONLY, hint="仅无头验收脚本读取"),
    # ---- 密钥与安全姿态 ----
    _spec("SFA_SECRET_KEY", "密钥与安全", "会话签名密钥", "（随机生成）", editable=False,
          apply=APPLY_READONLY, secret=True, hint="会话 Cookie 签名密钥，修改后全部用户需重新登录"),
    _spec("SFA_MASTER_KEY", "密钥与安全", "字段加密主密钥", "（data_dir/.master.key）",
          editable=False, apply=APPLY_READONLY, secret=True,
          hint="修改会导致历史 enc:v1 密文无法解密，禁止在线修改"),
    _spec("SFA_COOKIE_SECURE", "密钥与安全", "Cookie 仅 HTTPS", "1", editable=False,
          apply=APPLY_READONLY, hint="仅通过 HTTPS 传输会话 Cookie，生产环境必须开启"),
    _spec("SFA_ENFORCE_ORIGIN", "密钥与安全", "Origin 强校验", "1", editable=False,
          apply=APPLY_READONLY, hint="强制校验请求来源（Origin），降低跨站请求伪造风险"),
    _spec("SFA_ALLOWED_ORIGINS", "密钥与安全", "额外允许来源", "", editable=False,
          apply=APPLY_READONLY, hint="除站点自身外额外允许的请求来源（逗号分隔）"),
    _spec("SFA_FRP_AUTH_MODE", "密钥与安全", "FRP 鉴权模式", "plugin", editable=False,
          apply=APPLY_READONLY, hint="plugin / legacy，改必同步 frps 并重启两侧"),
    _spec("SFA_FRP_PLUGIN_TOKEN", "密钥与安全", "FRP 插件回调令牌", "", editable=False,
          apply=APPLY_READONLY, secret=True, hint="线上留空，仅回环校验"),
    _spec("SFA_FRP_TOKEN", "密钥与安全", "FRP 全局 token（legacy）", "", editable=False,
          apply=APPLY_READONLY, secret=True, hint="frps 全局鉴权令牌（仅 legacy 模式使用），密钥类只读"),
    _spec("SFA_PLUGIN_ALLOW_ANY", "密钥与安全", "放开插件来源校验（仅验收）", "0",
          editable=False, apply=APPLY_READONLY, danger=True, hint="仅测试/验收环境可开启"),
    # ---- 运维开关 ----
    _spec("SFA_CHAT_CLEANUP", "运维开关", "聊天自动清理循环", "1", editable=False,
          apply=APPLY_READONLY, hint="聊天记录与媒体文件的定时清理循环开关"),
    _spec("SFA_NOTIFY_SCHEDULER", "运维开关", "通知调度循环", "1", editable=False,
          apply=APPLY_READONLY, hint="每小时 / 每日汇总通知的调度循环开关"),
    _spec("SFA_RECONCILER", "运维开关", "期望状态对账循环", "1", editable=False,
          apply=APPLY_READONLY, hint="期望状态对账器循环开关，负责自动恢复用户任务"),
    _spec("SFA_TASK_DURATION_TICK", "运维开关", "任务时长统计循环", "1", editable=False,
          apply=APPLY_READONLY, hint="任务时长统计与落库循环开关"),
    _spec("SFA_UNBAN_LOOP", "运维开关", "封禁到期自动解封循环", "1", editable=False,
          apply=APPLY_READONLY, hint="封禁到期自动解封循环开关"),
    _spec("SFA_MAINTENANCE_MAIL_DELAY", "运维开关", "维护邮件节流（秒）", "0.2", editable=False,
          apply=APPLY_READONLY, hint="维护模式批量邮件之间的节流间隔（秒）"),
    # ---- 废弃 / 可清理 ----
    _spec("SFA_ADMIN_EMAILS", "废弃或可清理", "管理员邮箱白名单（已废弃）", "", editable=False,
          apply=APPLY_READONLY, danger=True,
          hint="Gate 16C 起管理员身份只以数据库为准，此键零引用，可从 .env 清理"),
    _spec("SFA_DEV_FIXED_CODE", "废弃或可清理", "开发固定验证码（已废弃）", "", editable=False,
          apply=APPLY_READONLY, danger=True, hint="生产代码零引用，建议从 .env 清理"),
    _spec("SFA_DEV_FIXED_CODE_EMAILS", "废弃或可清理", "开发固定验证码邮箱（已废弃）", "",
          editable=False, apply=APPLY_READONLY, danger=True, hint="生产代码零引用，建议从 .env 清理"),
]

# C 类：DB 系统设置已可视化，这里只做「DB 值 / .env 值 / 生效来源」对照
SOURCES: list[dict[str, Any]] = [
    # Gate 17B：以下 7 项已有专属卡片（站点 / 并发与调度），此处只做只读来源对照，
    # 不再在「可热改运行参数」表单重复提供第二写入口（单源化：DB 优先、.env 兜底）。
    {"env": "SFA_APP_NAME", "db": "", "label": "站点名称（站点信息）"},
    {"env": "SFA_PUBLIC_URL", "db": "", "label": "公网访问地址（站点信息）"},
    {"env": "SFA_MAX_TASKS", "db": "", "label": "并发任务上限（旧配置项）"},
    {"env": "SFA_MAX_PARALLEL", "db": "max_parallel_tasks", "label": "最大并发任务数（.env 兜底）"},
    {"env": "SFA_MIN_PARALLEL", "db": "", "label": "并发下限"},
    {"env": "SFA_WAKE_JITTER_SECONDS", "db": "", "label": "唤醒错峰窗口（秒）"},
    {"env": "SFA_USER_BUSY_DEFER_SECONDS", "db": "device_user_busy_defer_seconds",
     "label": "手机使用中避让间隔（秒）"},
    {"env": "SFA_VLM_BASE_URL", "db": "vlm_base_url", "label": "视觉模型 Base URL"},
    {"env": "SFA_VLM_API_KEY", "db": "vlm_api_key", "label": "视觉模型 API Key", "secret": True},
    {"env": "SFA_VLM_MODEL", "db": "vlm_model", "label": "视觉模型名称"},
    {"env": "SFA_SMTP_HOST", "db": "smtp_host", "label": "SMTP 服务器"},
    {"env": "SFA_SMTP_PORT", "db": "smtp_port", "label": "SMTP 端口"},
    {"env": "SFA_SMTP_USER", "db": "smtp_username", "label": "SMTP 用户名"},
    {"env": "SFA_SMTP_PASS", "db": "smtp_password", "label": "SMTP 密码 / 授权码", "secret": True},
    {"env": "SFA_SMTP_FROM", "db": "smtp_from", "label": "SMTP 发件人"},
    {"env": "SFA_SMTP_TLS", "db": "smtp_use_tls", "label": "SMTP 加密方式"},
    {"env": "SFA_MAIL_MODE", "db": "", "label": "邮件发送模式（smtp / console）"},
    {"env": "AGC_CLIENT_ID", "db": "agc_client_id", "label": "AGC Client ID"},
    {"env": "AGC_CLIENT_SECRET", "db": "agc_client_secret", "label": "AGC Client Secret",
     "secret": True},
    {"env": "AGC_APP_ID", "db": "agc_app_id", "label": "AGC App ID"},
    {"env": "AGC_PROFILE_ID", "db": "agc_profile_id", "label": "AGC Profile ID"},
    {"env": "AGC_RESIGN_CMD", "db": "agc_resign_cmd", "label": "AGC 重签命令"},
    {"env": "AGC_API_BASE", "db": "agc_api_base", "label": "AGC API Base"},
    {"env": "AGC_TOKEN_URL", "db": "agc_token_url", "label": "AGC Token URL"},
    {"env": "ADMIN_EMAIL", "db": "", "label": "初始管理员邮箱（仅引导用）"},
    {"env": "ADMIN_PASSWORD", "db": "", "label": "初始管理员密码（仅引导用）", "secret": True},
]

EDITABLE_BY_KEY: dict[str, dict[str, Any]] = {item["key"]: item for item in EDITABLE}
READONLY_BY_KEY: dict[str, dict[str, Any]] = {item["key"]: item for item in READONLY}
ALL_SPECS: dict[str, dict[str, Any]] = {**EDITABLE_BY_KEY, **READONLY_BY_KEY}


# ---------------------------------------------------------------- .env 读写

def env_path() -> Path:
    raw = os.environ.get("SFA_ENV_FILE", "").strip()
    if raw:
        return Path(raw)
    for candidate in (ROOT / "sfa_web" / ".env", ROOT / ".env"):
        if candidate.is_file():
            return candidate
    return ROOT / "sfa_web" / ".env"


def frps_path() -> Path:
    raw = os.environ.get("SFA_FRPS_TOML", "").strip()
    if raw:
        return Path(raw)
    default = Path(_DEFAULT_FRPS_TOML)
    if default.is_file():
        return default
    return ROOT / "deploy" / "frps.toml"


def read_env_text(path: Path | None = None) -> str:
    target = path or env_path()
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def parse_env(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in str(text or "").splitlines():
        body = line.strip()
        if not body or body.startswith("#") or "=" not in body:
            continue
        key, value = body.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def write_env_values(updates: dict[str, str], path: Path | None = None) -> Path:
    """把键值写回 `.env`：保留注释与原有顺序，新增键追加到文件末尾；原子替换 + 快照。"""
    target = path or env_path()
    original = read_env_text(target)
    lines = original.splitlines()
    pending = {str(k): str(v) for k, v in updates.items()}
    out: list[str] = []
    for line in lines:
        body = line.strip()
        if body and not body.startswith("#") and "=" in body:
            key = body.split("=", 1)[0].strip()
            if key in pending:
                out.append(f"{key}={pending.pop(key)}")
                continue
        out.append(line)
    if pending:
        if out and out[-1].strip():
            out.append("")
        out.append("# ---- Gate 17A：运行环境可视化写入 ----")
        for key, value in pending.items():
            out.append(f"{key}={value}")
    content = "\n".join(out).rstrip("\n") + "\n"
    if target.exists():
        _snapshot(target, original)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(content, encoding="utf-8")
    try:
        os.chmod(temp, 0o600)
    except OSError:  # noqa: BLE001 - 权限设置失败不影响写入
        pass
    os.replace(temp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:  # noqa: BLE001
        pass
    return target


def _snapshot(target: Path, previous: str) -> None:
    backup_dir = target.parent / ".env.snapshots"
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        snap = backup_dir / f"{target.name}.{stamp}.{int(time.time() * 1000) % 1000:03d}"
        snap.write_text(previous, encoding="utf-8")
        try:
            os.chmod(snap, 0o600)
        except OSError:  # noqa: BLE001
            pass
        snaps = sorted(backup_dir.glob(f"{target.name}.*"), key=lambda item: item.name)
        for old in snaps[:-BACKUP_KEEP]:
            old.unlink(missing_ok=True)
    except OSError:  # noqa: BLE001 - 快照失败不阻断写入
        pass


def read_frps_allow_ports(path: Path | None = None) -> tuple[int, int] | None:
    """解析 frps.toml 的 allowPorts 第一个区间 `{ start = X, end = Y }`。"""
    target = path or frps_path()
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"allowPorts\s*=\s*\[(.*?)\]", text, re.DOTALL)
    if not match:
        return None
    body = match.group(1)
    start = re.search(r"start\s*=\s*(\d+)", body)
    end = re.search(r"end\s*=\s*(\d+)", body)
    if not start or not end:
        return None
    return int(start.group(1)), int(end.group(1))


# ---------------------------------------------------------------- 校验

def _mask(value: str) -> str:
    return system_settings.mask_secret(value)


def _current_value(key: str) -> str:
    spec = ALL_SPECS.get(key)
    if spec is None:
        return ""
    if spec.get("secret"):
        raw = os.environ.get(key, "")
        return _mask(raw) if raw else ""
    return str(os.environ.get(key, "")).strip()


def _validate_one(spec: dict[str, Any], raw: Any) -> tuple[str, str]:
    """返回 (规范化后的值, 错误信息)。错误信息为空表示通过。"""
    kind = str(spec.get("type") or "str")
    text = "" if raw is None else str(raw).strip()
    if kind == "bool":
        low = text.lower()
        if low in _TRUE:
            return "1", ""
        if low in {"0", "false", "no", "off", ""}:
            return "0", ""
        return "", f"{spec['label']} 只能是开启(1)或关闭(0)"
    if kind == "int":
        try:
            number = int(float(text)) if text else None
        except ValueError:
            return "", f"{spec['label']} 必须是整数"
        if number is None:
            return "", f"{spec['label']} 不能为空"
        low = int(spec.get("min", -2**31))
        high = int(spec.get("max", 2**31 - 1))
        if not low <= number <= high:
            return "", f"{spec['label']} 必须在 {low}~{high} 之间"
        return str(number), ""
    if kind == "float":
        try:
            number = float(text) if text else None
        except ValueError:
            return "", f"{spec['label']} 必须是数字"
        if number is None:
            return "", f"{spec['label']} 不能为空"
        low_f = float(spec.get("min", 0.0))
        high_f = float(spec.get("max", 1e9))
        if not low_f <= number <= high_f:
            return "", f"{spec['label']} 必须在 {low_f:g}~{high_f:g} 之间"
        return f"{number:g}", ""
    if kind == "url":
        if not text and spec.get("optional"):
            return "", ""
        if not text:
            return "", f"{spec['label']} 不能为空"
        if not text.startswith(("http://", "https://")) or len(text) > 512:
            return "", f"{spec['label']} 必须以 http:// 或 https:// 开头且不超过 512 字符"
        return text.rstrip("/"), ""
    if kind == "host":
        if not text:
            return "", f"{spec['label']} 不能为空"
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,128}", text):
            return "", f"{spec['label']} 只能是域名 / IP / 主机:端口"
        return text, ""
    if kind == "csv":
        items = [part.strip() for part in re.split(r"[,\s]+", text) if part.strip()]
        for item in items:
            if not re.fullmatch(r"[A-Za-z0-9._:\-]{1,64}", item):
                return "", f"{spec['label']} 含非法项：{item[:24]}"
        if len(items) > 200:
            return "", f"{spec['label']} 条目过多（最多 200 项）"
        return ",".join(items), ""
    min_len = int(spec.get("min_len", 0))
    max_len = int(spec.get("max_len", 256))
    if len(text) < min_len:
        return "", f"{spec['label']} 不能为空" if min_len else ""
    if len(text) > max_len:
        return "", f"{spec['label']} 过长（最多 {max_len} 字符）"
    if any(ch in text for ch in ("\n", "\r", "\x00")):
        return "", f"{spec['label']} 不能包含换行或控制字符"
    return text, ""


def _check_frp_pool(start: int, end: int, server_port: int) -> dict[str, Any]:
    """FRP 端口池双向校验：范围 / bindPort / 活跃设备占用 / frps.toml allowPorts 比对。"""
    if start > end:
        raise RuntimeEnvError("穿透端口池起点不能大于终点", 400,
                              errors=[{"key": "SFA_FRP_PORT_START",
                                       "msg": "起点不能大于终点"}])
    if start <= server_port <= end:
        raise RuntimeEnvError(
            f"端口池 [{start}-{end}] 包含 FRP 服务端口 {server_port}，会与 frps 监听冲突",
            409, errors=[{"key": "SFA_FRP_PORT_START", "msg": "区间包含 bindPort"}])
    rows = db.q("SELECT remote_port FROM devices WHERE revoked_at = 0 AND remote_port > 0")
    used = sorted({int(r["remote_port"]) for r in rows})
    conflicts = [port for port in used if not start <= port <= end]
    if conflicts:
        raise RuntimeEnvError(
            f"端口池 [{start}-{end}] 排除了 {len(conflicts)} 个活跃设备已占用端口："
            + ", ".join(str(p) for p in conflicts[:10])
            + ("…" if len(conflicts) > 10 else ""),
            409, conflicts=conflicts,
            errors=[{"key": "SFA_FRP_PORT_START", "msg": "排除活跃设备端口"}])
    allow = read_frps_allow_ports()
    consistent = allow == (start, end)
    snippet = (
        f"allowPorts = [{{ start = {start}, end = {end} }}]"
    )
    return {
        "frps_toml": str(frps_path()),
        "current_allow_ports": list(allow) if allow else None,
        "expected_allow_ports": [start, end],
        "consistent": bool(consistent),
        "snippet": "" if consistent else snippet,
        "message": "" if consistent else (
            "端口池已写入 .env，但宿主机 frps.toml 的 allowPorts 与之一致前新端口无法使用；"
            "请把下方片段同步到 frps.toml 并重启 frps 容器（本系统不会自动重启）"),
    }


def precheck(values: dict[str, Any]) -> dict[str, Any]:
    """干跑预检：返回规范化后的可写值、错误列表、警告、frps 同步提示。不落盘。"""
    if not isinstance(values, dict):
        raise RuntimeEnvError("请求体必须是键值对象", 400)
    cleaned: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    frps_info: dict[str, Any] | None = None
    for key, raw in values.items():
        spec = EDITABLE_BY_KEY.get(str(key))
        if spec is None:
            errors.append({"key": str(key), "msg": "未注册的运行配置键，已拒绝写入"})
            continue
        value, err = _validate_one(spec, raw)
        if err:
            errors.append({"key": str(key), "msg": err})
            continue
        cleaned[str(key)] = value
        if spec.get("danger"):
            warnings.append({"key": str(key),
                             "msg": f"{spec['label']}：{spec.get('hint') or '谨慎修改'}"})
    if errors:
        raise RuntimeEnvError(errors[0]["msg"], 400, errors=errors)

    # 跨字段：FRP 端口池（并发上下限等已归专属卡片，不再在此重复校验）
    pool_keys = {"SFA_FRP_PORT_START", "SFA_FRP_PORT_END", "SFA_FRP_SERVER_PORT"}
    if pool_keys & set(cleaned):
        start = int(cleaned.get("SFA_FRP_PORT_START")
                    or os.environ.get("SFA_FRP_PORT_START") or 10002)
        end = int(cleaned.get("SFA_FRP_PORT_END")
                  or os.environ.get("SFA_FRP_PORT_END") or 10501)
        server_port = int(cleaned.get("SFA_FRP_SERVER_PORT")
                          or os.environ.get("SFA_FRP_SERVER_PORT") or 10001)
        frps_info = _check_frp_pool(start, end, server_port)
    return {"ok": True, "values": cleaned, "errors": [], "warnings": warnings,
            "frps": frps_info, "env_file": str(env_path())}


def apply(values: dict[str, Any], *, actor_id: int = 0, source: str = "admin") -> dict[str, Any]:
    """校验 → 写 `.env`（原子 + 快照）→ 同步进程环境并重建 config（热生效）→ 审计。"""
    result = precheck(values)
    cleaned: dict[str, str] = result["values"]
    applied: list[str] = []
    if cleaned:
        write_env_values(cleaned)
        for key, value in cleaned.items():
            os.environ[key] = value
        # 重建运行配置：所有消费方均按 config.get() 取值，写后立即生效（FRP 端口池另需同步 frps）
        config.configure()
        applied = sorted(cleaned)
        db.audit("runtime_env.save", actor_type="user", actor_id=int(actor_id or 0),
                 target=",".join(applied)[:200], detail=f"keys={len(applied)} source={source}")
    frps_info = result.get("frps")
    reload_required = bool(frps_info and not frps_info.get("consistent"))
    return {"applied": applied, "frps": frps_info,
            "reload_required": reload_required, "warnings": result.get("warnings") or [],
            "snapshot": snapshot()}


# ---------------------------------------------------------------- 对外快照

def _eff_source(env_key: str, db_key: str) -> tuple[str, str]:
    """返回 (生效来源, 生效值掩码)。"""
    env_value = str(os.environ.get(env_key, "")).strip()
    if db_key:
        try:
            eff = system_settings.effective()
            raw = system_settings._load_raw()  # noqa: SLF001 - 只读内部快照
            value = str(eff.get(db_key) or "").strip()
            if db_key in raw and value:
                return "DB", value
            if value and not env_value:
                return "默认", value
        except Exception:  # noqa: BLE001
            pass
    if env_value:
        return ".env", env_value
    return "默认", ""


def snapshot() -> dict[str, Any]:
    """返回三张卡片的完整数据：可热改运行参数 / 只读基线 / 生效来源对照。"""
    editable_groups: dict[str, list[dict[str, Any]]] = {}
    for spec in EDITABLE:
        # Gate 17B：环境未显式设置时回显默认值（与 placeholder 语义一致），
        # 避免「整个表单一起预检/保存」时把空字符串提交给 int/float/text 字段被判必填失败。
        value = _current_value(spec["key"]) or str(spec["default"])
        editable_groups.setdefault(spec["group"], []).append({
            "key": spec["key"], "label": spec["label"], "value": value,
            "default": spec["default"], "type": spec["type"], "apply": spec["apply"],
            "hint": spec.get("hint") or "", "danger": spec["danger"],
            "editable": spec["editable"],
            **{k: spec[k] for k in ("min", "max", "min_len", "max_len", "optional")
               if k in spec},
        })
    baseline_groups: dict[str, list[dict[str, Any]]] = {}
    for spec in READONLY:
        raw = os.environ.get(spec["key"], "")
        if spec.get("group") == "废弃或可清理" and not raw.strip():
            # Gate 17B：已从 .env 清理的废弃键不再展示，避免「只读基线」残留标红废弃项；
            # 若线上仍然残留（值非空），依旧以谨慎标签标红提醒人工清理。
            continue
        if spec["secret"]:
            display = _mask(raw) if raw else "（未设置）"
            extra = {"length": len(raw)}
        else:
            display = raw.strip() if raw.strip() else "（未设置）"
            extra = {}
        baseline_groups.setdefault(spec["group"], []).append({
            "key": spec["key"], "label": spec["label"], "value": display,
            "default": spec["default"], "secret": spec["secret"], "danger": spec["danger"],
            "hint": spec.get("hint") or "", "apply": spec["apply"], **extra,
        })
    sources: list[dict[str, Any]] = []
    for item in SOURCES:
        env_value = str(os.environ.get(item["env"], "")).strip()
        db_value = ""
        db_stored = False
        if item["db"]:
            try:
                eff = system_settings.effective()
                raw = system_settings._load_raw()  # noqa: SLF001
                db_value = str(eff.get(item["db"]) or "").strip()
                db_stored = item["db"] in raw and bool(db_value)
            except Exception:  # noqa: BLE001
                db_value = ""
        source, _value = _eff_source(item["env"], item["db"])
        if item["db"] and db_stored:
            effective = db_value
            source = "DB"
        elif env_value and not db_stored:
            effective = env_value
            source = ".env"
        else:
            effective = db_value or env_value
            source = source if effective else "默认"
        secret = bool(item.get("secret"))
        sources.append({
            "env": item["env"], "db_key": item["db"], "label": item["label"],
            "secret": secret,
            "db_value": (_mask(db_value) if secret else db_value) or "",
            "db_stored": db_stored,
            "env_value": (_mask(env_value) if secret else env_value) or "",
            "effective": (_mask(effective) if secret else effective) or "",
            "source": source,
        })
    return {
        "groups": [{"name": name, "items": items} for name, items in editable_groups.items()],
        "baseline": [{"name": name, "items": items} for name, items in baseline_groups.items()],
        "sources": sources,
        "env_file": str(env_path()),
        "frps_toml": str(frps_path()),
        "apply_labels": {APPLY_HOT: "即时生效", APPLY_EXTERNAL: "需同步 frps",
                         APPLY_READONLY: "需重启容器"},
    }
