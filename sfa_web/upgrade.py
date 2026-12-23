"""两段式异步 HDC 远程安装引擎（Gate 7A，热修 2026-12-18）。

为什么两段式：
  1. 第一段「传包 + 手机端校验」由服务端同步完成 —— 隧道此时还活着，能明确拿到
     手机端文件哈希，不一致立刻中止，绝不把坏包送进安装。
  2. 第二段「安装 + 拉起」必须与当前 hdc 连接脱钩：`bm install` 会替换正在运行的
     自身，导致 frpc 进程被杀、隧道断开，服务端此时再发任何命令都必然超时。
     因此用 `nohup sh -c 'sleep 1; bm install ... && aa start ...' &` 让手机本地
     后台执行，服务端只等新版本重连心跳上报 `app_version_code >= version_code`。

2026-12-18 热修（线上真实事故复盘）
----------------------------------
真实日志：`file send` 之后 0.2 秒内 `shell sha256sum` 就返回，手机端报
「Device not founded or connected / need connect-key」。根因不是「SHA256 对不上」，
而是**hdc server 会话表里没有 tconn 记录**：容器重启后 hdc server 重新拉起，
`127.0.0.1:10002` 这个目标必须重新 `tconn` 才会被 `-t` 命令认可。旧代码直接 `-t`
就下发 `file send` / `sha256sum`，两条命令全部打在空气里，然后被笼统报成
「SHA256 校验不一致」，把真正的连接错误吞掉了。

同时修正三处工程缺陷：
  - 传包超时放宽到 180 秒并记录真实耗时与字节数（17MB 经 5G 隧道）；
  - 校验兼容鸿蒙 NEXT（toybox）：`sha256sum` 为主，缺命令时降级 `md5sum`
    或 POSIX `cksum` + 精确字节数（`stat -c %s` / `wc -c`）双重校验；
  - 所有失败都把**真实底层输出**写进 `upgrade.message` 与日志，绝不吞错。

互斥：同一时刻只允许一个推送任务（`_lock` + 状态机非 idle 直接 409）。

Gate 14K-A（2026-12-22 线上误判）：`file send` 已传完后若 `sha256sum` / `md5sum` /
`stat` 或 `bm install` 环节遇到无线 hdc 瞬态断连（`Device not founded or connected`、
`ExecuteCommand need connect-key`）或命令超时，旧逻辑直接判成「安装包校验不一致」并删包。
现在这些步骤统一走 `_VerifyChannel`：先自动 `tconn` 重连（最多 3 次、间隔 1.2 秒、
并用 `echo ok` 确认），连接恢复后重新对手机端已传文件校验；只有明确读到有效哈希 /
字节数且确实不一致才删包中止；3 次重连仍断连则明确报「手机连接中断，请稍后重试」。
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from . import app_release, config, db, tunnel

REMOTE_HAP = "/data/local/tmp/sfa_update.hap"
REMOTE_LOG = "/data/local/tmp/sfa_upgrade.log"
_SHA_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_MD5_RE = re.compile(r"\b([0-9a-fA-F]{32})\b")
_CKSUM_RE = re.compile(r"(\d{1,10})\s+(\d+)\b")
_IDLE_PHASES = {"waiting", "idle", ""}
# 5G 隧道传 17MB 包留足余量；旧值 120s 在慢速链路上会被误杀。
SEND_TIMEOUT_SECONDS = 180.0
VERIFY_TIMEOUT_SECONDS = 60.0
# Gate 14K-A：file send 之后无线 hdc 瞬态断连（Device not founded / need connect-key /
# 命令超时）不等于「安装包校验不一致」。自动重连最多 3 次，每次间隔 1–2 秒并 echo ok 确认。
RECONNECT_ATTEMPTS = 3
RECONNECT_INTERVAL_SECONDS = 1.2
# Gate 16C：推送升级前首次 tconn 遇到 `[Fail]Connect failed`（隧道刚重建尚未就绪）时，
# 自动短间隔（1.5s）重试 1~2 次再判定失败，修复「首次点击升级无反应」。
CONNECT_RETRY_ATTEMPTS = 2
CONNECT_RETRY_INTERVAL_SECONDS = 1.5
_CONNECT_HINTS = (
    "need connect-key",
    "device not founded",
    "device not found",
    "not match target",
    "connect failed",
    "no any connected target",
)
# 注意：只匹配明确的失败标记，不能用裸 "fail" —— "FileTransfer finish" 里含子串 "fail"。
_FAIL_MARKERS = ("[fail]", "failed", "error", "not found", "no such file", "can't open")

_SEND_DONE_RE = re.compile(r"filetransfer\s+finish", re.IGNORECASE)
_SEND_SIZE_RE = re.compile(r"size\s*[:=]\s*(\d+)", re.IGNORECASE)
# Gate 17A：file send 中途断连会返回 rc=0 且 stdout 为空（只传了半包）。
# 传完后必须核验完成标记 FileTransfer finish 与字节数，缺失即重连并重传 1 次。
SEND_RETRY_ATTEMPTS = 1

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


def _combined(result: Any) -> str:
    """把 CompletedProcess 的 stdout/stderr 合并成可读文本。"""
    out = (getattr(result, "stdout", "") or "").strip()
    err = (getattr(result, "stderr", "") or "").strip()
    return "\n".join(part for part in (out, err) if part).strip()


def _snippet(text: str, limit: int = 160) -> str:
    flat = " ".join((text or "").split())
    return flat[:limit]


def _looks_connect_failed(text: str) -> bool:
    low = (text or "").lower()
    return any(hint in low for hint in _CONNECT_HINTS)


def _looks_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _FAIL_MARKERS)


def _is_connection_loss(text: str) -> bool:
    """hdc 连接类失败（断连 / 会话丢失 / 通道建立中）——属于可重连恢复，不算校验不一致。"""
    low = (text or "").lower()
    return (_looks_connect_failed(text)
            or "not connected" in low
            or "communication channel is being established" in low
            or "e000004" in low)


def _reconnect_once(port: int, runner: Callable[..., Any],
                    logger: Callable[[str], None] | None) -> bool:
    """单次 tconn 重连 + `echo ok` 确认（Gate 14K-A）。

    `tconn` 返回成功不代表通道真的恢复（无线 hdc 可能仍处于断连态），
    必须再用 `-t ... shell echo ok` 探测一次；两者都通过才算恢复。
    失败由调用方按剩余重试次数决定是否继续，不抛异常。
    """
    target = f"127.0.0.1:{port}"
    time.sleep(RECONNECT_INTERVAL_SECONDS)
    try:
        res = runner(["tconn", target], timeout=15.0)
    except Exception as exc:  # noqa: BLE001 - 单次重连失败交给调用方继续重试
        _log(logger, f"自动重连 tconn 异常：{type(exc).__name__}: {exc}")
        return False
    text = _combined(res)
    if res.returncode != 0 or _looks_error(text):
        _log(logger, f"自动重连 tconn {target} 失败：{_snippet(text) or f'returncode={res.returncode}'}")
        return False
    try:
        probe = runner(["-t", target, "shell", "echo ok"], timeout=15.0)
    except Exception as exc:  # noqa: BLE001
        _log(logger, f"重连后 echo ok 探测异常：{type(exc).__name__}: {exc}")
        return False
    probe_text = _combined(probe)
    if (probe.returncode != 0 or _looks_error(probe_text)
            or "ok" not in probe_text.lower()):
        _log(logger, f"重连后 echo ok 未通过：{_snippet(probe_text) or f'returncode={probe.returncode}'}")
        return False
    _log(logger, f"hdc 连接已恢复：{target}（echo ok 确认）")
    return True


class _VerifyChannel:
    """file send 之后的手机端命令通道：断连 / 超时自动重连并重试（总预算 3 次）。"""

    def __init__(self, port: int, runner: Callable[..., Any],
                 logger: Callable[[str], None] | None):
        self.port = port
        self.runner = runner
        self.logger = logger
        self.reconnects_left = RECONNECT_ATTEMPTS
        self.lost_reason = ""

    def recover(self, reason: str = "") -> bool:
        """消耗一次重连预算尝试恢复连接；返回是否恢复成功。"""
        if reason:
            self.lost_reason = reason
        while self.reconnects_left > 0:
            self.reconnects_left -= 1
            _log(self.logger,
                 f"手机端连接中断（{_snippet(self.lost_reason) or '未知原因'}），"
                 f"自动重连恢复（剩余重试 {self.reconnects_left}/{RECONNECT_ATTEMPTS}）")
            if _reconnect_once(self.port, self.runner, self.logger):
                return True
        return False

    def shell(self, command: str, timeout: float = VERIFY_TIMEOUT_SECONDS) -> Any:
        """执行一条手机端只读命令；遇到断连 / 超时自动重连并重新执行同一条命令。

        返回 CompletedProcess；重连预算耗尽仍断连时返回 None（调用方按
        「手机连接中断」处理，绝不当作校验不一致）。
        """
        target = f"127.0.0.1:{self.port}"
        while True:
            try:
                result = self.runner(["-t", target, "shell", command], timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - 超时 / 客户端异常均按连接中断重试
                reason = f"{type(exc).__name__}: {exc}"
            else:
                text = _combined(result)
                if not _is_connection_loss(text):
                    return result
                reason = _snippet(text)
            if not self.recover(reason):
                return None


def _ensure_connected(port: int, runner: Callable[..., Any],
                      logger: Callable[[str], None] | None) -> tuple[bool, str]:
    """确保 hdc server 会话表里有该目标：先 tconn，再 list targets 复核。

    为什么每次都要做：容器重启后 hdc server 是新进程，之前的 tconn 会话全部丢失，
    直接 `-t 127.0.0.1:<port> shell ...` 会报 need connect-key。tconn 本身幂等，
    已连接时返回 `[Info]Target is connected, repeat operation`。

    Gate 16C：隧道刚重建时首次 tconn 可能瞬态返回 `[Fail]Connect failed`，
    这里自动短间隔（1.5s）探活重试最多 2 次；仍失败返回明确可读的中文错误。
    """
    target = f"127.0.0.1:{port}"
    attempts = max(1, int(CONNECT_RETRY_ATTEMPTS) + 1)
    last_err = ""
    for attempt in range(attempts):
        if attempt > 0:
            _log(logger, f"hdc 连接尚未就绪，{CONNECT_RETRY_INTERVAL_SECONDS:.1f}s 后重试 "
                         f"tconn（{attempt}/{attempts - 1}）")
            time.sleep(CONNECT_RETRY_INTERVAL_SECONDS)
        try:
            res = runner(["tconn", target], timeout=15.0)
        except Exception as exc:  # noqa: BLE001 - 连接异常要如实回传并允许重试
            last_err = f"tconn {target} 异常：{type(exc).__name__}: {exc}"
            continue
        text = _combined(res)
        if res.returncode != 0 or _looks_error(text):
            last_err = f"tconn {target} 失败：{_snippet(text) or f'returncode={res.returncode}'}"
            continue
        try:
            listed = runner(["list", "targets"], timeout=15.0)
        except Exception as exc:  # noqa: BLE001
            last_err = f"hdc list targets 异常：{type(exc).__name__}: {exc}"
            continue
        targets = _combined(listed)
        if target not in targets:
            last_err = f"hdc 目标列表中未出现 {target}（当前：{_snippet(targets) or '空'}）"
            continue
        _log(logger, f"hdc 目标已就绪：{target}")
        return True, ""
    return False, (f"手机端 hdc 连接未就绪（已自动重试 {attempts - 1} 次）：{last_err}"
                   "；请确认手机端星空助手/隧道运行正常后重试")


def check_preconditions(*, user_id: int, task: dict[str, Any] | None) -> dict[str, Any]:
    """前置门控：隧道在线、当前无种植/点击动作、版本库包存在且 sha256 一致。"""
    device = tunnel.device_for(user_id)
    if not device:
        raise UpgradeError("尚未绑定设备，请先在连接页扫码绑定", 409)
    if not tunnel.device_online(device):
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


def parse_md5(output: str) -> str:
    match = _MD5_RE.search(output or "")
    return match.group(1).lower() if match else ""


def parse_cksum(output: str) -> tuple[int, int] | None:
    """解析 POSIX cksum 输出：`<crc> <bytes>`。"""
    match = _CKSUM_RE.search(output or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def posix_cksum(data: bytes) -> tuple[int, int]:
    """POSIX cksum 算法（与 toybox/coreutils `cksum` 完全一致），用于服务端对照。"""
    table: list[int] = []
    for index in range(256):
        crc = index << 24
        for _ in range(8):
            crc = (((crc << 1) ^ 0x04C11DB7) if (crc & 0x80000000) else (crc << 1)) & 0xFFFFFFFF
        table.append(crc)
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ table[((crc >> 24) ^ byte) & 0xFF]
    remaining = len(data)
    while remaining:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ table[((crc >> 24) ^ (remaining & 0xFF)) & 0xFF]
        remaining >>= 8
    return crc ^ 0xFFFFFFFF, len(data)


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


def _cleanup(port: int, runner: Callable[..., Any],
             logger: Callable[[str], None] | None) -> None:
    try:
        runner(["-t", f"127.0.0.1:{port}", "shell", "rm", "-f", REMOTE_HAP], timeout=30.0)
    except Exception as exc:  # noqa: BLE001 - 清理失败不覆盖主错误
        _log(logger, f"清理临时安装包失败（忽略）：{type(exc).__name__}: {exc}")


def _fail(message: str, version_code: int, logger: Callable[[str], None] | None) -> dict[str, Any]:
    app_release.set_upgrade_state("failed", message, version_code)
    _log(logger, message)
    return app_release.get_upgrade_state()


def _send_completion_ok(text: str, expected_size: int) -> tuple[bool, str]:
    """校验 `hdc file send` 输出是否真的传完：必须有完成标记，字节数可读时还要一致。"""
    body = str(text or "")
    if not body.strip():
        return False, "无任何输出（中途断连，只传了半包）"
    if not _SEND_DONE_RE.search(body):
        return False, f"缺少 FileTransfer finish 完成标记：{_snippet(body)}"
    if _looks_error(body):
        return False, f"传输命令报错：{_snippet(body)}"
    match = _SEND_SIZE_RE.search(body)
    if match and expected_size > 0:
        size = int(match.group(1))
        if size != expected_size:
            return False, f"手机端收到的字节数不一致：期望 {expected_size}，实际 {size}"
    return True, ""


def _send_package(port: int, hap: Any, expected_size: int,
                  runner: Callable[..., Any],
                  logger: Callable[[str], None] | None) -> tuple[bool, str]:
    """传包并校验完成标记；首轮空输出 / 缺标记（中途断连）自动 tconn 重连后重传 1 次。"""
    target = f"127.0.0.1:{port}"
    attempts = max(1, int(SEND_RETRY_ATTEMPTS) + 1)
    last_detail = ""
    for attempt in range(attempts):
        if attempt > 0:
            _log(logger, f"安装包传输未确认完成（{last_detail}），自动重连后重传"
                         f"（{attempt}/{attempts - 1}）")
            if not _reconnect_once(port, runner, logger):
                return False, f"安装包传输未完成且手机连接未能恢复：{last_detail}"
        started = time.monotonic()
        try:
            sent = runner(
                ["-t", target, "file", "send", str(hap), REMOTE_HAP],
                timeout=SEND_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - 传输异常可重试一次
            elapsed = time.monotonic() - started
            last_detail = f"安装包传输异常（{elapsed:.1f}s）：{type(exc).__name__}: {exc}"
            _log(logger, last_detail)
            continue
        elapsed = time.monotonic() - started
        sent_text = _combined(sent)
        _log(logger, f"file send 返回码 {sent.returncode}，耗时 {elapsed:.1f}s，"
                     f"输出：{_snippet(sent_text) or '空'}")
        if sent.returncode != 0:
            last_detail = (f"安装包传输失败（{elapsed:.1f}s）："
                           f"{_snippet(sent_text) or f'returncode={sent.returncode}'}")
            continue
        done, why = _send_completion_ok(sent_text, expected_size)
        if done:
            return True, ""
        last_detail = f"安装包传输未完成（{elapsed:.1f}s）：{why}"
        _log(logger, last_detail)
    return False, last_detail


def _verify_on_device(*, port: int, expected_sha: str, expected_size: int,
                      local_bytes: bytes, runner: Callable[..., Any],
                      logger: Callable[[str], None] | None) -> tuple[str, str]:
    """手机端校验：优先 sha256sum，缺命令降级 md5sum / cksum + 字节数。

    返回 (状态, 原因)，状态为：
      - 'ok'           校验通过；
      - 'mismatch'     明确读到手机端有效哈希 / 字节数且确实与服务端不一致（可清理临时文件）；
      - 'disconnected' 重连 3 次仍断连 / 超时，无法完成校验（不得判成校验不一致，不删包）。
    """
    channel = _VerifyChannel(port, runner, logger)

    def shell(command: str) -> Any:
        return channel.shell(command)

    def lost() -> tuple[str, str]:
        return "disconnected", (channel.lost_reason or "hdc 连接中断")

    # 1) sha256sum（首选）
    checked = shell(f"sha256sum {REMOTE_HAP}")
    if checked is None:
        return lost()
    out = _combined(checked)
    if checked.returncode == 0 and not _looks_error(out):
        remote_sha = parse_sha256(out)
        if not remote_sha:
            _log(logger, f"手机端 sha256sum 输出无法解析：{_snippet(out)}")
        elif remote_sha == expected_sha.lower():
            _log(logger, f"手机端 sha256sum 一致：{remote_sha}")
            return "ok", ""
        else:
            return "mismatch", (f"手机端 SHA256 不一致：期望 {expected_sha.lower()[:16]}…，"
                                f"实际 {remote_sha[:16]}…")
    else:
        _log(logger, f"手机端 sha256sum 不可用（rc={checked.returncode}）：{_snippet(out) or '空'}")

    # 2) md5sum 降级（服务端可算出期望 md5）
    md5_checked = shell(f"md5sum {REMOTE_HAP}")
    if md5_checked is None:
        return lost()
    md5_out = _combined(md5_checked)
    if md5_checked.returncode == 0 and not _looks_error(md5_out):
        remote_md5 = parse_md5(md5_out)
        if remote_md5:
            expected_md5 = hashlib.md5(local_bytes).hexdigest()  # noqa: S324 - 仅作兼容校验
            if remote_md5 == expected_md5:
                _log(logger, f"手机端 md5sum 一致：{remote_md5}")
                return "ok", ""
            return "mismatch", (f"手机端 MD5 不一致：期望 {expected_md5[:16]}…，"
                                f"实际 {remote_md5[:16]}…")
    else:
        _log(logger, f"手机端 md5sum 不可用（rc={md5_checked.returncode}）：{_snippet(md5_out) or '空'}")

    # 3) cksum + 字节数双重校验（POSIX，任何 toybox/busybox 都有）
    ck_checked = shell(f"cksum {REMOTE_HAP}")
    if ck_checked is None:
        return lost()
    ck_out = _combined(ck_checked)
    ck_parsed = parse_cksum(ck_out) if ck_checked.returncode == 0 else None
    size_checked = shell(f"stat -c %s {REMOTE_HAP}")
    if size_checked is None:
        return lost()
    size_out = _combined(size_checked)
    remote_size = 0
    if size_checked.returncode == 0 and size_out.strip().isdigit():
        remote_size = int(size_out.strip())
    else:
        wc_checked = shell(f"wc -c < {REMOTE_HAP}")
        if wc_checked is None:
            return lost()
        wc_out = _combined(wc_checked).strip()
        parts = wc_out.split()
        if wc_checked.returncode == 0 and parts and parts[0].isdigit():
            remote_size = int(parts[0])
        else:
            _log(logger, f"手机端 stat/wc 读取字节数失败：{_snippet(size_out)} / {_snippet(wc_out)}")

    if remote_size and remote_size != expected_size:
        return "mismatch", f"手机端文件字节数不符：期望 {expected_size}，实际 {remote_size}"
    if ck_parsed is not None:
        expected_ck = posix_cksum(local_bytes)
        if ck_parsed == expected_ck:
            _log(logger, f"手机端 cksum+字节数一致：crc={ck_parsed[0]} size={ck_parsed[1]}")
            return "ok", ""
        return "mismatch", (f"手机端 cksum 不一致：期望 {expected_ck[0]}/{expected_ck[1]}，"
                            f"实际 {ck_parsed[0]}/{ck_parsed[1]}")
    if remote_size == expected_size:
        # 哈希命令全不可用，只能退到字节数（记录告警但放行，避免误伤）
        _log(logger, f"手机端哈希命令均不可用，仅按字节数放行（{remote_size}B）")
        return "ok", ""

    detail = _snippet(ck_out) or _snippet(out) or "无输出"
    return "mismatch", f"手机端校验失败：{detail}"


def _execute(*, user_id: int, device: dict[str, Any], logger: Callable[[str], None] | None,
             runner: Callable[..., Any]) -> dict[str, Any]:
    """在已持有 _lock 的前提下执行两段式推送。"""
    port = int(device["remote_port"] or 0)
    release = app_release.latest_release()
    version_code = int(release.get("version_code") or 0)
    expected_sha = str(release.get("sha256") or "")
    bundle = str(release.get("bundle_name") or app_release.bundle_name())
    hap = app_release.hap_path()
    expected_size = int(release.get("size_bytes") or 0)
    try:
        local_bytes = hap.read_bytes()
    except OSError as exc:
        return _fail(f"读取本地安装包失败：{type(exc).__name__}: {exc}", version_code, logger)
    if not expected_size:
        expected_size = len(local_bytes)

    app_release.set_upgrade_state("pushing", "正在准备推送", version_code)
    _log(logger, f"开始推送客户端 v{release.get('version_name', '')}"
                 f"（{version_code}），目标 127.0.0.1:{port}，包体 {expected_size}B")

    # 步骤 0：确保 hdc 会话表有该目标（容器重启后 tconn 会话丢失，直接 -t 会 need connect-key）
    connected, connect_err = _ensure_connected(port, runner, logger)
    if not connected:
        return _fail(f"手机端 hdc 连接未就绪：{connect_err}", version_code, logger)

    # 步骤 1：传包（180s 超时 + 完成标记/字节数校验 + 断连自动重传 1 次）
    app_release.set_upgrade_state("pushing", "正在传输安装包到手机", version_code)
    sent_ok, sent_detail = _send_package(port, hap, expected_size, runner, logger)
    if not sent_ok:
        return _fail(sent_detail, version_code, logger)

    # 步骤 2：手机端校验（Gate 14K-A：断连 / 超时自动重连重试，不误判成校验不一致）
    app_release.set_upgrade_state("verifying", "正在校验手机端安装包", version_code)
    status, reason = _verify_on_device(
        port=port, expected_sha=expected_sha, expected_size=expected_size,
        local_bytes=local_bytes, runner=runner, logger=logger,
    )
    if status == "disconnected":
        # 重连 3 次仍断连：明确报「手机连接中断，请稍后重试」，绝不判成校验不一致、不删包
        return _fail(f"手机连接中断，请稍后重试：{reason}", version_code, logger)
    if status != "ok":
        _cleanup(port, runner, logger)
        return _fail(f"手机端安装包校验不一致，已清理临时文件并中止：{reason}",
                     version_code, logger)

    # 步骤 3：脱钩安装（同样对断连 / 超时自动重连后重新下发，最多 3 次）
    app_release.set_upgrade_state("installing", "已校验通过，正在手机本地安装并自动拉起", version_code)
    _log(logger, f"手机端校验通过，下发脱钩安装命令（bundle={bundle}）")
    install_channel = _VerifyChannel(port, runner, logger)
    install = None
    install_failure = ""
    while True:
        try:
            install = runner(detached_install_command(port, bundle), timeout=30.0)
        except Exception as exc:  # noqa: BLE001 - 超时同样按连接中断重连重试
            install = None
            install_failure = f"{type(exc).__name__}: {exc}"
        else:
            install_text = _combined(install)
            if not _is_connection_loss(install_text):
                break
            install_failure = _snippet(install_text)
        if not install_channel.recover(install_failure):
            return _fail(f"手机连接中断，请稍后重试：{install_failure}",
                         version_code, logger)
    if install is None:
        return _fail(f"安装命令下发异常：{install_failure or '无返回'}",
                     version_code, logger)
    install_text = _combined(install)
    if install.returncode != 0 or _looks_error(install_text):
        return _fail(f"安装命令下发失败：{_snippet(install_text) or f'returncode={install.returncode}'}",
                     version_code, logger)

    _log(logger, "已下发脱钩安装命令；等待新版本重连上报心跳确认完成")
    return app_release.get_upgrade_state()


def push_upgrade(*, user_id: int, task: dict[str, Any] | None,
                 logger: Callable[[str], None] | None = None,
                 runner: Callable[..., Any] = _run_hdc) -> dict[str, Any]:
    """同步执行两段式推送（测试与 CLI 用）：tconn → 传包 → 校验 → 脱钩安装。"""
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
    """异步触发：立刻返回 pushing 状态，后台线程执行连接/传包/校验/安装。"""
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


def record_device_version(device_id: int, version_code: int, version_name: str) -> bool:
    """心跳写入设备当前版本，并在需要时推进升级状态为 done。

    Gate 10B：返回「本次心跳是否恰好完成了一次远程升级」（用于触发期望状态对账）。
    """
    code = int(version_code or 0)
    just_completed = False
    if code > 0:
        db.ex(
            "UPDATE devices SET app_version_code = ?, app_version_name = ?,"
            " platform = 'HarmonyOS' WHERE id = ?",
            (code, str(version_name or "")[:32], device_id),
        )
        release = app_release.latest_release()
        latest = int(release.get("version_code") or 0) if release.get("available") else 0
        state = app_release.get_upgrade_state()
        if (state["status"] in {"pushing", "verifying", "installing"} and latest > 0
                and code >= latest):
            app_release.set_upgrade_state("done", "新版本已安装并重新连接", latest)
            just_completed = True
    elif version_name:
        db.ex("UPDATE devices SET app_version_name = ? WHERE id = ?",
              (str(version_name)[:32], device_id))
    return just_completed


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
