"""极速热修：hdc tconn 瞬态失败/守护进程异常退出恢复 + 错误详情防吞。

真实线上：
  - `hdc tconn 127.0.0.1:10002` 在 0 秒内以空输出失败，旧 command() 只报
    `RuntimeError: hdc 命令失败`；
  - 冷启动/手机重绑瞬间 CLI 会返回 `[Fail]Connect failed`，但后台握手稍后完成，
    立即重试 tconn 或 `hdc start` 后即可恢复。
"""
from __future__ import annotations

import os
import threading

import pytest
from sfa_web.adapter import device as device_module
from sfa_web.adapter.device import Device, HdcServerUnavailable


def _bare_device() -> Device:
    device = object.__new__(Device)
    device.hdc = "/bin/sh"
    device.target = None
    device.address = ""
    device.lock = threading.RLock()
    device._children = set()
    device.stop = threading.Event()
    device.env = dict(os.environ)
    device.log = None
    return device


class _TconnDevice(Device):
    def __init__(self, script):
        self.address = "127.0.0.1:10002"
        self.target = None
        self.screen_size = None
        self._page_positions = {}
        self.stop = threading.Event()
        self.script = list(script)
        self.calls: list[tuple] = []
        self.notes: list[str] = []

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        action = args[0]
        if action == "tconn":
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if action == "start":
            return ""
        if action == "shell":
            return "ok"
        if action == "list":
            return "127.0.0.1:10002"
        raise AssertionError(f"未预期命令：{args!r}")

    def _note(self, text: str) -> None:
        self.notes.append(text)


# ================================================================ 1) command() 保留真实 rc / stdout / stderr
def test_command_failure_includes_returncode_stdout_and_stderr():
    device = _bare_device()
    with pytest.raises(RuntimeError) as excinfo:
        device.command(
            "-c", "printf 'out-detail\\n'; printf 'err-detail\\n' >&2; exit 7",
            executable="/bin/sh", _retry=False,
        )
    message = str(excinfo.value)
    assert "hdc 命令失败" in message
    assert "rc=7" in message
    assert "out-detail" in message
    assert "err-detail" in message
    assert "stdout=" in message and "stderr=" in message


def test_command_empty_output_still_reports_returncode_and_empty_markers():
    """空输出崩溃/非零退出不再只剩一句「hdc 命令失败」。"""
    device = _bare_device()
    with pytest.raises(RuntimeError) as excinfo:
        device.command("-c", "exit 9", executable="/bin/sh", _retry=False)
    message = str(excinfo.value)
    assert "rc=9" in message
    assert "stdout=<空>" in message and "stderr=<空>" in message


def test_connect_server_failed_in_stderr_keeps_signal_and_details():
    device = _bare_device()
    with pytest.raises(HdcServerUnavailable) as excinfo:
        device.command(
            "-c", "printf 'Connect server failed\\n' >&2", executable="/bin/sh", _retry=False,
        )
    message = str(excinfo.value)
    assert "Connect server failed" in message
    assert "stderr=" in message
    assert "rc=0" in message


# ================================================================ 2) tconn 有限次退避重试 + hdc start 恢复
def test_connect_retries_tconn_with_hdc_start_after_fail_connect(monkeypatch):
    monkeypatch.setattr(device_module, "TCONN_RETRY_BACKOFF", (0.0, 0.0, 0.0))
    first = RuntimeError(
        "hdc 命令失败（rc=0，cmd=tconn 127.0.0.1:10002，"
        "stdout=[Fail]Connect failed，stderr=<空>）"
    )
    device = _TconnDevice([first, "[Info]Target is connected, repeat operation"])
    assert device.connect(verify_screenshot=False) == "127.0.0.1:10002"
    kinds = [call[0] for call in device.calls]
    assert kinds[:4] == ["tconn", "start", "tconn", "shell"]
    assert any("hdc start" in note for note in device.notes)
    assert any("tconn 失败（第 1/" in note for note in device.notes)


def test_connect_retries_tconn_after_empty_crash_and_recovers_daemon(monkeypatch):
    monkeypatch.setattr(device_module, "TCONN_RETRY_BACKOFF", (0.0, 0.0))
    crash = RuntimeError(
        "hdc 命令失败（rc=-11(SIGSEGV)，cmd=tconn 127.0.0.1:10002，"
        "stdout=<空>，stderr=<空>）"
    )
    device = _TconnDevice([crash, ""])
    assert device.connect(verify_screenshot=False) == "127.0.0.1:10002"
    kinds = [call[0] for call in device.calls]
    assert kinds[:4] == ["tconn", "start", "tconn", "shell"]


def test_connect_tconn_retries_are_finite_and_report_last_detail(monkeypatch):
    monkeypatch.setattr(device_module, "TCONN_RETRY_BACKOFF", (0.0, 0.0))
    detail = (
        "hdc 命令失败（rc=7，cmd=tconn 127.0.0.1:10002，"
        "stdout=<空>，stderr=Connect failed）"
    )
    device = _TconnDevice([RuntimeError(detail), RuntimeError(detail), RuntimeError(detail)])
    with pytest.raises(RuntimeError) as excinfo:
        device.connect(verify_screenshot=False)
    message = str(excinfo.value)
    assert "tconn 连接隧道失败（已尝试 3 次）" in message
    assert "rc=7" in message and "stderr=Connect failed" in message
    kinds = [call[0] for call in device.calls]
    assert kinds.count("tconn") == 3
    assert kinds.count("start") == 2
