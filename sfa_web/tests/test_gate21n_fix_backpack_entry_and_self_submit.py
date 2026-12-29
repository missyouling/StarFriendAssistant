"""Gate 21N-fix：背包底栏入口自适应定位 + 本轮自提交订单不误报 order_time_jump。

覆盖：
  1. 底栏区域（y∈[0.84H,0.98H], x∈[0.50W,0.95W]）模板匹配命中已有背包图标样本 → 图标中心；
  2. 无模板/未命中时底栏 OCR 定位「背包」文字上方图标中心；
  3. 定位未命中 → 修正兜底归一化坐标 (0.75W, 0.90H) = (960, 2549)；点击后帧差 <5.0 →
     上移 35px 微调重试 1 次并成功打开面板；
  4. 本轮机器人刚提交过的订单槽位回读新倒计时跳过 order_time_jump；非本轮提交槽位后跳仍置脏。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from sfa_web import config, db
from sfa_web.farm_core import garden_orders as go
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
NOW = 1_800_000_000


def _insert_user(email: str) -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, f"用户-{email[:6]}", version, stamp, stamp, stamp)))


class _OcrDevice:
    def __init__(self, replies: dict[str, str]):
        self.replies = dict(replies)
        self.calls: list[tuple[str, bool]] = []

    def recognize(self, image, name, language="chi_sim", psm="7", whitelist=None,
                  *, tsv=False, **kw):
        self.calls.append((str(name), bool(tsv)))
        for prefix, text in self.replies.items():
            if str(name).startswith(prefix):
                return text
        return ""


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


# ================================================================ 1) 模板匹配底栏背包图标
def test_gate21n_fix_backpack_entry_template_locates_icon_center():
    template = Image.open(WEB / "assets" / "orders" / "backpack.png").convert("RGB")
    frame = Image.new("RGB", (gp.REF_W, gp.REF_H), (38, 78, 52))
    # 模板坐标系 630×1422 → 屏幕 1280×2832；贴到归一化 (960, 2550) 图标中心
    tw = round(template.width * gp.REF_W / bp.BACKPACK_TEMPLATE_REF[0])
    th = round(template.height * gp.REF_H / bp.BACKPACK_TEMPLATE_REF[1])
    pasted = template.resize((tw, th), Image.Resampling.BILINEAR)
    left, top = 960 - tw // 2, 2550 - th // 2
    frame.paste(pasted, (left, top))
    runner = SimpleNamespace(device=SimpleNamespace())
    entry = bp.locate_backpack_entry(runner, frame)
    assert entry["source"] == "template" and entry["found"] is True, entry
    assert entry["score"] >= bp.BACKPACK_TEMPLATE_THRESHOLD, entry
    px, py = entry["point"]
    assert abs(px - 960) <= 4 and abs(py - 2550) <= 4, entry
    # 搜索区域严格位于底栏：y ∈ [0.84H, 0.98H]，x ∈ [0.50W, 0.95W]
    x0, y0, x1, y1 = entry["region"]
    assert x0 >= int(bp.BACKPACK_BAR_REGION_RATIO[0] * gp.REF_W)
    assert x1 <= int(round(bp.BACKPACK_BAR_REGION_RATIO[2] * gp.REF_W))
    assert y0 >= int(bp.BACKPACK_BAR_REGION_RATIO[1] * gp.REF_H)
    assert y1 <= int(round(bp.BACKPACK_BAR_REGION_RATIO[3] * gp.REF_H))


# ================================================================ 2) 底栏 OCR 定位「背包」文字上方图标中心
def test_gate21n_fix_backpack_entry_ocr_locates_icon_above_label():
    frame = Image.new("RGB", (gp.REF_W, gp.REF_H), (38, 78, 52))
    x0 = int(round(bp.BACKPACK_BAR_REGION_RATIO[0] * gp.REF_W))
    y0 = int(round(bp.BACKPACK_BAR_REGION_RATIO[1] * gp.REF_H))
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t280\t300\t80\t40\t93.0\t背包\n"
    )
    device = _OcrDevice({"bp_entry_ocr": tsv})
    runner = SimpleNamespace(device=device)
    entry = bp.locate_backpack_entry(runner, frame)
    assert entry["source"] == "ocr" and entry["found"] is True, entry
    assert entry["ocr_text"] == "背包"
    # 文字框中心 x = x0 + 280 + 80/2 = 960；图标中心在文字上沿上方 2.4% 屏高
    assert entry["point"][0] == x0 + 320
    expected_y = y0 + 300 - int(round(bp.BACKPACK_OCR_ICON_OFFSET_RATIO * gp.REF_H))
    assert entry["point"][1] == expected_y
    assert entry["point"][1] < y0 + 300, "图标中心必须位于「背包」文字上方"
    assert entry["box"][0] == x0 + 280 and entry["box"][1] == y0 + 300
    assert any(name.startswith("bp_entry_ocr") and tsv_flag
               for name, tsv_flag in device.calls), device.calls


# ================================================================ 3) 兜底坐标 + 点空上移 35px 重试
def test_gate21n_fix_backpack_fallback_coordinate_and_click_retry(env, monkeypatch):
    uid = _insert_user("g21nfix-backpack@example.com")
    garden = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    panel = Image.new("RGB", (gp.REF_W, gp.REF_H), (235, 240, 248))
    logs: list[str] = []
    waits: list[float] = []
    # 空 OCR → 模板在纯色花园帧无命中 → 归一化兜底 (0.75W, 0.90H) = (960, 2549)
    device = _OcrDevice({"bp_title": "我的背包"})
    runner = SimpleNamespace(owner_user_id=uid, device=device, log=logs.append,
                             wait=waits.append)
    entry = bp.locate_backpack_entry(runner, garden)
    assert entry["source"] == "fallback" and entry["found"] is False
    assert entry["point"] == (960, 2549), entry
    assert bp.BACKPACK_FALLBACK_RATIO == (0.75, 0.90)

    # 首次点击后帧差 0（仍是花园帧）→ 判定点空，图标中心上移 35px 重试一次 → 打开面板成功
    monkeypatch.setattr(bp, "unlocked_crop_codes", lambda: ["C01"])
    monkeypatch.setattr(bp, "_collect_grid", lambda *a, **k: ({"C01": 42}, [], {}))
    monkeypatch.setattr(bp, "_close_backpack", lambda *a, **k: True)
    engine = _Engine(runner, [garden, panel, panel, panel])
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is True, logs
    expected_first = tuple(gp.map_point((960, 2549), (gp.REF_W, gp.REF_H),
                                        gp.VIRTUAL_FRAME))
    expected_retry = tuple(gp.map_point((960, 2514), (gp.REF_W, gp.REF_H),
                                         gp.VIRTUAL_FRAME))
    assert engine.clicks == [expected_first, expected_retry], engine.clicks
    assert waits[:2] == [1.4, 1.4], waits
    joined = "\n".join(logs)
    assert "疑似未点中" in joined and "上移 35px 重试一次" in joined, logs
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"]) == 42


# ================================================================ 4) 自提交槽位跳过 order_time_jump 误报
def test_gate21n_fix_self_submitted_slot_skips_order_time_jump(env):
    uid = _insert_user("g21nfix-order@example.com")
    now = int(time.time())
    logs: list[str] = []
    orders = go.GardenOrders.__new__(go.GardenOrders)
    orders.runner = SimpleNamespace(log=logs.append)
    orders.read_slot_timer = lambda _frame, _box: (600, "00:10:00")

    # 槽位 2 原到期 now+100；本轮刚由机器人提交（clicked_y=874）→ 回读 600 秒后（后跳 >180s）
    digital_twin.upsert_order_slot(uid, 2, {
        "status": "refreshing", "ready_at": now + 100,
        "slot_box_json": {"row_y": 874}})
    digital_twin.clear_stock_dirty(uid)
    obs_self = {"status": "refreshing", "y": 874, "timer_box": (1, 1, 2, 2)}
    orders._twin_process_slot(uid, digital_twin, 2, obs_self, None,
                              allow_submit=False, submitted_ys=[874])
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is False and state["reason"] == "", state
    joined = "\n".join(logs)
    assert "提交成功后回读到新倒计时 00:10:00" in joined, logs
    assert "人为介入" not in joined
    slot = digital_twin.get_order_slot(uid, 2)
    assert slot is not None and slot.get("ready_at", 0) >= now + 590

    # 非本轮提交的槽位同样后跳 → 仍判定人为介入并置脏（不得误伤有效信号）
    logs.clear()
    digital_twin.upsert_order_slot(uid, 3, {
        "status": "refreshing", "ready_at": now + 100,
        "slot_box_json": {"row_y": 1189}})
    digital_twin.clear_stock_dirty(uid)
    obs_other = {"status": "refreshing", "y": 1189, "timer_box": (1, 1, 2, 2)}
    orders._twin_process_slot(uid, digital_twin, 3, obs_other, None,
                              allow_submit=False, submitted_ys=[874])
    state2 = digital_twin.stock_dirty_state(uid)
    assert state2["dirty"] is True and state2["reason"] == "order_time_jump", state2
    assert any("人为介入（order_time_jump）" in line for line in logs), logs
    # 本轮已提交过的槽位在提交后的刷新中保持 submitted 标记
    slot2 = digital_twin.get_order_slot(uid, 2)
    box2 = (json.loads(slot2["slot_box_json"])
            if isinstance(slot2["slot_box_json"], str) else slot2["slot_box_json"])
    assert box2.get("submitted") is True
