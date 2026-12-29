"""Gate 21N-fix3：背包关闭 ×/BACK 兜底 + 4×4 网格数字裁剪校准 + 防截断暴跌保护。

覆盖：
  1. 右上角圆形 × 检测（区域内白色像素质心）与兜底坐标 (1094, 595)；
  2. 点击 × 未退出面板时，确认鸿蒙星空独占前台后补发 1 次系统 BACK 并复检成功；
     无法确认前台时绝不盲发 BACK；
  3. 4×4 网格校准区间 (0.105W,0.305H)~(0.895W,0.645H)、白卡片网格自动检测、
     数字 ROI 覆盖底部偏右足够宽度；真实 tesseract 识别 2,409 / 921 / 510；
  4. 暴跌保护：prev=921 → ocr=5 复读仍异常保留原值不覆写；复读恢复则采用复读值；
  5. 跳过格数 > 3 时打印前 4 格卡片坐标与 OCR 原始摘要。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont
from sfa_web import config, db
from sfa_web.farm_core.farm import STAR_BUNDLE
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
REF_W, REF_H = gp.REF_W, gp.REF_H
NOW = 1_800_000_000


def _insert_user(email: str) -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, f"用户-{email[:6]}", version, stamp, stamp, stamp)))


class _Engine:
    def __init__(self, runner, shots):
        self.runner = runner
        self.shots = list(shots)
        self.clicks: list[tuple[int, int]] = []
        self.shot_calls = 0

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _screenshot(self):
        idx = min(self.shot_calls, len(self.shots) - 1)
        self.shot_calls += 1
        return self.shots[idx]


class _OcrDevice:
    """按名称前缀返回固定文本的假 OCR 设备。"""

    def __init__(self, replies: dict[str, str]):
        self.replies = dict(replies)
        self.calls: list[str] = []

    def recognize(self, image, name, language="eng", psm="7", whitelist=None, **kw):
        self.calls.append(str(name))
        for prefix, text in self.replies.items():
            if str(name).startswith(prefix):
                return text
        return ""


class _TesseractDevice:
    """真机等价 OCR：直接调用本机 tesseract（缺二进制时相关用例 skip）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def recognize(self, image, name, language="eng", psm="7", whitelist=None, **kw):
        self.calls.append(str(name))
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            image.save(path)
            args = ["tesseract", path, "stdout", "-l", language, "--psm", psm]
            if whitelist:
                args += ["-c", f"tessedit_char_whitelist={whitelist}"]
            proc = subprocess.run(args, capture_output=True, text=True, timeout=30)
            if proc.returncode:
                return ""
            return proc.stdout or ""
        finally:
            os.unlink(path)


def _cyan_panel() -> Image.Image:
    return Image.new("RGB", (REF_W, REF_H), (36, 186, 222))


def _garden_frame() -> Image.Image:
    return Image.new("RGB", (REF_W, REF_H), (30, 60, 40))


# ================================================================ 1) × 检测与安全 BACK 兜底
def test_gate21nfix3_close_x_detect_and_safe_back_fallback():
    garden = _garden_frame()
    panel = _cyan_panel()
    draw = ImageDraw.Draw(panel)
    cx, cy = 1094, 595
    draw.line((cx - 25, cy - 25, cx + 25, cy + 25), fill=(252, 252, 255), width=8)
    draw.line((cx - 25, cy + 25, cx + 25, cy - 25), fill=(252, 252, 255), width=8)
    # 检测：右上角区域白色像素质心 ≈ × 中心
    hit = bp.locate_backpack_close(panel)
    assert hit["source"] == "detected" and hit["pixels"] >= 25, hit
    assert abs(hit["point"][0] - 1094) <= 6 and abs(hit["point"][1] - 595) <= 6, hit
    # 无 × 的面板 → 兜底 (0.855W, 0.210H) ≈ (1094, 595)
    blank = bp.locate_backpack_close(_cyan_panel())
    assert blank["source"] == "fallback" and blank["point"] == (1094, 595)

    # × 点击后面板仍在 → 前台确认 → 补发 1 次系统 BACK → 复检退出成功
    logs: list[str] = []
    waits: list[float] = []
    back_calls: list[tuple] = []
    device = SimpleNamespace(
        _input=lambda *args, **kw: back_calls.append(tuple(args)),
        foreground_bundles=lambda: {STAR_BUNDLE})
    runner = SimpleNamespace(owner_user_id=1, device=device,
                             log=logs.append, wait=waits.append)
    engine = _Engine(runner, [panel, garden])
    ok = bp._close_backpack(engine, runner, garden, panel=panel)
    assert ok is True
    expected_click = tuple(gp.map_point((1094, 595), (REF_W, REF_H), gp.VIRTUAL_FRAME))
    assert len(engine.clicks) == 1, engine.clicks
    assert all(abs(a - b) <= 3 for a, b in zip(engine.clicks[0], expected_click, strict=True)), \
        (engine.clicks, expected_click)
    assert back_calls == [("keyEvent", "Back")], back_calls
    assert waits == [bp.BACKPACK_CLOSE_SETTLE_SECONDS, bp.BACKPACK_CLOSE_SETTLE_SECONDS]
    assert bp.BACKPACK_CLOSE_SETTLE_SECONDS == 0.9
    joined = "\n".join(logs)
    assert "已确认鸿蒙星空独占前台" in joined and "补发 1 次系统 BACK" in joined

    # 无法确认前台 → 绝不盲发 BACK，如实报告未退出
    logs2: list[str] = []
    back_calls2: list[tuple] = []
    device2 = SimpleNamespace(_input=lambda *args, **kw: back_calls2.append(tuple(args)))
    runner2 = SimpleNamespace(owner_user_id=1, device=device2,
                              log=logs2.append, wait=lambda *_: None)
    engine2 = _Engine(runner2, [panel, panel])
    ok2 = bp._close_backpack(engine2, runner2, garden, panel=panel)
    assert ok2 is False and back_calls2 == []
    assert any("无法确认鸿蒙星空独占前台" in line for line in logs2), logs2
    assert any("关闭背包后" in line or "跳过系统 BACK" in line for line in logs2)


# ================================================================ 2) 4×4 网格校准与自动检测
def test_gate21nfix3_grid_calibration_detection_and_roi():
    # 纯色帧检测不出网格 → 校准归一化区间 (0.105W, 0.305H)~(0.895W, 0.645H)
    g = bp.locate_backpack_grid(_cyan_panel())
    assert g["source"] == "calibrated"
    assert (g["x0"], g["y0"], g["x1"], g["y1"]) == (134, 864, 1146, 1828)
    # 数字 ROI 覆盖格子底部偏右足够宽度（4 位数千位/百位不被裁断）
    box = bp._cell_number_box(0, 0)
    assert box[2] - box[0] >= 180 and box[3] - box[1] >= 75, box
    assert box[2] <= 134 + 253, "右边界应覆盖到格子右缘"
    # 白卡片网格 → 自动检测命中且边界贴近校准区间
    frame = _cyan_panel()
    draw = ImageDraw.Draw(frame)
    for row in range(4):
        for col in range(4):
            x0 = 134 + col * 253 + 8
            y0 = 864 + row * 241 + 8
            draw.rounded_rectangle((x0, y0, x0 + 237, y0 + 225), radius=18,
                                   fill=(246, 249, 253))
    g2 = bp.locate_backpack_grid(frame)
    assert g2["source"] == "detected", g2
    assert abs(g2["x0"] - 134) <= 40 and abs(g2["x1"] - 1146) <= 40
    assert abs(g2["y0"] - 864) <= 60 and abs(g2["y1"] - 1828) <= 60


# ================================================================ 3) 真实 OCR：宽 ROI 读出 2,409 / 921 / 510
@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract 不可用")
def test_gate21nfix3_grid_ocr_reads_wide_numbers(env):
    panel = _cyan_panel()
    draw = ImageDraw.Draw(panel)
    font = None
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if Path(path).is_file():
            font = ImageFont.truetype(path, 48)
            break
    if font is None:
        font = ImageFont.load_default()
    numbers = {0: "2,409", 1: "921", 2: "510"}
    for index, text in numbers.items():
        row, col = divmod(index, 4)
        rect = bp._grid_cell_rect(bp._calibrated_grid(), row, col)
        box = bp._number_box_in_cell(rect)
        center = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
        draw.text(center, text, font=font, fill=(250, 252, 255), anchor="mm",
                  stroke_width=2, stroke_fill=(25, 30, 40))
    device = _TesseractDevice()
    runner = SimpleNamespace(owner_user_id=1, device=device,
                             log=lambda *_: None, wait=lambda *_: None)
    engine = _Engine(runner, [panel])
    codes = bp.unlocked_crop_codes()[:12]
    stocks, raw_diag, cell_frames = bp._collect_grid(engine, runner, panel, codes)
    assert stocks.get(codes[0]) == 2409, (stocks, raw_diag)
    assert stocks.get(codes[1]) == 921, (stocks, raw_diag)
    assert stocks.get(codes[2]) == 510, (stocks, raw_diag)
    assert codes[0] in stocks and len(cell_frames) == 12
    # 白字高光掩码（3×）是首选变体
    assert any(name.startswith("bp_stock_0_0") for name in device.calls), device.calls[:4]


# ================================================================ 4) 防截断暴跌保护
def test_gate21nfix3_plunge_guard_keeps_original(env):
    codes = bp.unlocked_crop_codes()[:12]
    db.ex("UPDATE crop_catalog SET stock_qty = 921 WHERE crop_code = ?", (codes[0],))
    panel = _cyan_panel()
    # 初读 5（疑似截断）：普通 ROI 读 5，扩宽 ROI 仍读 5 → 保留原值不覆写
    device = _OcrDevice({"bp_stock_0_0": "5"})
    runner = SimpleNamespace(owner_user_id=1, device=device,
                             log=lambda *_: None, wait=lambda *_: None)
    engine = _Engine(runner, [panel])
    stocks, _raw_diag, cell_frames = bp._collect_grid(engine, runner, panel, codes)
    assert stocks == {codes[0]: 5}, stocks
    assert bp.is_stock_plunge(921, 5) is True
    assert bp.is_stock_plunge(49, 5) is False and bp.is_stock_plunge(921, 200) is False

    logs: list[str] = []
    runner2 = SimpleNamespace(owner_user_id=1,
                              device=_OcrDevice({"bp_stock_0_0": "5"}),
                              log=logs.append, wait=lambda *_: None)
    guarded = bp._guard_stock_plunge(runner2, dict(stocks), codes, cell_frames)
    assert codes[0] not in guarded, guarded
    assert any("疑似截断暴跌" in line and "保留原值不覆写" in line for line in logs), logs

    # 扩宽 ROI 复读恢复 921 → 采用复读值
    logs2: list[str] = []
    runner3 = SimpleNamespace(owner_user_id=1,
                              device=_OcrDevice({"bp_stock_0_0": "5",
                                                 "bp_stock_wide_0_0": "921"}),
                              log=logs2.append, wait=lambda *_: None)
    guarded2 = bp._guard_stock_plunge(runner3, dict(stocks), codes, cell_frames)
    assert guarded2.get(codes[0]) == 921, guarded2
    assert any("已采用复读值" in line for line in logs2), logs2

    # 非暴跌（prev=5 新=5）不触发保护
    db.ex("UPDATE crop_catalog SET stock_qty = 5 WHERE crop_code = ?", (codes[0],))
    logs3: list[str] = []
    runner4 = SimpleNamespace(owner_user_id=1,
                              device=_OcrDevice({"bp_stock_0_0": "5"}),
                              log=logs3.append, wait=lambda *_: None)
    stocks3, _d, _cf = bp._collect_grid(engine, runner4, panel, codes)
    guarded3 = bp._guard_stock_plunge(runner4, stocks3, codes, cell_frames)
    assert guarded3.get(codes[0]) == 5
    assert not any("疑似截断暴跌" in line for line in logs3), logs3
    db.ex("UPDATE crop_catalog SET stock_qty = 0 WHERE crop_code = ?", (codes[0],))


# ================================================================ 5) 跳过格数 > 3 打印前 4 格诊断
def test_gate21nfix3_skip_diag_log_when_over_three(env):
    uid = _insert_user("g21nfix3-diag@example.com")
    garden = _garden_frame()
    panel = Image.new("RGB", (REF_W, REF_H), (235, 240, 248))

    class _DiagDevice:
        """前 16 次 bp_stock 调用按格子名返回（第二页调用一律空，避免重读干扰）。"""

        def __init__(self) -> None:
            self.stock_calls = 0

        def recognize(self, image, name, language="eng", psm="7", whitelist=None, **kw):
            name = str(name)
            if name == "bp_title_raw_p7":
                return "我的背包"
            if name.startswith("bp_stock"):
                self.stock_calls += 1
                if self.stock_calls <= 16:
                    return {"bp_stock_0_0": "2,409",
                            "bp_stock_0_1": "921"}.get(name, "")
                return ""
            return ""

    logs: list[str] = []
    waits: list[float] = []
    device = _DiagDevice()
    runner = SimpleNamespace(owner_user_id=uid, device=device,
                             log=logs.append, wait=waits.append)
    engine = _Engine(runner, [panel, garden])
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is True, logs
    joined = "\n".join(logs)
    assert f"更新 2 种，跳过 {result['skipped']} 格" in joined, logs
    assert result["skipped"] > 3
    assert "前 4 格卡片坐标与 OCR 原始摘要" in joined, logs
    assert "格1@(" in joined and "格4@(" in joined, logs
    assert "OCR='2,409'" in joined and "OCR='921'" in joined, logs
