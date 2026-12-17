"""farm_outfit_positions 接线（上游 v0.2.53+ 的视角档案机制）。

为什么需要：
  上游 FarmVision.confirmed_outfit_layout 依赖 device.farm_outfit_positions()。
  没有这个接口时，outfit_positions_provider 为 None，
  confirmed_outfit_layout 直接返回 None，
  confirmed_board 里的视角档案永远不被采用——满作物/视角变化时
  只能靠 ground_match 硬拟合，容易出屏。

上游 app.py 的实现（app.py:444-476）：
  · farm_view_identity()：用 device_fingerprint 得到 sha256 + 屏幕尺寸
  · farm_outfit_positions()：按 `udid:<指纹>` + 尺寸 建 PagePositions('farm_outfits')
"""
from __future__ import annotations

from pathlib import Path

from sfa_web.adapter.device import Device


class FakeDevice(Device):
    def __init__(self, data_dir: Path, fingerprint: str):
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.target = "127.0.0.1:10002"
        self.screen_size = (1280, 2832)
        self._page_positions = {}
        self.log = None
        self._fingerprint = fingerprint
        self.verified_fingerprint = None
        self._outfit_identity = None
        self._farm_outfit_key = None

    def device_fingerprint(self, timeout: float = 4) -> str:
        return self._fingerprint


def test_farm_view_identity_returns_fingerprint_and_size(tmp_path):
    fp = "a" * 64
    device = FakeDevice(tmp_path, fp)
    identity = device.farm_view_identity()
    assert identity == (fp, (1280, 2832))


def test_farm_outfit_positions_uses_udid_key(tmp_path):
    fp = "b" * 64
    device = FakeDevice(tmp_path, fp)
    positions = device.farm_outfit_positions()
    assert positions is not None
    # 上游约定：按 udid:<指纹> + 尺寸 隔离
    assert "farm_outfits" in device._page_positions


def test_farm_outfit_positions_cached_for_same_identity(tmp_path):
    fp = "c" * 64
    device = FakeDevice(tmp_path, fp)
    first = device.farm_outfit_positions()
    second = device.farm_outfit_positions()
    assert first is second


def test_farm_outfit_positions_none_without_identity(tmp_path):
    device = FakeDevice(tmp_path, "not-a-sha256")
    assert device.farm_view_identity() is None
    assert device.farm_outfit_positions() is None
