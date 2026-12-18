"""两段式异步 HDC 远程安装引擎（Gate 7A）。

为什么两段式：
  1. 第一段「传包 + 手机端校验」由服务端同步完成 —— 隧道此时还活着，能明确拿到
     `sha256sum` 结果，不一致立刻中止，绝不把坏包送进安装。
  2. 第二段「安装 + 拉起」必须与当前 hdc 连接脱钩：`bm install` 会替换正在运行的
     自身，导致 frpc 进程被杀、隧道断开，服务端此时再发任何命令都必然超时。
     因此用 `nohup sh -c 'sleep 1; bm install ... && aa start ...' &` 让手机本地
     后台执行，服务端只等新版本重连心跳上报 `app_version_code >= version_code`。

互斥：同一时刻只允许一个推送任务（`_lock` + 状态机非 idle 直接 409）。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from . import app_release, config, db, tunnel

REMOTE_HAP = "/data/local/tmp/sfa_update.hap"
REMOTE_LOG = "/data/local/tmp/sfa_upgrade.log"
_SHA_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_IDLE_PHASES = {"waiting", "idle", ""}

_lock = threading.Lock()


class UpgradeError(RuntimeError):
    """升级前置条件不满足（带 HTTP 状态码）。"""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _hdc_bin() -> str:
    configured = (config.get().hdc_bin or "").strip()
    if configured:
        return configured
    return shutil.which("hdc") or "hdc"


def _run_hdc(args: list[str], timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_hdc_bin(), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _log(logger: Callable[[str], None] | None, text: str) -> None:
    if logger is not None:
        try:
            logger(text)
        except Exception:  # noqa: BLE001 - 日志失败不影响升级
            pass


def check_preconditions(*, user_id: int, task: dict[str, Any] | None) -> dict[str, Any]:
    """前置门控：隧道在线、当前无种植/点击动作、版本库包存在且 sha256 一致。"""
    device = tunnel.device_for(user_id)
    if not device:
        raise UpgradeError("尚未绑定设备，请先在连接页扫码绑定", 409)
    port = int(device["remote_port"] or 0)
    if not tunnel.online(port):
        raise UpgradeError("手机隧道不在线，无法推送升级", 409)
    if task and task.get("running"):
        phase = str(task.get("phase") or "")
        if phase not in _IDLE_PHASES:
            raise UpgradeError("请先等待当前操作完成或暂停任务后再升级", 409)
    ok, reason = app_release.verify_release_file()
    if not ok:
        raise UpgradeError(reason, 409)
    return device


def parse_sha256(output: str) -> str:
    match = _SHA_RE.search(output or "")
    return match.group(1).lower() if match else ""


def detached_install_command(port: int, bundle: str) -> list[str]:
    """第二段脱钩安装命令（列表形式，避免 shell 转义歧义）。"""
    inner = (
        f"sleep 1; bm install -p {REMOTE_HAP} -r && "
        f"rm -f {REMOTE_HAP} && aa start -a EntryAbility -b {bundle}"
    )
    return [
        "-t", f"127.0.0.1:{port}", "shell",
        f"nohup sh -c '{inner}' >{REMOTE_LOG} 2>&1 &",
    ]


def _execute(*, user_id: int, device: dict[str, Any], logger: Callable[[str], None] | None,
             runner: Callable[..., Any]) -> dict[str, Any]:
    """在已持有 _lock 的前提下执行两段式推送。"""
    port = int(device["remote_port"] or 0)
    release = app_release.latest_release()
    version_code = int(release.get("version_code") or 0)
    expected_sha = str(release.get("sha256") or "")
    bundle = str(release.get("bundle_name") or app_release.bundle_name())
    hap = app_release.hap_path()

    app_release.set_upgrade_state("pushing", "正在传输安装包到手机", version_code)
    _log(logger, f"开始推送客户端 v{release.get('version_name', '')}"
                 f"（{version_code}），目标 127.0.0.1:{port}")

    try:
        sent = runner(
            ["-t", f"127.0.0.1:{port}", "file", "send", str(hap), REMOTE_HAP],
            timeout=180.0,
        )
    except Exception as exc:  # noqa: BLE001 - 传输异常按失败记录
        message = f"安装包传输异常：{type(exc).__name__}: {exc}"
        app_release.set_upgrade_state("failed", message, version_code)
        _log(logger, message)
        return app_release.get_upgrade_state()
    if sent.returncode != 0:
        message = f"安装包传输失败：{(sent.stderr or sent.stdout or '').strip()[:120]}"
        app_release.set_upgrade_state("failed", message, version_code)
        _log(logger, message)
        return app_release.get_upgrade_state()

    app_release.set_upgrade_state("verifying", "正在校验手机端安装包 SHA256", version_code)
    try:
        checked = runner(
            ["-t", f"127.0.0.1:{port}", "shell", "sha256sum", REMOTE_HAP],
            timeout=60.0,
        )
    except Exception as exc:  # noqa: BLE001
        message = f"手机端 SHA256 校验异常：{type(exc).__name__}: {exc}"
        app_release.set_upgrade_state("failed", message, version_code)
        _log(logger, message)
        return app_release.get_upgrade_state()
    remote_sha = parse_sha256(checked.stdout or "")
    if checked.returncode != 0 or not remote_sha or remote_sha != expected_sha.lower():
        try:
            runner(["-t", f"127.0.0.1:{port}", "shell", "rm", "-f", REMOTE_HAP], timeout=30.0)
        except Exception:  # noqa: BLE001 - 清理失败不覆盖主错误
            pass
        message = "手机端安装包 SHA256 校验不一致，已清理临时文件并中止"
        app_release.set_upgrade_state("failed", message, version_code)
        _log(logger, message)
        return app_release.get_upgrade_state()

    app_release.set_upgrade_state("installing", "已校验通过，正在手机本地安装并自动拉起", version_code)
    _log(logger, f"SHA256 校验通过，下发脱钩安装命令（bundle={bundle}）")
    try:
        install = runner(detached_install_command(port, bundle), timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        message = f"安装命令下发异常：{type(exc).__name__}: {exc}"
        app_release.set_upgrade_state("failed", message, version_code)
        _log(logger, message)
        return app_release.get_upgrade_state()
    if install.returncode != 0:
        message = f"安装命令下发失败：{(install.stderr or install.stdout or '').strip()[:120]}"
        app_release.set_upgrade_state("failed", message, version_code)
        _log(logger, message)
        return app_release.get_upgrade_state()

    _log(logger, "已下发脱钩安装命令；等待新版本重连上报心跳确认完成")
    return app_release.get_upgrade_state()


def push_upgrade(*, user_id: int, task: dict[str, Any] | None,
                 logger: Callable[[str], None] | None = None,
                 runner: Callable[..., Any] = _run_hdc) -> dict[str, Any]:
    """同步执行两段式推送（测试与 CLI 用）：传包 → 校验 → 脱钩安装。"""
    if not _lock.acquire(blocking=False):
        raise UpgradeError("已有升级任务在进行中，请稍候", 409)
    try:
        current = app_release.get_upgrade_state()
        if current["status"] in {"pushing", "verifying", "installing"}:
            raise UpgradeError("已有升级任务在进行中，请稍候", 409)
        device = check_preconditions(user_id=user_id, task=task)
        return _execute(user_id=user_id, device=device, logger=logger, runner=runner)
    finally:
        _lock.release()


def start_upgrade_async(*, user_id: int, task: dict[str, Any] | None,
                        logger: Callable[[str], None] | None = None,
                        runner: Callable[..., Any] = _run_hdc) -> dict[str, Any]:
    """异步触发：立刻返回 pushing 状态，后台线程执行传包/校验/安装。"""
    if not _lock.acquire(blocking=False):
        raise UpgradeError("已有升级任务在进行中，请稍候", 409)
    try:
        current = app_release.get_upgrade_state()
        if current["status"] in {"pushing", "verifying", "installing"}:
            raise UpgradeError("已有升级任务在进行中，请稍候", 409)
        device = check_preconditions(user_id=user_id, task=task)
    except BaseException:
        _lock.release()
        raise

    def _worker() -> None:
        try:
            _execute(user_id=user_id, device=device, logger=logger, runner=runner)
        except Exception as exc:  # noqa: BLE001 - 后台异常必须落到状态里
            app_release.set_upgrade_state("failed", f"升级后台异常：{type(exc).__name__}: {exc}",
                                          int(app_release.latest_release().get("version_code") or 0))
        finally:
            _lock.release()

    thread = threading.Thread(target=_worker, name=f"sfa-upgrade-{user_id}", daemon=True)
    thread.start()
    return app_release.get_upgrade_state()


def record_device_version(device_id: int, version_code: int, version_name: str) -> None:
    """心跳写入设备当前版本，并在需要时推进升级状态为 done。"""
    code = int(version_code or 0)
    if code > 0:
        db.ex(
            "UPDATE devices SET app_version_code = ?, app_version_name = ? WHERE id = ?",
            (code, str(version_name or "")[:32], device_id),
        )
        release = app_release.latest_release()
        latest = int(release.get("version_code") or 0) if release.get("available") else 0
        state = app_release.get_upgrade_state()
        if (state["status"] in {"pushing", "verifying", "installing"} and latest > 0
                and code >= latest):
            app_release.set_upgrade_state("done", "新版本已安装并重新连接", latest)
    elif version_name:
        db.ex("UPDATE devices SET app_version_name = ? WHERE id = ?",
              (str(version_name)[:32], device_id))


def upgrade_snapshot(user_id: int, device: dict[str, Any] | None,
                     task: dict[str, Any] | None) -> dict[str, Any]:
    """供 /api/v1/metrics 合并的升级相关字段。"""
    release = app_release.latest_release()
    device_code = int((device or {}).get("app_version_code") or 0)
    latest_code = int(release.get("version_code") or 0) if release.get("available") else 0
    state = app_release.get_upgrade_state()
    if state["status"] == "idle" and latest_code > 0 and device_code >= latest_code:
        state = {"status": "done", "message": "当前已是最新版本", "updated_at": state["updated_at"],
                 "version_code": latest_code}
    has_update = bool(release.get("available") and latest_code > 0 and device_code < latest_code)
    return {
        "app_version_code": device_code,
        "app_version_name": str((device or {}).get("app_version_name") or ""),
        "latest_release": release,
        "has_update": has_update,
        "upgrade": {
            "status": state["status"],
            "message": state["message"],
            "updated_at": state["updated_at"],
        },
    }
