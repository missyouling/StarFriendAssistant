"""HDC 最小权限安全沙箱（Gate 10B，Deny-by-Default）。

所有经 `Device.command()` 下发的 hdc 命令在真正执行前都必须通过本模块校验：
  - 任何参数含 shell 元字符（`;` `|` `&` 反引号 `$()` `>` `<` 换行）一律拒绝；
  - 只允许 5 类精确命令（连接 / 亮熄屏与输入 / 白名单包名 / 截图与布局 / 远程自升级）；
  - 设备侧文件路径严格限定 `/data/local/tmp/` 下安全文件名（禁止 `..` 与隐私路径）；
  - 远程自升级只允许宿主机发布目录内的 `.hap` 文件；
  - 命中拦截抛出 `HdcCommandBlockedError` 并写入 `[SECURITY]` 级别审计日志。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable

STAR_BUNDLE = "com.atomicservice.6917586830203553346"
APP_BUNDLE = "com.mozuiapp.sfa"
# 允许操作（启动/停止/查询）的包名白名单
ALLOWED_BUNDLES = frozenset({STAR_BUNDLE, APP_BUNDLE})

# shell 元字符：出现即拦截（不做任何转义尝试，直接拒绝）
META_CHARS = frozenset(";|&`><\n\r")
# 命令替换特征
_META_PATTERNS = ("$(", "${", "&&", "||")

# /data/local/tmp/ 下安全文件名：字母数字 . _ -，禁止 .. 与斜杠
_SAFE_REMOTE = re.compile(r"^/data/local/tmp/[A-Za-z0-9._-]{1,80}$")
_TCP_ADDR = re.compile(r"^127\.0\.0\.1:\d{1,5}$")
_INT_RE = re.compile(r"^-?\d{1,6}$")
_UINT_RE = re.compile(r"^\d{1,6}$")
_ALLOWED_KEYS = frozenset({"Back", "Home", "Power"})
_ALLOWED_POWER = frozenset({"wakeup", "suspend"})
# 允许的 shell 子命令首词（用于快速拒绝 rm/cat/sh/nohup 等）
_SHELL_DENY_HINT = frozenset({
    "rm", "cat", "sh", "bash", "nohup", "chmod", "chown", "cp", "mv", "dd", "mkfs",
    "reboot", "kill", "pkill", "pm", "am", "settings", "content", "input", "monkey",
})


class HdcCommandBlockedError(RuntimeError):
    """HDC 命令被最小权限白名单拦截。"""

    def __init__(self, message: str, *, args: tuple[Any, ...] = (), reason: str = ""):
        super().__init__(message)
        self.args_tuple = tuple(args)
        self.reason = reason


def _audit_blocked(user_id: int, args: tuple[Any, ...], reason: str) -> None:
    """写 [SECURITY] 级别审计日志（记录 user_id 与被拒命令）。"""
    text = " ".join(str(a) for a in args)[:300]
    try:
        from .. import db

        db.audit("hdc.blocked", actor_type="user", actor_id=int(user_id or 0),
                 target="hdc_guard", detail=f"[SECURITY] {reason}: {text}"[:2000])
    except Exception:  # noqa: BLE001 - 审计失败不得掩盖拦截本身
        pass
    try:
        import logging

        logging.getLogger("sfa.security").warning(
            "[SECURITY] hdc command blocked user=%s reason=%s cmd=%s", user_id, reason, text)
    except Exception:  # noqa: BLE001
        pass


def _block(args: tuple[Any, ...], reason: str, user_id: int) -> HdcCommandBlockedError:
    _audit_blocked(user_id, args, reason)
    return HdcCommandBlockedError(
        f"[SECURITY] hdc 命令被安全白名单拦截（{reason}）：{' '.join(str(a) for a in args)[:200]}",
        args=args, reason=reason)


def has_meta(text: str) -> bool:
    if any(ch in META_CHARS for ch in text):
        return True
    return any(pat in text for pat in _META_PATTERNS)


def _safe_remote_path(path: str) -> bool:
    if ".." in path or not _SAFE_REMOTE.fullmatch(path):
        return False
    return True


def _local_hap_allowed(path: str, release_dirs: Iterable[Path]) -> bool:
    """宿主机本地 .hap 必须位于发布目录内（禁止任意路径与目录穿越）。"""
    try:
        target = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    if target.suffix.lower() != ".hap" or not target.is_file():
        return False
    for folder in release_dirs:
        try:
            base = Path(folder).resolve()
        except (OSError, RuntimeError):
            continue
        try:
            target.relative_to(base)
            return True
        except ValueError:
            continue
    return False


def _default_release_dirs() -> list[Path]:
    dirs: list[Path] = []
    try:
        from .. import config, app_release

        dirs.append(app_release.releases_dir())
    except Exception:  # noqa: BLE001
        pass
    try:
        dirs.append(config.get().data_dir / "releases")
    except Exception:  # noqa: BLE001
        pass
    env_dir = os.environ.get("SFA_RELEASE_DIR", "").strip()
    if env_dir:
        dirs.append(Path(env_dir))
    return dirs


def _check_tconn(args: list[str]) -> str:
    # tconn <addr> [-remove]
    if len(args) == 2 and _TCP_ADDR.fullmatch(args[1]):
        return ""
    if len(args) == 3 and _TCP_ADDR.fullmatch(args[1]) and args[2] == "-remove":
        return ""
    return "tconn 仅允许 127.0.0.1:<port>（可带 -remove）"


def _check_uinput(rest: list[str]) -> str:
    """shell uinput -T -d x y -i ms -u x y ...：仅允许 -d/-u/-i 与数字。"""
    if not rest or rest[0] != "-T":
        return "uinput 仅允许 -T 序列"
    i = 1
    while i < len(rest):
        token = rest[i]
        if token in ("-d", "-u"):
            if i + 2 >= len(rest) or not _UINT_RE.fullmatch(rest[i + 1]) \
                    or not _UINT_RE.fullmatch(rest[i + 2]):
                return "uinput 坐标必须为数字"
            i += 3
        elif token == "-i":
            if i + 1 >= len(rest) or not _UINT_RE.fullmatch(rest[i + 1]):
                return "uinput 时长必须为数字"
            i += 2
        else:
            return f"uinput 不允许参数 {token[:24]}"
    return ""


def _check_ui_input(rest: list[str]) -> str:
    if not rest:
        return "uitest uiInput 缺少动作"
    action = rest[0]
    if action == "click":
        if len(rest) != 3 or not all(_UINT_RE.fullmatch(v) for v in rest[1:]):
            return "click 仅允许两个数字坐标"
        return ""
    if action == "swipe":
        if len(rest) not in (6, 7) or not all(_UINT_RE.fullmatch(v) for v in rest[1:]):
            return "swipe 仅允许数字坐标与时长"
        return ""
    if action == "keyEvent":
        if len(rest) != 2 or rest[1] not in _ALLOWED_KEYS:
            return "keyEvent 仅允许 Back / Home / Power"
        return ""
    return f"uiInput 不允许动作 {action[:24]}"


def _check_aa(args: list[str]) -> str:
    """shell aa start -a EntryAbility -b <bundle> / aa force-stop <bundle>：仅白名单包名。"""
    if not args:
        return "aa 缺少子命令"
    op = args[0]
    if op not in ("start", "force-stop"):
        return f"aa 不允许子命令 {op[:24]}"
    if op == "force-stop":
        if len(args) == 2 and args[1] in ALLOWED_BUNDLES:
            return ""
        if len(args) == 2:
            return f"包名 {args[1][:40]} 不在白名单"
        return "force-stop 仅允许一个白名单包名"
    bundle = ""
    ability = ""
    i = 1
    while i < len(args):
        token = args[i]
        if token == "-b" and i + 1 < len(args):
            bundle = args[i + 1]
            i += 2
        elif token == "-a" and i + 1 < len(args):
            ability = args[i + 1]
            i += 2
        else:
            return f"aa 不允许参数 {token[:24]}"
    if bundle not in ALLOWED_BUNDLES:
        return f"包名 {bundle[:40]} 不在白名单"
    if ability and ability != "EntryAbility":
        return "仅允许 EntryAbility"
    return ""


def _check_bm(args: list[str]) -> str:
    # bm get --udid / bm dump -n <bundle>
    if args == ["get", "--udid"]:
        return ""
    if len(args) == 3 and args[0] == "dump" and args[1] == "-n":
        if args[2] in ALLOWED_BUNDLES:
            return ""
        return f"包名 {args[2][:40]} 不在白名单"
    return "bm 仅允许 get --udid 或 dump -n <白名单包名>"


def _check_shell(rest: list[str]) -> str:
    if not rest:
        return "shell 缺少子命令"
    head = rest[0]
    if head == "echo":
        return "" if rest[1:] == ["ok"] else "shell echo 仅允许 ok 探针"
    if head == "power-shell":
        if len(rest) == 2 and rest[1] in _ALLOWED_POWER:
            return ""
        return "power-shell 仅允许 wakeup / suspend"
    if head == "uinput":
        return _check_uinput(rest[1:])
    if head == "uitest":
        if len(rest) >= 2 and rest[1] == "uiInput":
            return _check_ui_input(rest[2:])
        if rest[1:] == ["dumpLayout"]:
            return ""
        return "uitest 仅允许 uiInput 或 dumpLayout"
    if head == "aa":
        return _check_aa(rest[1:])
    if head == "bm":
        return _check_bm(rest[1:])
    if head == "snapshot_display":
        # snapshot_display -f /data/local/tmp/xxx
        if len(rest) == 3 and rest[1] == "-f" and _safe_remote_path(rest[2]):
            return ""
        return "snapshot_display 仅允许 -f /data/local/tmp/<安全文件名>"
    if head == "hidumper":
        # Gate 14I.1：新增只读电源状态查询（PowerManagerService，数字别名 3301），
        # 用于判定屏幕是否真实点亮；仅放行这几种固定只读参数组合。
        if rest[1:] in (["-s", "WindowManagerService", "-a", "-a"],
                        ["-s", "PowerManagerService", "-a", "-s"],
                        ["-s", "3301", "-a", "-s"]):
            return ""
        return "hidumper 仅允许 WindowManagerService / PowerManagerService 只读查询"
    if head in _SHELL_DENY_HINT:
        return f"shell 禁止执行 {head}"
    return f"shell 子命令 {head[:24]} 不在白名单"


def _check_file(rest: list[str]) -> str:
    # file recv <remote> <local>
    if len(rest) == 3 and rest[0] == "recv" and _safe_remote_path(rest[1]):
        return ""
    return "file 仅允许 recv /data/local/tmp/<安全文件名> <本地路径>"


def _check_install(rest: list[str], release_dirs: Iterable[Path]) -> str:
    # app install -r <local_hap> 或 install -r <local_hap>
    if not rest:
        return "install 缺少参数"
    if rest[0] == "-r":
        rest = rest[1:]
    elif rest[0] == "app":
        return "请使用 install -r <hap>"
    if len(rest) != 1:
        return "install 仅允许 -r <发布目录内 .hap>"
    if not _local_hap_allowed(rest[0], release_dirs):
        return "只允许安装发布目录内的 .hap 安装包"
    return ""


def validate_hdc_args(
    args: tuple[Any, ...],
    *,
    user_id: int = 0,
    release_dirs: Iterable[Path] | None = None,
) -> tuple[str, ...]:
    """校验一条 hdc 参数序列；合法返回字符串元组，非法抛 HdcCommandBlockedError。"""
    raw = tuple(str(a) for a in args)
    if not raw:
        raise _block(raw, "空命令", user_id)
    # 1) 元字符拦截（任何参数）
    for item in raw:
        if has_meta(item):
            raise _block(raw, "包含 shell 元字符", user_id)
        if ".." in item:
            raise _block(raw, "路径穿越", user_id)
    if any("/storage/" in item or "/data/media/" in item for item in raw):
        raise _block(raw, "禁止访问用户隐私存储路径", user_id)

    head = raw[0]
    rest = list(raw[1:])
    dirs = list(release_dirs) if release_dirs is not None else _default_release_dirs()

    if head == "start":
        if rest:
            raise _block(raw, "start 不接受参数", user_id)
        return raw
    if head == "tconn":
        reason = _check_tconn(raw)
        if reason:
            raise _block(raw, reason, user_id)
        return raw
    if head == "list":
        if rest == ["targets"]:
            return raw
        raise _block(raw, "list 仅允许 targets", user_id)
    if head == "shell":
        reason = _check_shell(rest)
        if reason:
            raise _block(raw, reason, user_id)
        return raw
    if head == "file":
        reason = _check_file(rest)
        if reason:
            raise _block(raw, reason, user_id)
        return raw
    if head in ("install", "app"):
        reason = _check_install(rest, dirs)
        if reason:
            raise _block(raw, reason, user_id)
        return raw
    raise _block(raw, f"命令 {head[:24]} 不在白名单", user_id)


def audit_blocked_for_test(user_id: int, args: tuple[Any, ...], reason: str) -> None:
    """测试辅助：直接落一条拦截审计。"""
    _audit_blocked(user_id, args, reason)
