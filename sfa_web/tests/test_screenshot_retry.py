"""5G 隧道传输防截断：截图 + 传回 + 解码必须整体重试。"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from sfa_web.adapter.device import Device


# 必须是竖屏：set_screen_size 会拒绝 width >= height 的横屏/正方形图
SCREEN = (64, 128)


def _valid_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", SCREEN, (10, 20, 30)).save(buffer, format="JPEG")
    return buffer.getvalue()


class FakeDevice(Device):
    """把 hdc 命令换成可编排的假实现，只验证 screenshot 的重试语义。"""

    def __init__(self, data_dir: Path, script):
        # 不走真实 __init__：它会校验 hdc/tesseract 可执行文件，
        # 而本用例只验证 screenshot 的重试语义，不需要真实工具。
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.screen_size = None
        self.last_screenshot_timing = None
        self.script = list(script)
        self.calls: list[tuple] = []

    def command(self, *args, **kwargs):
        self.calls.append(args)
        action = self.script.pop(0)
        if isinstance(action, BaseException):
            raise action
        if action == "snapshot":
            return "success"
        if isinstance(action, bytes):
            destination = Path(args[3])
            destination.write_bytes(action)
            return "done"
        raise AssertionError(f"未预期的脚本动作: {action!r}")

    def _interrupted(self) -> bool:
        return False

    def _note(self, message: str) -> None:
        return None


def test_truncated_transfer_is_retried(tmp_path):
    """file recv 只传半截 → 解码抛错 → 整轮重来并最终成功。"""
    device = FakeDevice(tmp_path, [
        "snapshot", b"\xff\xd8\xff\xe0half",          # 半截 JPEG：解码失败
        "snapshot", _valid_jpeg(),                     # 第二次完整
    ])
    shot = device.screenshot("retry_ok")
    assert shot.size == SCREEN
    assert len(device.calls) == 4                   # 两轮 × (截图 + 传回)
    assert device.screen_size == SCREEN


def test_snapshot_failure_is_retried(tmp_path):
    """snapshot_display 抛错同样触发整轮重试。"""
    device = FakeDevice(tmp_path, [
        TimeoutError("snapshot timeout"),
        "snapshot", _valid_jpeg(),
    ])
    shot = device.screenshot("retry_snapshot")
    assert shot.size == SCREEN


def test_three_failures_raise(tmp_path):
    """连续三轮失败必须抛出，不能返回半截图。"""
    device = FakeDevice(tmp_path, [
        "snapshot", b"bad1",
        "snapshot", b"bad2",
        "snapshot", b"bad3",
    ])
    with pytest.raises((OSError, ValueError, RuntimeError)):
        device.screenshot("retry_fail")
    assert len(device.calls) == 6


def test_stops_early_when_interrupted(tmp_path):
    """被中断时不再重试，立刻抛出。"""
    device = FakeDevice(tmp_path, ["snapshot", b"bad"])
    device._interrupted = lambda: True  # type: ignore[assignment]
    with pytest.raises((OSError, ValueError, RuntimeError)):
        device.screenshot("retry_stop")
    assert len(device.calls) == 2
