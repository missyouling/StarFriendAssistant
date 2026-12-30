"""hdc 驱动的设备层：接口与上游 `app.Device` 对齐，但去掉一切桌面依赖。

为什么另写一份而不是直接 import `app.Device`
--------------------------------------------
`app.py` 顶部就 import PySide6，并引用窗口句柄、PowerShell、`WolControlLock` 等
Windows 专用能力；容器里既装不了也跑不起来。上游 `Device` 真正被 `farm.py` 使用的
只有 11 个方法，这里按同样的语义用 subprocess 重写，`farm.py` 一行都不用改。

与上游的行为差异（都是有意的）
------------------------------
1. 没有 `ManualPhoneWindow`（人工操作窗口限时）——Web 场景没有人在窗口前点按。
2. `set_overlay_visibility` 直接返回 "disabled"：WOL 悬浮窗在 Web 版停用。
3. 每次调用都在 `self.env` 下起子进程，`OHOS_HDC_SERVER_PORT` 由上层按用户分配，
   保证一个用户的 hdc 挂死不会拖住其他用户。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

STAR_BUNDLE = "com.atomicservice.6917586830203553346"
PHONE_SIZE = (852, 1920)
TCP_ADDRESS = re.compile(r"[A-Za-z0-9._-]+:\d{1,5}")
ERROR_WORDS = re.compile(r"\b(fail(?:ed)?|error)\b", re.I)

# Gate 8C：鸿蒙 hdc 在 tconn/唤醒瞬间会短暂返回「E000004: The communication channel
# is being established」——通道尚在建立，不算真实故障，退避重试即可恢复。
CHANNEL_PENDING_CODE = "E000004"
CHANNEL_READY_TIMEOUT = 12.0
CHANNEL_PROBE_BACKOFF = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0)
# Gate 17B（P0-5）：`hdc tconn` 已返回成功（Connect OK / Target is connected）后，
# 紧跟的 `shell echo ok` 仍可能瞬态返回 `[E000004]` 或 `need connect-key`。
# 这时不立刻判重连失败（否则会反复重打 tconn 抖动），先按 0.8s → 1.5s 短退避复检
# 最多 2 次，通道建立完成即平滑放行。
CHANNEL_SHORT_BACKOFF = (0.8, 1.5)
E000004_BACKOFF = (1.5, 2.5, 3.5, 4.5)   # 初始 1 次 + 4 次重试 = 最多 5 次尝试

# hdc 3.1.0b 在手机刚升级/重绑、或守护进程冷启动握手较慢时，`hdc tconn` 会瞬时返回
# `[Fail]Connect failed` 甚至客户端异常退出（空输出）；有限次退避重试 + `hdc start`
# 重拉守护进程可恢复，绝不让一次瞬时失败把自动种植直接判死。
TCONN_RETRY_BACKOFF = (0.5, 1.0, 2.0)    # 初始 1 次 + 3 次重试 = 最多 4 次尝试

# Gate 20A：周期唤醒的活跃静默窗口——距上次成功 hdc 命令不足该秒数时，设备已处于
# 活跃通信状态，唤醒线程直接让路（不阻塞、不排队、不报超时）。
WAKE_QUIET_SECONDS = 2.5
WAKE_SENT = "sent"
WAKE_SKIPPED_BUSY = "busy"
WAKE_SKIPPED_RECENT = "recent"
WAKE_SKIPPED_STOPPED = "stopped"
# 区分「会话内显式绑定的目标」与「尚未绑定」的哨兵
_UNSET = object()


def _returncode_text(returncode: int | None) -> str:
    if returncode is None:
        return "rc=None"
    if returncode < 0:
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"signal{-returncode}"
        return f"rc={returncode}({name})"
    return f"rc={returncode}"


def _command_failure_detail(
    args: tuple,
    returncode: int | None,
    stdout_text: str,
    stderr_text: str,
) -> str:
    """构造带真实退出码、stdout、stderr 的错误详情，绝不吞掉 stderr。"""
    argument_text = " ".join(str(arg) for arg in args)
    stdout_part = stdout_text[:1200] if stdout_text else "<空>"
    stderr_part = stderr_text[:1200] if stderr_text else "<空>"
    return (
        f"hdc 命令失败（{_returncode_text(returncode)}，cmd={argument_text}，"
        f"stdout={stdout_part}，stderr={stderr_part}）"
    )


def _channel_pending(text: str) -> bool:
    low = (text or "").lower()
    return ("e000004" in low
            or "communication channel is being established" in low)


def _needs_connect_key(text: str) -> bool:
    """Gate 17B（P0-5）：tconn 刚成功时客户端本地会话表尚未就绪的瞬态提示。"""
    return "need connect-key" in (text or "").lower()


def _sleep_backoff(device, seconds: float) -> None:
    """退避等待：优先用设备 stop 事件（可被停止立刻打断），否则普通 sleep。"""
    if seconds <= 0:
        return
    stop = getattr(device, "stop", None)
    if stop is not None and hasattr(stop, "wait"):
        if stop.wait(seconds):
            raise InterruptedError("任务已停止")
    else:
        time.sleep(seconds)


class DeviceNotReady(RuntimeError):
    """设备不可用（未连接、未授权、画面尺寸变化等）。"""


class HdcServerUnavailable(RuntimeError):
    """本机 hdc server 没有起来。"""


def find_hdc(path: str = "") -> str:
    if path and Path(path).is_file():
        return path
    found = shutil.which("hdc") or ""
    if not found:
        raise DeviceNotReady("未找到 hdc 可执行文件，请设置 SFA_HDC 指向它")
    return found


def find_ocr(path: str = "") -> str:
    """Gate 23A：OCR 主引擎已切换为进程内 RapidOCR，tesseract 仅作降级兜底；
    未找到 tesseract 时不再阻断 Device 初始化（返回空串，由 ocr_engine 决定可用引擎）。"""
    if path and Path(path).is_file():
        return path
    return shutil.which("tesseract") or ""


class Device:
    def __init__(self, hdc: str, ocr: str, address: str, data_dir: Path, *,
                 bundle: str = STAR_BUNDLE, log=None, env: dict | None = None,
                 lock: threading.RLock | None = None, stop: threading.Event | None = None,
                 user_id: int = 0):
        self.hdc = find_hdc(hdc)
        # Gate 10B：安全审计日志需要归属用户
        self.user_id = int(user_id or 0)
        self.ocr = find_ocr(ocr)
        self.address = (address or "").strip()
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.bundle = bundle
        self.log = log
        self.env = {**os.environ, **(env or {})}
        self.lock = lock or threading.RLock()
        # Gate 20A：会话级可重入锁，覆盖完整的 hdc 命令（Popen + communicate）以及
        # connect / 重连 / hdc start，杜绝多线程并发执行 hdc 与并发 hdc start。
        self._session_lock = threading.RLock()
        self._session_local = threading.local()
        # 任意主命令结束（成功或失败）时刷新，唤醒线程据此让路。
        self.last_activity_at = 0.0
        # Gate 9B：同一 Device 实例的 tconn 重连串行锁，避免主线程与屏幕唤醒线程
        # 并发竞争 hdc tconn；thread-local 防止 command()→connect()→command() 递归重连。
        self._reconnect_lock = threading.RLock()
        self._reconnect_guard = threading.local()
        # Gate 22A-fix：任务收尾/建连失败清理路径置位，禁止命令失败后再次触发 tconn 自动重连
        self._reconnect_suppressed = False
        self.stop = stop or threading.Event()
        self.target: str | None = None
        self.screen_size: tuple[int, int] | None = None
        self._children: set[subprocess.Popen] = set()
        self._page_positions: dict[str, object] = {}
        self.garden_capture = None
        self.last_screenshot_timing: str | None = None
        # 上游 v0.2.53+ 视角档案（farm_outfits）所需字段，语义与 app.py 一致
        self.verified_fingerprint: str | None = None
        self._outfit_identity: tuple[str, str | None] | None = None
        self._farm_outfit_key: tuple[str, tuple[int, int]] | None = None

    # ------------------------------------------------------------------ 基础
    def _interrupted(self) -> bool:
        return self.stop.is_set()

    def _session_state(self) -> threading.local:
        """线程局部会话态：持锁深度 + 显式目标绑定 + connect 待定尺寸。"""
        local = getattr(self, "_session_local", None)
        if local is None:
            local = threading.local()
            self._session_local = local
        return local

    @contextmanager
    def _session_guard(self):
        """Gate 20A：会话级互斥上下文（同线程可重入，跨线程串行）。

        覆盖完整的 hdc 命令执行期（Popen + communicate + 退出码判断）、connect()、
        重连与 hdc start。唤醒线程用 try_wakeup_command 非阻塞尝试，拿不到锁直接让路。
        """
        lock = getattr(self, "_session_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._session_lock = lock
        local = self._session_state()
        depth = getattr(local, "depth", 0)
        lock.acquire()
        local.depth = depth + 1
        try:
            yield lock
        finally:
            local.depth = depth
            lock.release()

    def _session_holds_lock(self) -> bool:
        local = getattr(self, "_session_local", None)
        return bool(local is not None and getattr(local, "depth", 0) > 0)

    def _last_activity(self) -> float:
        return float(getattr(self, "last_activity_at", 0.0) or 0.0)

    def try_wakeup_command(self, *, timeout: float = 5.0,
                           quiet_seconds: float = WAKE_QUIET_SECONDS) -> str:
        """唤醒线程专用：主命令在途或设备刚活跃时直接让路，绝不排队/阻塞。

        返回 WAKE_SENT / WAKE_SKIPPED_BUSY / WAKE_SKIPPED_RECENT / WAKE_SKIPPED_STOPPED。
        """
        if self._interrupted():
            return WAKE_SKIPPED_STOPPED
        if time.monotonic() - self._last_activity() < quiet_seconds:
            return WAKE_SKIPPED_RECENT
        lock = getattr(self, "_session_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._session_lock = lock
        if not lock.acquire(blocking=False):
            return WAKE_SKIPPED_BUSY
        local = self._session_state()
        depth = getattr(local, "depth", 0)
        local.depth = depth + 1
        try:
            # 拿到锁后再确认一次：在途命令可能刚刚结束（设备仍在活跃通信窗口内）
            if time.monotonic() - self._last_activity() < quiet_seconds:
                return WAKE_SKIPPED_RECENT
            self.command("shell", "power-shell", "wakeup", timeout=timeout)
            return WAKE_SENT
        finally:
            local.depth = depth
            lock.release()

    # 需要自动重连的错误特征：hdc server 重启后不会保留 tconn 状态
    # Gate 9B：明确把 `[Fail]Device not founded or connected` 与
    # `ExecuteCommand need connect-key?` 视为瞬态连接失效（hdc 客户端本地拒绝，命令未送达手机）。
    # Gate 10B：补齐 `need connect-key?`、`please confirm a device`、`target not found`
    # 以及 rc=0 但 stdout 含 `[Fail]` 的情形。
    _RECONNECT_HINTS = ("need connect-key", "device not founded", "device not found",
                        "connect failed", "offline", "device not founded or connected",
                        "not connected", "please confirm a device", "target not found",
                        "[fail]")

    @classmethod
    def _is_connection_loss(cls, text: str) -> bool:
        """Gate 12D：统一断连特征判定（忽略大小写，覆盖 device not founded/found/not connected）。"""
        low = (text or "").lower()
        return any(hint in low for hint in cls._RECONNECT_HINTS)

    def _port_listening(self) -> bool:
        """当前隧道端口是否在监听：只有隧道在线才值得重连。"""
        if not self.address or ":" not in self.address:
            return False
        try:
            port = int(self.address.rsplit(":", 1)[1])
        except (TypeError, ValueError):
            return False
        import socket as _socket
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            return probe.connect_ex(("127.0.0.1", port)) == 0

    def set_reconnect_suppressed(self, suppressed: bool = True) -> None:
        """Gate 22A-fix：收尾清理期间禁止底层自动重连（避免僵尸 tconn 风暴）。"""
        self._reconnect_suppressed = bool(suppressed)

    def _reconnect_locked(self, note: str = "") -> bool:
        """受锁保护的一次透明重连：tconn + 通道探针（connect(verify_screenshot=False)）。

        同一 Device 实例的并发命令（主线程 / ScreenAwake 线程）通过 RLock 串行；
        thread-local 标志防止重连内部命令再次触发递归重连。
        成功后保留调用方已知的 target / screen_size / page_positions 对象，避免运行中断链。
        """
        if getattr(self, "_reconnect_suppressed", False):
            return False
        guard = getattr(self, "_reconnect_guard", None)
        if guard is None:
            self._reconnect_guard = threading.local()
            guard = self._reconnect_guard
        if getattr(guard, "active", False):
            return False
        if not self.address or not self._port_listening():
            return False
        lock = getattr(self, "_reconnect_lock", None)
        if lock is None:
            self._reconnect_lock = threading.RLock()
            lock = self._reconnect_lock
        saved_target, saved_size = self.target, self.screen_size
        saved_positions = dict(getattr(self, "_page_positions", {}) or {})
        guard.active = True
        try:
            with self._session_guard(), lock:
                self._note(note or f"检测到连接失效，自动重连 {self.address}")
                self.connect(verify_screenshot=False)
                return True
        except Exception as exc:  # noqa: BLE001 - 重连失败交给上层按原错误处理
            self._note(f"自动重连失败：{type(exc).__name__}: {str(exc)[:200]}")
            return False
        finally:
            # 无论成败都恢复已知状态，避免 command 重试窗口里 target/size 被清空
            if saved_target and not self.target:
                self.target = saved_target
            if saved_size is not None and self.screen_size is None:
                self.screen_size = saved_size
            for key, value in saved_positions.items():
                self._page_positions.setdefault(key, value)
            guard.active = False

    def _maybe_reconnect(self, output: str) -> bool:
        """检测到连接失效且隧道端口在监听时，补一次受锁保护的 tconn + 通道探针。"""
        if not self.address:
            return False
        if not self._is_connection_loss(output):
            return False
        return self._reconnect_locked()

    def ensure_connected(self) -> bool:
        """Gate 12D：唤醒等关键流程前置调用——确保 hdc 会话表里已有当前目标（tconn + 探针）。

        tconn 幂等；失败返回 False 交给调用方记录明确告警，绝不静默当作已连通。
        """
        if not self.address:
            return False
        return self._reconnect_locked(f"唤醒/关键流程前确认 tconn 连接 {self.address}")

    def command(self, *args, timeout: float = 25, check_output: bool = True,
                executable: str | None = None, _retry: bool = True) -> str:
        if self._interrupted():
            raise InterruptedError("任务已停止")
        # Gate 10B：HDC 最小权限白名单（Deny-by-Default），在唯一执行入口强制校验。
        # 仅对 hdc 本体命令生效（显式传 executable 的本地 shell 测试不受限）。
        if executable is None:
            from ..farm_core.hdc_guard import validate_hdc_args

            validate_hdc_args(args, user_id=int(getattr(self, "user_id", 0) or 0))
        # Gate 20A：整条命令（Popen + communicate + 退出码判断）都在会话锁内完成，
        # 唤醒线程与非等待方不再能并发插入 hdc；重试递归同线程可重入。
        with self._session_guard():
            bound = getattr(self._session_state(), "target", _UNSET)
            target = self.target if bound is _UNSET else bound
            cmd = [executable or self.hdc]
            if target:
                cmd += ["-t", target]
            cmd += [str(arg) for arg in args]
            with self.lock:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=self.env)
                self._children.add(proc)
            try:
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise TimeoutError(f"hdc 命令超时 {timeout}s：{' '.join(args)}") from None
            finally:
                self._children.discard(proc)
                # Gate 20A：任意主命令结束（含失败/超时）都刷新活跃时间，唤醒线程据此让路
                self.last_activity_at = time.monotonic()
            stdout_text = stdout.decode("utf-8", "replace").strip()
            stderr_text = stderr.decode("utf-8", "replace").strip()
            # 始终合并 stdout + stderr，失败信息里两者都保留，绝不再吞掉 stderr
            output = "\n".join(part for part in (stdout_text, stderr_text) if part).strip()
            detail = _command_failure_detail(args, proc.returncode, stdout_text, stderr_text)
            if re.search(r"\bConnect server failed\b", output, re.I):
                raise HdcServerUnavailable(detail)
            # Gate 10B：rc=0 但 stdout 含 `[Fail]` 也判为失败（并触发一次透明重连重试）
            # Gate 12D：即使不带 `[Fail]` 前缀，命中 device not founded / not connected 也立即重连重试。
            stdout_fail = "[fail]" in (stdout_text or "").lower()
            connection_lost = self._is_connection_loss(output)
            failed = (bool(proc.returncode)
                      or stdout_fail
                      or connection_lost
                      or bool(check_output and ERROR_WORDS.search(
                          re.sub("No Error", "", output, flags=re.I)))
                      or _channel_pending(output))
            if failed and _retry and self._maybe_reconnect(output):
                # 重连成功，原命令重试一次
                return self.command(*args, timeout=timeout, check_output=check_output,
                                    executable=executable, _retry=False)
            if failed:
                raise RuntimeError(detail)
            return output

    def close(self) -> None:
        """停任务时调用：杀掉仍在跑的子进程，避免 hdc 僵尸累积。"""
        for proc in list(self._children):
            try:
                proc.kill()
            except OSError:
                pass
        self._children.clear()

    # ------------------------------------------------------------------ 连接
    def _ensure_hdc_server(self, reason: str) -> None:
        """tconn 失败时用 `hdc start` 重拉本机 hdc 守护进程（同 env/HOME）。

        Gate 20A：`hdc start` 会清掉现有 tconn 会话，绝不允许在其它线程有主命令在途时
        执行。只有已持有会话锁（本调用链内）或确认当前无人持锁时才放行。
        """
        if self._session_holds_lock():
            self._start_hdc_server()
            return
        lock = getattr(self, "_session_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._session_lock = lock
        if not lock.acquire(blocking=False):
            self._note("检测到有主命令在途，跳过 hdc start 以免中断在途会话")
            return
        local = self._session_state()
        depth = getattr(local, "depth", 0)
        local.depth = depth + 1
        try:
            self._start_hdc_server()
        finally:
            local.depth = depth
            lock.release()

    def _start_hdc_server(self) -> None:
        try:
            out = self.command("start", timeout=8, check_output=False, _retry=False)
            detail = f"（{out.strip()[:160]}）" if out.strip() else ""
            self._note(f"hdc tconn 异常，已执行 hdc start 恢复守护进程{detail}")
        except (RuntimeError, TimeoutError, OSError) as exc:
            self._note(f"hdc start 恢复失败：{str(exc)[:240]}")

    def _run_tconn_once(self) -> str:
        return self.command("tconn", self.address, timeout=10, _retry=False)

    def _connect_tunnel(self) -> None:
        """tconn 有限次退避重试：覆盖瞬时 `[Fail]Connect failed` 与守护进程异常退出。"""
        retries = len(TCONN_RETRY_BACKOFF)
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                out = self._run_tconn_once()
                hint = (out or "").strip()
                if hint:
                    self._note(f"tconn 成功：{hint[:160]}")
                return
            except InterruptedError:
                raise
            except (RuntimeError, TimeoutError, OSError) as exc:
                last_exc = exc
                self._note(
                    f"tconn 失败（第 {attempt + 1}/{retries + 1} 次）：{str(exc)[:300]}")
                if attempt >= retries:
                    break
                if self._interrupted():
                    raise InterruptedError("任务已停止") from exc
                self._ensure_hdc_server(str(exc))
                delay = TCONN_RETRY_BACKOFF[attempt]
                self._note(f"等待 {delay:.1f} 秒后重试 tconn")
                _sleep_backoff(self, delay)
                if self._interrupted():
                    raise InterruptedError("任务已停止") from last_exc
        raise RuntimeError(
            f"tconn 连接隧道失败（已尝试 {retries + 1} 次）：{last_exc}") from last_exc

    def _wait_channel_ready(self, timeout: float = CHANNEL_READY_TIMEOUT) -> None:
        """tconn 后轻量通道就绪探针：shell echo ok 轮询，E000004 时退避直到就绪。

        Gate 17B（P0-5）：tconn 成功后紧跟的第一轮探针若瞬态报 E000004 或
        `need connect-key`，先做 0.8s → 1.5s 短退避复检（最多 2 次）；通道一旦建立
        完成即平滑放行，绝不立刻判重连失败并反复重打 tconn。短退避仍失败后：
        E000004 继续原长退避轮询（行为与改造前一致），`need connect-key` 原样抛出。
        """
        started = time.monotonic()
        attempt = 0
        short = 0
        last = ""
        last_exc: BaseException | None = None
        while True:
            remaining = timeout - (time.monotonic() - started)
            kind = ""
            last_exc = None
            try:
                out = self.command("shell", "echo", "ok", timeout=8, _retry=False)
                if "ok" in (out or "").lower() and not _channel_pending(out):
                    if attempt or short:
                        self._note(
                            f"通信通道已就绪（等待 {time.monotonic() - started:.1f} 秒）")
                    return
                last = out or "空输出"
            except (RuntimeError, TimeoutError, OSError) as exc:
                last = str(exc)
                last_exc = exc
                if _channel_pending(last):
                    kind = CHANNEL_PENDING_CODE
                elif _needs_connect_key(last):
                    kind = "need connect-key"
                elif not isinstance(exc, TimeoutError):
                    raise
            if remaining <= 0:
                break
            if kind and short < len(CHANNEL_SHORT_BACKOFF):
                delay = CHANNEL_SHORT_BACKOFF[short]
                short += 1
                self._note(
                    f"tconn 已成功但通道瞬态未就绪（{kind}），{delay:.1f} 秒后复检 shell echo ok"
                    f"（第 {short}/{len(CHANNEL_SHORT_BACKOFF)} 次）")
                _sleep_backoff(self, delay)
                if self._interrupted():
                    raise InterruptedError("任务已停止") from last_exc
                continue
            if kind == "need connect-key":
                raise last_exc if last_exc is not None else RuntimeError(last)
            delay = CHANNEL_PROBE_BACKOFF[min(attempt, len(CHANNEL_PROBE_BACKOFF) - 1)]
            delay = min(delay, max(0.05, remaining))
            self._note(
                f"通信通道建立中（E000004），{delay:.1f} 秒后重试探针（第 {attempt + 1} 次）")
            _sleep_backoff(self, delay)
            if self._interrupted():
                raise InterruptedError("任务已停止")
            attempt += 1
        raise DeviceNotReady(
            f"设备通信通道未就绪（{(last or CHANNEL_PENDING_CODE)[:120]}），请稍后重试")

    def connect(self, *, verify_screenshot: bool = True) -> str:
        """连接设备并原子更新会话状态。

        Gate 20A：禁止在开头清空状态。先用局部变量完成 tconn / 目标探测 / 屏幕尺寸
        读取，全部成功后再一次性写回 self.target 与 self.screen_size；任何一步失败都
        保留旧值，不破坏其它线程/在途命令的会话。只有尺寸真的变化才清空页面位置缓存。
        """
        if self.address and not TCP_ADDRESS.fullmatch(self.address):
            raise DeviceNotReady("TCP 地址格式应为主机:端口，例如 127.0.0.1:15555")
        with self._session_guard():
            local = self._session_state()
            saved_binding = getattr(local, "target", _UNSET)
            # 探测阶段不带旧 -t（也绝不改写 self.target 供其它线程误用）
            local.target = None
            local.connecting = True
            local.pending_size = None
            try:
                if self.address:
                    self._note(f"连接目标 {self.address}")
                    self._connect_tunnel()
                    # Gate 8C：tconn 成功不等于通道就绪；用 shell echo ok 轻量探针轮询，
                    # 遇到 E000004 退避等待（至多 12 秒），避免开任务 5 秒就炸。
                    self._wait_channel_ready(CHANNEL_READY_TIMEOUT)

                output = self.command("list", "targets")
                targets = [line.strip() for line in output.splitlines()
                           if line.strip() and "[Empty]" not in line]
                if self.address:
                    if self.address not in targets:
                        raise DeviceNotReady(f"目标 {self.address} 未出现在设备列表，未切换到其它设备")
                    targets = [self.address]
                if not targets:
                    raise DeviceNotReady("未发现已授权的手机，请检查调试授权与隧道")
                if len(targets) != 1:
                    raise DeviceNotReady(f"需要恰好一台已授权手机，当前 {len(targets)} 台")

                candidate = targets[0]
                # 后续截图命令显式绑定到新目标（仍不提前改写 self.target）
                local.target = candidate
                self._note(f"已连接 {candidate}")
                previous_size = self.screen_size
                new_size = previous_size
                if verify_screenshot:
                    image = self.screenshot("connection", raw=True)
                    measured = local.pending_size or image.size
                    if measured[0] >= measured[1]:
                        raise DeviceNotReady(
                            f"当前截图 {measured[0]}×{measured[1]}，请切换到竖屏后重试")
                    new_size = measured
                # 全部成功 → 原子写回
                self.target = candidate
                if new_size is not None:
                    self.screen_size = new_size
                if (previous_size is not None and new_size is not None
                        and previous_size != new_size):
                    self._page_positions.clear()
                return candidate
            finally:
                if saved_binding is _UNSET:
                    try:
                        del local.target
                    except AttributeError:
                        pass
                else:
                    local.target = saved_binding
                local.connecting = False
                local.pending_size = None

    @property
    def device(self) -> str:
        """设备标识：main 分支用它做缓存键与画面指纹。

        sfa_web 里由 self.target 承载（TCP 模式下就是 host:port）。
        """
        return self.target or ""

    def set_screen_size(self, size: tuple[int, int]) -> None:
        if size[0] >= size[1]:
            raise DeviceNotReady(f"当前截图 {size[0]}×{size[1]}，请切换到竖屏后重试")
        local = getattr(self, "_session_local", None)
        if local is not None and getattr(local, "connecting", False):
            # Gate 20A：connect() 期间暂存实测尺寸，由 connect 统一原子写回
            local.pending_size = size
            return
        if self.screen_size is not None and self.screen_size != size:
            raise DeviceNotReady(f"画面尺寸从 {self.screen_size} 变为 {size}，需重新连接")
        self.screen_size = size

    def device_fingerprint(self, timeout: float = 4) -> str:
        import hashlib

        output = self.command("shell", "bm", "get", "--udid", timeout=timeout)
        matched = re.fullmatch(r"(?:udid of \w+ device is\s*:\s*)?([a-f0-9]{64})", output, re.I)
        if not matched or len(set(matched[1].lower())) == 1:
            raise DeviceNotReady("bm get --udid 未返回有效标识，请检查手机调试授权")
        return hashlib.sha256(matched[1].lower().encode("ascii")).hexdigest()

    def farm_view_identity(self):
        """已确认的手机指纹 + 截图尺寸（上游 app.py:444 的等价实现）。

        为什么不能直接用 transport address 做身份：隧道地址会变，
        而视角档案必须跟随「同一台手机 + 同一截图尺寸」，否则换端口就丢档案。
        """
        target, size = self.target, self.screen_size
        if not target or not size:
            return None
        fingerprint = self.verified_fingerprint
        if not fingerprint:
            if self._outfit_identity is None or self._outfit_identity[0] != target:
                try:
                    fingerprint = self.device_fingerprint(timeout=2)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    fingerprint = None
                if (self.target, self.screen_size) != (target, size):
                    return None
                self._outfit_identity = (target, fingerprint)
            else:
                fingerprint = self._outfit_identity[1]
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            return None
        return fingerprint, size

    def farm_outfit_positions(self):
        """已确认的视角档案存储（上游 app.py:465 的等价实现）。

        按 `udid:<指纹>` + 截图尺寸 隔离；换手机或换分辨率不会串用档案。
        """
        identity = self.farm_view_identity()
        if identity is None:
            return None
        fingerprint, size = identity
        positions = self._page_positions.get("farm_outfits")
        if positions is None or self._farm_outfit_key != identity:
            from .core import load as _core_load
            PagePositions = _core_load("page_positions").PagePositions
            positions = PagePositions(self.data, f"udid:{fingerprint}", size, "farm_outfits")
            self._page_positions["farm_outfits"] = positions
            self._farm_outfit_key = identity
        return positions

    def reconnect_expected(self, expected: str) -> bool:
        if self.target and self.target == expected:
            return False
        self.connect()
        return True

    # ------------------------------------------------------------------ 页面
    def page_positions(self, page: str):
        if not self.target or not self.screen_size:
            raise DeviceNotReady("请先连接手机并确认屏幕尺寸")
        if page not in self._page_positions:
            # 模块已移植到 sfa_web.farm_core；原来写顶层 `from page_positions`
            # 会 ImportError，被外层吞掉后表现为"每轮都重新定位、位置永不保存"。
            from .core import load as _core_load
            PagePositions = _core_load("page_positions").PagePositions

            self._page_positions[page] = PagePositions(
                self.data, self.target, self.screen_size, page,
                log=None if page == "farm_seedbar" else self.log,
            )
        return self._page_positions[page]

    def window_layout(self) -> dict:
        """取前台窗口树。

        5G 隧道上 `cat` 大 JSON 会被截断（实测 12:51 报「前台窗口信息无法解析」），
        改为 `file recv` 传回本地读取，并对整个流程重试（与 screenshot 同一套思路）。
        Gate 20A：dumpLayout + file recv 整组命令独占会话锁，周期唤醒不会插进传输中途。
        """
        with self._session_guard():
            return self._window_layout_locked()

    def _window_layout_locked(self) -> dict:
        last: Exception | None = None
        for attempt in range(3):
            try:
                result = self.command("shell", "uitest", "dumpLayout", timeout=30)
                matched = re.search(r"DumpLayout saved to:\s*(/\S+\.json)", result)
                if not matched:
                    raise RuntimeError("无法获取前台窗口信息")
                remote = matched[1]
                with tempfile.TemporaryDirectory(dir=self.data) as temporary:
                    local = Path(temporary) / "layout.json"
                    self.command("file", "recv", remote, str(local), timeout=30)
                    raw = local.read_text(encoding="utf-8", errors="replace")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise RuntimeError("前台窗口信息格式不正确")
                return data
            except (RuntimeError, TimeoutError, ValueError, OSError) as exc:
                last = exc
                if attempt >= 2 or self._interrupted():
                    break
                self._note(f"读取前台窗口失败，重试 {attempt + 2}/3：{exc}")
                time.sleep(1.5)
        raise RuntimeError(f"前台窗口信息无法解析：{last}")

    @staticmethod
    def layout_nodes(node):
        if not isinstance(node, dict):
            return
        yield node
        for child in node.get("children") or []:
            yield from Device.layout_nodes(child)

    def foreground_bundles(self) -> set[str]:
        """取当前前台应用包名。

        真机实测（Mate 80 / API 26）：dumpLayout 的**根节点没有 bundleName**，
        真正带包名的是下一层的 WindowScene 节点，且只有前台窗口 focused=true。
        早期实现只认 type == "root"，因此在真机上永远取不到，会误报"未能确认前台应用"。
        这里改为：任意节点只要 focused=true 且有 bundleName 就算前台，
        并用 WindowScene 兜底（部分系统版本不置 focused）。
        """
        data = self.window_layout()
        if self._focused_root(data, "ScreenLockRootComponent"):
            raise RuntimeError("设备处于锁屏状态")

        focused: set[str] = set()
        scenes: set[str] = set()
        for node in self.layout_nodes(data):
            attrs = node.get("attributes") or {}
            bundle = str(attrs.get("bundleName") or "").strip()
            if not bundle:
                continue
            if str(attrs.get("visible", "true")).lower() == "false":
                continue
            if str(attrs.get("focused", "")).lower() == "true":
                focused.add(bundle)
            if "windowscene" in str(attrs.get("type", "")).lower():
                scenes.add(bundle)

        found: set[str] = focused if focused else scenes
        if self._focused_root(data, "SCBDesktop_Flex_Desktop"):
            found.add("com.ohos.sceneboard.desktop")
        if not found:
            raise RuntimeError("未能确认前台应用，可能处于锁屏或系统弹窗")
        return found

    @classmethod
    def _focused_root(cls, node, marker: str) -> bool:
        for item in cls.layout_nodes(node):
            attrs = item.get("attributes") or {}
            if (str(attrs.get("type", "")).lower() == "root"
                    and marker in str(attrs.get("bundleName", "")) + str(attrs.get("name", ""))
                    + str(attrs.get("id", ""))):
                return True
        return False

    def desktop_star_card(self) -> tuple[int, int] | None:
        data = self.window_layout()
        roots = [item for item in self.layout_nodes(data)
                 if str((item.get("attributes") or {}).get("type", "")).lower() == "root"
                 and str((item.get("attributes") or {}).get("focused", "")).lower() == "true"
                 and "SCBDesktop_Flex_Desktop" in str((item.get("attributes") or {}).get("bundleName", ""))]
        if len(roots) != 1:
            raise RuntimeError("当前不是可确认的手机桌面")
        cards = []
        width, height = self.screen_size or PHONE_SIZE
        for node in self.layout_nodes(roots[0]):
            attrs = node.get("attributes") or {}
            if not str(attrs.get("id", "")).startswith("FormStackView_" + self.bundle + "_"):
                continue
            if str(attrs.get("visible", "true")).lower() == "false":
                continue
            matched = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", str(attrs.get("bounds", "")))
            if not matched:
                continue
            x1, y1, x2, y2 = (int(value) for value in matched.groups())
            if 0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height \
                    and x2 - x1 >= width * .08 and y2 - y1 >= height * .035:
                cards.append(((x1 + x2) // 2, (y1 + y2) // 2))
        if len(cards) > 1:
            raise RuntimeError("桌面发现多个星空卡片，无法安全选择")
        return cards[0] if cards else None

    def start_star_service(self) -> str:
        try:
            return self.command("shell", "aa", "start", "-a", "EntryAbility", "-b", self.bundle)
        except RuntimeError as exc:
            if re.search(r"\b10106102\b", str(exc)):
                raise DeviceNotReady("设备已锁屏，无法启动目标应用") from exc
            raise

    def set_overlay_visibility(self, visible: bool) -> str:
        if type(visible) is not bool:
            raise ValueError("悬浮窗显示目标必须为布尔值")
        self._note("悬浮窗控制在 Web 版已停用，本次跳过")
        return "disabled"

    # ------------------------------------------------------------------ 输入
    def _input(self, *args: str, timeout: float = 25) -> str:
        return self.command("shell", "uitest", "uiInput", *args, timeout=timeout)

    def click(self, x: int, y: int) -> str:
        """单点。真机批量播种时 hdc 偶发超时，给足超时并重试一次。

        超时只在"命令没返回"时发生，点击本身可能已生效；
        重试一次是幂等的（同一坐标），不会造成重复操作。
        """
        for attempt in range(2):
            try:
                return self._input("click", str(x), str(y), timeout=45)
            except (TimeoutError, RuntimeError) as exc:
                if attempt or self._interrupted():
                    raise
                self._note(f"点击 {x},{y} 超时，重试一次：{exc}")
        return ""

    def swipe(self, box) -> str:
        left, top, right, bottom = box
        x = (left + right) // 2
        span = bottom - top
        start = top + round(span * .78)
        end = top + round(span * .27)
        return self._input("swipe", str(x), str(start), str(x), str(end), "600")

    def garden_input(self, points, *args, **kwargs) -> str:
        return self.command(*args, **kwargs)

    # ------------------------------------------------------------------ 截图与 OCR
    def screenshot(self, label: str, *, raw: bool = False, timeout_for=None) -> Image.Image:
        # Gate 20A：整轮截图（snapshot + file recv + 解码 + 重试）独占会话锁，
        # 周期唤醒在此期间拿不到锁直接让路，不再与截图互踩。
        with self._session_guard():
            return self._screenshot_locked(label, raw=raw, timeout_for=timeout_for)

    def _screenshot_locked(self, label: str, *, raw: bool = False, timeout_for=None) -> Image.Image:
        self.last_screenshot_timing = None
        started = time.perf_counter()
        remote = "/data/local/tmp/sfa_capture.jpeg"
        limit = {"timeout": timeout_for(3)} if timeout_for else {}
        captured = time.perf_counter()
        transferred = captured
        shot = None
        # Gate 7D：实时临时帧优先写内存盘 /dev/shm（每设备固定 1 个文件，原地覆盖），
        # 容器无 /dev/shm 时自动回退系统临时目录；不再在持久化数据目录留临时目录。
        from .. import storage

        frame_key = getattr(self, "address", "") or getattr(self.data, "name", "device")
        destination = storage.frame_path(frame_key)
        # 整体重试：截图 + 传回 + 解码。5G 隧道上 file recv 偶发只传半截，
        # 解不开的图必须整轮重来，不能只重试其中一步。
        # Gate 8C：E000004（通信通道建立中）按 1.5/2.5/3.5/4.5 秒退避，最多 5 次尝试；
        # 其它错误保持原有 3 轮上限。
        general_failures = 0
        channel_failures = 0
        while True:
            try:
                out = self.command("shell", "snapshot_display", "-f", remote, **limit)
                if _channel_pending(out):
                    raise RuntimeError(out)
                captured = time.perf_counter()
                recv_out = self.command("file", "recv", remote, str(destination), **limit)
                if _channel_pending(recv_out):
                    raise RuntimeError(recv_out)
                transferred = time.perf_counter()
                with Image.open(destination) as image:
                    image.load()          # 强制完整解码，半截文件在此抛错
                    self.set_screen_size(image.size)
                    shot = image.convert("RGB")
                break
            except (TimeoutError, RuntimeError, OSError, ValueError) as exc:
                if self._interrupted():
                    raise
                destination.unlink(missing_ok=True)
                if _channel_pending(str(exc)):
                    if channel_failures >= len(E000004_BACKOFF):
                        raise
                    delay = E000004_BACKOFF[channel_failures]
                    channel_failures += 1
                    self._note(
                        f"通信通道建立中（E000004），{delay:.1f} 秒后重试截图"
                        f"（第 {channel_failures + 1}/{len(E000004_BACKOFF) + 1} 次）")
                    _sleep_backoff(self, delay)
                    continue
                if general_failures >= 2:
                    raise
                general_failures += 1
                self._note(f"截图失败，重试 {general_failures + 1}/3：{exc}")
                _sleep_backoff(self, 1.5)
        if shot is None:
            raise RuntimeError("截图连续失败")
        self.last_screenshot_timing = (
            f"手机截图 {(captured - started) * 1000:.0f}、"
            f"传回 {(transferred - captured) * 1000:.0f}、"
            f"解码 {(time.perf_counter() - transferred) * 1000:.0f} 毫秒"
        )
        return shot

    def recognize_detailed(self, image: Image.Image, name: str, language: str = "eng",
                           psm: str = "6", whitelist: str | None = None, *,
                           tsv: bool = False, single_line: bool = False,
                           timeout: float = 30) -> dict:
        """Gate 23A：本地 OCR 统一入口（RapidOCR 主引擎 + tesseract 兜底）。

        返回 {"text", "plain_text", "confidence", "engine", "lines", "elapsed_ms"}。
        """
        from ..services import ocr_engine

        return ocr_engine.recognize_detailed(
            image, name=name, lang=language, psm=psm, whitelist=whitelist, tsv=tsv,
            single_line=single_line, ocr_bin=self.ocr, data_dir=self.data, env=self.env,
            timeout=timeout)

    def recognize(self, image: Image.Image, name: str, language: str = "eng", psm: str = "6",
                  whitelist: str | None = None, *, tsv: bool = False, timeout: float = 30) -> str:
        return str(self.recognize_detailed(image, name, language, psm, whitelist,
                                           tsv=tsv, timeout=timeout).get("text") or "")

    # ------------------------------------------------------------------ 内部
    def _note(self, text: str) -> None:
        if self.log is not None:
            self.log(text)