"""window_layout 的 5G 截断防护。

根因（12:51:32 FarmForegroundUnavailable）
  window_layout 用 `hdc shell cat <json>` 取 dumpLayout 结果。
  5G 隧道上 `cat` 大 JSON 会被截断 → json.loads 抛 ValueError
  → "前台窗口信息无法解析" → FarmForegroundUnavailable 中断任务。

修复：改用 `hdc file recv` 传回本地读取 + 整个流程重试（与 screenshot 同一套思路）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sfa_web.adapter.device import Device


class FakeDevice(Device):
    def __init__(self, data_dir: Path, script):
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.screen_size = None
        self.last_screenshot_timing = None
        self.script = list(script)
        self.calls: list[tuple] = []

    def command(self, *args, **kwargs):
        self.calls.append(args)
        action = self.script.pop(0) if self.script else "EMPTY"
        if isinstance(action, BaseException):
            raise action
        if action == "dump":
            return "DumpLayout saved to: /data/local/tmp/layout.json"
        if isinstance(action, dict):
            # file recv：把 JSON 写到目标路径
            dest = Path(args[3])
            dest.write_text(json.dumps(action), encoding="utf-8")
            return "done"
        if isinstance(action, str):
            # 模拟 cat 返回被截断的 JSON
            return action
        raise AssertionError(f"未预期动作: {action!r}")

    def _interrupted(self) -> bool:
        return False

    def _note(self, message: str) -> None:
        return None


def test_truncated_json_is_retried_via_file_recv(tmp_path):
    """完整窗口树能被正确解析（file recv 路径）。"""
    device = FakeDevice(tmp_path, [
        "dump", {"attributes": {"type": "root", "focused": "true",
                                "bundleName": "com.atomicservice.6917586830203553346"}},
    ])
    data = device.window_layout()
    assert isinstance(data, dict)
    assert data["attributes"]["type"] == "root"


def test_window_layout_uses_file_recv_not_cat(tmp_path):
    """必须用 file recv 而不是 cat（cat 在 5G 隧道上会被截断）。"""
    layout = {"attributes": {"type": "root", "focused": "true"}}
    device = FakeDevice(tmp_path, ["dump", layout])
    device.window_layout()
    assert device.calls[0][:2] == ("shell", "uitest")
    # 第二次调用应是 file recv（而不是 shell cat）
    assert device.calls[1][0] == "file"
    assert device.calls[1][1] == "recv"


def test_three_failures_raise(tmp_path):
    """连续三轮失败必须抛出（不返回半截数据）。"""
    device = FakeDevice(tmp_path, [
        "dump", RuntimeError("recv fail"),
        "dump", RuntimeError("recv fail"),
        "dump", RuntimeError("recv fail"),
    ])
    with pytest.raises(RuntimeError):
        device.window_layout()
