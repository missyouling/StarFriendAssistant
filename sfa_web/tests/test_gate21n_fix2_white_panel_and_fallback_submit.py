"""Gate 21N-fix2：白字青底「我的背包」面板识别 + 订单回落槽位自提交豁免。

覆盖：
  1. 亮青蓝底纯白字高光掩码：氰蓝底转白、白字转黑，2× 放大；
  2. 标题区白字掩码 OCR 命中「我的背包」，标签区白字掩码 OCR 命中「拥有道具」；
  3. OCR 全失败时，帧差 >=30 + 4×4 卡片网格/关闭按钮 × 特征辅助确认面板已打开；
  4. 本轮有成功提交时，原到期/ready 槽位回落显示 05:59:58 豁免 order_time_jump；
     本轮无提交时同一后跳仍判定人为介入置脏。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw
from sfa_web import config, db
from sfa_web.farm_core import garden_orders as go
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
REF_W, REF_H = gp.REF_W, gp.REF_H


def _insert_user(email: str) -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, f"用户-{email[:6]}", version, stamp, stamp, stamp)))


class _WhitePanelDevice:
    """模拟实机：常规灰度/反相只出乱码，纯白掩码变体才识别出标题/标签白字。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def recognize(self, image, name, language="chi_sim", psm="7", whitelist=None,
                  *, tsv=False, **kw):
        self.calls.append(str(name))
        name = str(name)
        if "white" not in name:
            return "- yi" if name.startswith(("bp_title", "bp_tab")) else ""
        if name.startswith("bp_title"):
            return "我的背包"
        if name.startswith("bp_tab"):
            return "拥有道具"
        return ""


class _TabsOnlyDevice(_WhitePanelDevice):
    def recognize(self, image, name, language="chi_sim", psm="7", whitelist=None,
                  *, tsv=False, **kw):
        self.calls.append(str(name))
        name = str(name)
        if "white" in name and name.startswith("bp_tab"):
            return "我的花朵"
        if name.startswith(("bp_title", "bp_tab")):
            return "- yO"
        return ""


def _cyan_panel_frame() -> Image.Image:
    frame = Image.new("RGB", (REF_W, REF_H), (36, 186, 222))
    draw = ImageDraw.Draw(frame)
    # 标题区与标签区画白色字块（命中新 ROI：y .145~.205H / .235~.290H）
    for (x0, y0, x1, y1) in (
        (420, 470, 860, 520),   # 标题白字带
        (220, 700, 520, 745),   # 标签白字带
        (700, 700, 1000, 745),
    ):
        draw.rectangle((x0, y0, x1, y1), fill=(250, 252, 255))
    return frame


# ================================================================ 1) 白字高光掩码
def test_gate21nfix2_white_text_mask_on_cyan_background():
    crop = Image.new("RGB", (400, 120), (36, 186, 222))
    draw = ImageDraw.Draw(crop)
    draw.rectangle((40, 40, 150, 70), fill=(250, 252, 255))
    draw.rectangle((220, 45, 330, 75), fill=(248, 250, 255))
    mask = bp.prepare_white_text_mask(crop)
    assert mask.mode == "L"
    # 2× 放大 + 四周 16px 白边
    assert mask.size == (400 * 2 + 32, 120 * 2 + 32)
    hist = mask.histogram()
    total = mask.width * mask.height
    black = sum(hist[:64])
    white = sum(hist[200:])
    # 白字像素转为黑字，青底与边框转换为白底
    assert black > 0 and black < total * 0.25, (black, total)
    assert white > total * 0.75, (white, total)
    # 青色底像素（上方空白区）必须转为白底
    assert mask.getpixel((20, 20)) > 200
    # 纯白文字核心区必须转为黑字
    assert mask.getpixel((150, 110)) < 64


# ================================================================ 2) 白字掩码 OCR 命中标题 / 标签
def test_gate21nfix2_inspect_panel_white_ocr_hits_title_and_tabs():
    frame = _cyan_panel_frame()
    # 新 ROI 必须覆盖实机标题/标签带
    assert bp.BACKPACK_TITLE_BOX == (282, 411, 998, 581)
    assert bp.BACKPACK_TAB_BOX == (102, 666, 1178, 821)
    dev = _WhitePanelDevice()
    runner = SimpleNamespace(device=dev)
    info = bp.inspect_backpack_panel(runner, frame)
    assert info["open"] is True and info["keyword"] == "我的背包", info
    assert info["region"] == "title" and "white" in info["source"], info
    assert any("white" in src and "我的背包" in text for src, text in info["white_texts"])
    assert all(not src.startswith("title:raw") for src, _ in info["white_texts"])
    # 标题全乱码时，标签区白字掩码兜底命中「拥有道具 / 我的花朵」
    dev2 = _TabsOnlyDevice()
    info2 = bp.inspect_backpack_panel(SimpleNamespace(device=dev2), frame)
    assert info2["open"] is True and info2["keyword"] == "我的花朵"
    assert info2["region"] == "tabs" and "white" in info2["source"]
    assert any("white" in src and "我的花朵" in text for src, text in info2["white_texts"])
    # 诊断结构保留两区白字掩码 OCR 文本
    assert any("white" in src for src, _ in info["white_texts"])


# ================================================================ 3) 帧差 + 网格/关闭按钮辅助验证
class _BlankDevice:
    def recognize(self, image, name, language="chi_sim", psm="7", whitelist=None, **kw):
        return ""


def _structured_panel_frame() -> Image.Image:
    frame = Image.new("RGB", (REF_W, REF_H), (36, 186, 222))
    draw = ImageDraw.Draw(frame)
    # 4×4 卡片网格（每格含高对比图案，16 格全部有纹理）
    mx0, my0 = int(0.03 * REF_W), int(0.18 * REF_H)
    mx1, my1 = int(0.97 * REF_W), int(0.84 * REF_H)
    cell_w = (mx1 - mx0) // 4
    cell_h = (my1 - my0) // 4
    for row in range(4):
        for col in range(4):
            x0 = mx0 + col * cell_w + 12
            y0 = my0 + row * cell_h + 12
            x1 = mx0 + (col + 1) * cell_w - 12
            y1 = my0 + (row + 1) * cell_h - 12
            fill = (245, 245, 250) if (row + col) % 2 == 0 else (30, 40, 70)
            draw.rectangle((x0, y0, x1, y1), fill=fill)
            draw.rectangle((x0 + 18, y0 + 18, x1 - 18, y0 + 52), fill=(220, 40, 90))
            draw.rectangle((x0 + 18, y1 - 46, x0 + 90, y1 - 14), fill=(20, 160, 70))
    # 右上角关闭按钮 ×（白色交叉线，实机 ≈ (1094, 595)）
    cx, cy = 1094, 595
    draw.line((cx - 22, cy - 22, cx + 22, cy + 22), fill=(252, 252, 255), width=6)
    draw.line((cx - 22, cy + 22, cx + 22, cy - 22), fill=(252, 252, 255), width=6)
    return frame


def test_gate21nfix2_inspect_panel_auxiliary_delta_and_structure():
    garden = Image.new("RGB", (REF_W, REF_H), (32, 64, 40))
    panel = _structured_panel_frame()
    runner = SimpleNamespace(device=_BlankDevice())
    structure = bp._backpack_panel_structure(panel)
    assert structure["ok"] is True and structure["grid"] is True, structure
    assert structure["close"] is True, structure
    delta = gp._frame_delta(panel, garden)
    assert delta >= bp.BACKPACK_PANEL_AUX_DELTA_MIN
    info = bp.inspect_backpack_panel(runner, panel, garden_frame=garden)
    assert info["open"] is True and info["keyword"] == "structure"
    assert info["source"] == "auxiliary" and info["region"] == "frame"
    assert info["white_texts"] == []
    # 未提供花园帧时不启用辅助验证 → 仍返回未打开
    alone = bp.inspect_backpack_panel(runner, panel)
    assert alone["open"] is False
    # 纯色浅面板（无网格/无关闭按钮结构）即便帧差显著也不得误判打开
    solid = Image.new("RGB", (REF_W, REF_H), (235, 240, 248))
    wrong = bp.inspect_backpack_panel(runner, solid, garden_frame=garden)
    assert wrong["open"] is False


# ================================================================ 4) 回落槽位自提交豁免 order_time_jump
def test_gate21nfix2_fallback_slot_exempts_order_time_jump_when_submitted(env):
    uid = _insert_user("g21nfix2-order@example.com")
    now = int(time.time())
    logs: list[str] = []
    orders = go.GardenOrders.__new__(go.GardenOrders)
    orders.runner = SimpleNamespace(log=logs.append)
    # 槽位 4 原到期时间已过（提交前已到期）；游戏把到期槽位置顶提交后回落显示 05:59:58
    orders.read_slot_timer = lambda _frame, _box: (21598, "05:59:58")
    digital_twin.upsert_order_slot(uid, 4, {
        "status": "refreshing", "ready_at": now - 120,
        "slot_box_json": {"row_y": 1503}})
    digital_twin.clear_stock_dirty(uid)
    obs_slot4 = {"status": "refreshing", "y": 1503, "timer_box": (1, 1, 2, 2)}
    # 本轮已成功提交 1 单，但点击坐标是置顶后的槽位 1 行（y=874），与槽位 4 行号不同
    orders._twin_process_slot(uid, digital_twin, 4, obs_slot4, None,
                              allow_submit=False, submitted_ys=[874],
                              submitted_count=1)
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is False and state["reason"] == "", state
    joined = "\n".join(logs)
    assert "提交成功后回读到新倒计时 05:59:58" in joined, logs
    assert "本轮自提交回落" in joined and "人为介入" not in joined
    slot4 = digital_twin.get_order_slot(uid, 4)
    box4 = (json.loads(slot4["slot_box_json"])
            if isinstance(slot4["slot_box_json"], str) else slot4["slot_box_json"])
    assert box4.get("submitted") is True and box4.get("submitted_fallback") is True
    assert slot4["ready_at"] >= now + 21590

    # 原状态 ready 的槽位同样豁免 order_ready_to_cooldown（本轮有提交）
    logs.clear()
    digital_twin.upsert_order_slot(uid, 2, {
        "status": "ready", "ready_at": now - 30,
        "slot_box_json": {"row_y": 1189}})
    digital_twin.clear_stock_dirty(uid)
    obs_ready = {"status": "refreshing", "y": 1189, "timer_box": (1, 1, 2, 2)}
    orders._twin_process_slot(uid, digital_twin, 2, obs_ready, None,
                              allow_submit=False, submitted_ys=[],
                              submitted_count=1)
    assert digital_twin.stock_dirty_state(uid)["dirty"] is False
    assert "人为介入" not in "\n".join(logs)

    # 本轮没有成功提交时，同一回落后跳仍必须判定人为介入并置脏
    logs.clear()
    digital_twin.upsert_order_slot(uid, 3, {
        "status": "refreshing", "ready_at": now - 120,
        "slot_box_json": {"row_y": 1817}})
    digital_twin.clear_stock_dirty(uid)
    obs_ext = {"status": "refreshing", "y": 1817, "timer_box": (1, 1, 2, 2)}
    orders._twin_process_slot(uid, digital_twin, 3, obs_ext, None,
                              allow_submit=False, submitted_ys=[],
                              submitted_count=0)
    state3 = digital_twin.stock_dirty_state(uid)
    assert state3["dirty"] is True and state3["reason"] == "order_time_jump", state3
    assert any("人为介入（order_time_jump）" in line for line in logs), logs
