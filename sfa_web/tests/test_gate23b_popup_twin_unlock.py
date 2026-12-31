"""Gate 23B：弹窗花名识别同步数字孪生 + 新作物自动解锁（弹窗/背包双通道）+ 策略立即重算 + 前端兜底。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import crop_names, plot_popup
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin, planting_policy

WEB = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000


def _insert_user(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    if row:
        return int(row["id"])
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, email.split("@")[0], version, stamp, stamp, stamp)))


def _client_as(app, uid: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return client


def _set_plot(uid: int, plot_no: int, state: str, crop_code: str = "",
              *, mature_at: int | None = None) -> None:
    fields: dict[str, object] = {"state": state, "crop_code": crop_code,
                                 "data_source": "server_planted"}
    if mature_at is not None:
        fields["mature_at"] = mature_at
    digital_twin.update_plot(uid, plot_no, fields)


def _plot_row(uid: int, plot_no: int) -> dict:
    return db.q1("SELECT * FROM plot_twin_state WHERE user_id = ? AND plot_no = ?",
                 (uid, plot_no))


class _PopupDevice:
    """假 OCR 设备：recognize_detailed 固定返回花名文本与置信度。"""

    def __init__(self, text: str, confidence: float):
        self.text = text
        self.confidence = confidence
        self.calls: list[str] = []

    def recognize_detailed(self, image, name, language="chi_sim", psm="7",
                           whitelist=None, *, tsv=False, single_line=False, timeout=30):
        self.calls.append(name)
        text = self.text
        return {"text": text, "confidence": self.confidence,
                "lines": [{"text": text, "confidence": self.confidence}],
                "engine": "rapidocr", "elapsed_ms": 10.0, "fallback_reason": ""}


# ================================================================ 1) 花名表与模糊匹配
def test_gate23b_crop_names_match_and_catalog_consistency():
    assert tuple(
        (code, name) for code, name, *_ in digital_twin.CROP_SEEDS) == crop_names.STANDARD_CROPS
    exact = crop_names.match_crop_name("红色时光珀")
    assert exact["crop_code"] == "C12" and exact["exact"] is True and exact["score"] == 1.0
    spaced = crop_names.match_crop_name(" 红 色 时 光 珀 ")
    assert spaced["crop_code"] == "C12"
    legacy = crop_names.match_crop_name("红色蝴蝶花（暂名）")
    assert legacy["crop_code"] == "C12"
    noisy = crop_names.match_crop_name("红色时光珀成长期")
    assert noisy["crop_code"] == "C12"
    fuzzy = crop_names.match_crop_name("红色时光")
    assert fuzzy["crop_code"] == "C12" and fuzzy["score"] >= crop_names.DEFAULT_MIN_SCORE
    assert crop_names.match_crop_name("")["crop_code"] == ""
    assert crop_names.match_crop_name("完全无关的文字")["crop_code"] == ""


# ================================================================ 2) 弹窗花名本地 OCR
class _DetPopupDevice:
    """模拟真机 RapidOCR 完整检测：整块置信度被噪声行拉低，但花名所在行高置信。"""

    def __init__(self):
        self.single_line_flags: list[bool] = []

    def recognize_detailed(self, image, name, language="chi_sim", psm="7",
                           whitelist=None, *, tsv=False, single_line=False, timeout=30):
        self.single_line_flags.append(bool(single_line))
        lines = [{"text": "花园订单", "confidence": 0.31},
                 {"text": "粉色筑梦花", "confidence": 0.96},
                 {"text": "幼苗期", "confidence": 0.92}]
        return {"text": "\n".join(x["text"] for x in lines), "confidence": 0.31,
                "lines": lines, "engine": "rapidocr", "elapsed_ms": 20.0,
                "fallback_reason": ""}


def test_gate23b_plot_popup_uses_full_detection_and_line_confidence():
    frame = Image.new("RGB", (1280, 2832), (240, 232, 210))
    dev = _DetPopupDevice()
    result = plot_popup.read_popup_crop_name(
        SimpleNamespace(device=dev), frame, catalog=list(crop_names.STANDARD_CROPS))
    assert result["accepted"] is True and result["crop_code"] == "C05"
    assert result["name"] == "粉色筑梦花" and result["confidence"] == pytest.approx(0.96)
    assert dev.single_line_flags and all(flag is False for flag in dev.single_line_flags)


def test_gate23b_plot_popup_reads_local_ocr_variants():
    frame = Image.new("RGB", (1280, 2832), (240, 232, 210))
    catalog = list(crop_names.STANDARD_CROPS)
    runner = SimpleNamespace(device=_PopupDevice("红色时光珀", 0.96))
    result = plot_popup.read_popup_crop_name(runner, frame, catalog=catalog)
    assert result["accepted"] is True and result["crop_code"] == "C12"
    assert result["name"] == "红色时光珀" and result["confidence"] == pytest.approx(0.96)
    assert result["reason"] == ""

    low = plot_popup.read_popup_crop_name(
        SimpleNamespace(device=_PopupDevice("红色时光珀", 0.55)), frame, catalog=catalog)
    assert low["accepted"] is False and low["reason"] == "low_confidence"

    miss = plot_popup.read_popup_crop_name(
        SimpleNamespace(device=_PopupDevice("成长期", 0.97)), frame, catalog=catalog)
    assert miss["accepted"] is False and miss["reason"] == "no_match"

    empty = plot_popup.read_popup_crop_name(
        SimpleNamespace(device=_PopupDevice("", 0.0)), frame, catalog=catalog)
    assert empty["accepted"] is False and empty["reason"] == "ocr_empty"

    no_dev = plot_popup.read_popup_crop_name(SimpleNamespace(), frame, catalog=catalog)
    assert no_dev["accepted"] is False and no_dev["reason"] == "no_device"
    # 非 PIL/ndarray 帧（BGR ndarray）也能裁剪读取
    arr_runner = SimpleNamespace(device=_PopupDevice("红色时光珀", 0.94))
    arr = np.zeros((2832, 1280, 3), dtype=np.uint8)
    assert plot_popup.read_popup_crop_name(arr_runner, arr, catalog=catalog)["crop_code"] == "C12"


# ================================================================ 3) reconcile_batch_replant / reconcile_plot_scan 原子同步
def test_gate23b_reconcile_batch_replant_updates_crop_and_maturity(env):
    uid = _insert_user("g23b-batch@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 21):
        _set_plot(uid, no, "growing", "C05", mature_at=NOW + 100)
    items = [{"plot_no": no, "crop_code": "C05"} for no in range(1, 21)]
    popup = {"accepted": True, "crop_code": "C12", "name": "红色时光珀",
             "confidence": 0.96, "text": "红色时光珀", "reason": ""}
    result = digital_twin.reconcile_batch_replant(
        uid, items, mature_at=NOW + 7200, now=NOW, popup_crop=popup)
    assert result["total"] == 20 and result["crop_code"] == "C12"
    assert len(result["crop_updates"]) == 20 and result["popup_diagnostics"] == []
    for no in range(1, 21):
        row = _plot_row(uid, no)
        assert row["crop_code"] == "C12" and int(row["mature_at"]) == NOW + 7200

    # 低置信 / 未命中 / 图鉴不存在：保持原 crop_code，只打 1 行诊断，不写空值/乱码
    for bad_popup, keyword in (
            ({**popup, "confidence": 0.42}, "置信度不足"),
            ({**popup, "accepted": False, "reason": "no_match", "crop_code": ""}, "未命中"),
            ({**popup, "crop_code": "C99"}, "弹窗花名未命中作物图鉴")):
        for no in range(1, 21):
            _set_plot(uid, no, "growing", "C05", mature_at=NOW + 100)
        res = digital_twin.reconcile_batch_replant(
            uid, items, mature_at=NOW + 3600, now=NOW, popup_crop=bad_popup)
        assert res["crop_code"] == "C05"
        assert len(res["popup_diagnostics"]) == 1 and keyword in res["popup_diagnostics"][0]
        assert "\n" not in res["popup_diagnostics"][0]
        assert all(_plot_row(uid, no)["crop_code"] == "C05" for no in range(1, 21))

    # 未解锁地块不被弹窗花名覆盖
    db.ex("UPDATE plot_twin_state SET is_unlocked = 0, state = 'locked' WHERE user_id = ?"
          " AND plot_no = 21", (uid,))
    res_locked = digital_twin.reconcile_batch_replant(
        uid, [{"plot_no": 21}], mature_at=NOW + 3600, now=NOW, popup_crop=popup)
    assert _plot_row(uid, 21)["crop_code"] != "C12"
    assert res_locked["crop_updates"] == []


def test_gate23b_reconcile_plot_scan_popup_sync_and_diagnostic(env):
    uid = _insert_user("g23b-scan@example.com")
    digital_twin.ensure_plots(uid)
    _set_plot(uid, 3, "growing", "C05", mature_at=NOW + 60)
    popup = {"accepted": True, "crop_code": "C12", "name": "红色时光珀",
             "confidence": 0.97, "text": "红色时光珀", "reason": ""}
    res = digital_twin.reconcile_plot_scan(uid, [{
        "plot_no": 3, "state": "growing", "crop_code": "C05",
        "mature_at": NOW + 3000, "popup_crop": popup}], now=NOW)
    row = _plot_row(uid, 3)
    assert row["crop_code"] == "C12" and int(row["mature_at"]) == NOW + 3000
    assert res["crop_codes"][3] == "C12"
    assert res["crop_updates"] == [{"plot_no": 3, "from": "C05", "to": "C12"}]
    assert res["popup_diagnostics"] == []

    # 低置信：保持原 crop_code（C12），mature_at 照常更新，1 行诊断
    low = {**popup, "confidence": 0.5}
    res2 = digital_twin.reconcile_plot_scan(uid, [{
        "plot_no": 3, "state": "growing", "crop_code": "C05",
        "mature_at": NOW + 4000, "popup_crop": low}], now=NOW + 10)
    row2 = _plot_row(uid, 3)
    assert row2["crop_code"] == "C12" and int(row2["mature_at"]) == NOW + 4000
    assert res2["crop_updates"] == []
    assert len(res2["popup_diagnostics"]) == 1
    assert "第 3 号地块" in res2["popup_diagnostics"][0]
    assert "保持原 crop_code" in res2["popup_diagnostics"][0]
    assert "\n" not in res2["popup_diagnostics"][0]

    # 同花名一致：不产生 crop_updates
    res3 = digital_twin.reconcile_plot_scan(uid, [{
        "plot_no": 3, "state": "growing", "crop_code": "C12",
        "mature_at": NOW + 5000, "popup_crop": popup}], now=NOW + 20)
    assert res3["crop_updates"] == [] and res3["popup_diagnostics"] == []
    # 无 popup 观测：保持旧行为（raw_code 覆盖）
    res4 = digital_twin.reconcile_plot_scan(uid, [{
        "plot_no": 3, "state": "growing", "crop_code": "C06",
        "mature_at": NOW + 6000}], now=NOW + 30)
    assert _plot_row(uid, 3)["crop_code"] == "C06" and res4["crop_updates"]


# ================================================================ 4) 自动解锁 + 策略立即重算
def test_gate23b_ensure_crop_unlocked_idempotent_and_fast_rank(env):
    uid = _insert_user("g23b-unlock@example.com")
    digital_twin.ensure_plots(uid)
    before = db.q1("SELECT is_unlocked, current_tier, harvested_qty FROM crop_catalog"
                   " WHERE crop_code = 'C12'")
    assert int(before["is_unlocked"]) == 0
    first = digital_twin.ensure_crop_unlocked("C12", source="地块弹窗", now=NOW)
    assert first["newly_unlocked"] is True and first["is_unlocked"] is True
    assert first["current_tier"] == 1 and first["harvested_qty"] == 0
    # 已有进度保留：再次调用幂等
    db.ex("UPDATE crop_catalog SET current_tier = 3, harvested_qty = 7 WHERE crop_code = 'C12'")
    again = digital_twin.ensure_crop_unlocked("C12", source="背包同步", now=NOW + 1)
    assert again["newly_unlocked"] is False
    assert again["current_tier"] == 3 and again["harvested_qty"] == 7
    with pytest.raises(LookupError):
        digital_twin.ensure_crop_unlocked("C99")
    with pytest.raises(ValueError):
        digital_twin.ensure_crop_unlocked("")

    # 生产态模拟：C01~C11 全部满阶，解锁 C12 后极速升阶排行应把 1 阶红色时光珀排到前列
    uid2 = _insert_user("g23b-rank@example.com")
    digital_twin.ensure_plots(uid2)
    for code, _name, *_ in digital_twin.CROP_SEEDS[:11]:
        crop = digital_twin.get_crop(code)
        max_tier = len(crop["stage_tiers"]) or 1
        db.ex("UPDATE crop_catalog SET current_tier = ?, harvested_qty = 0, stock_qty = 0,"
              " reserve_min_qty = 0 WHERE crop_code = ?", (max_tier, code))
    digital_twin.ensure_crop_unlocked("C12", source="地块弹窗", now=NOW)
    snap = planting_policy.recompute_strategy_after_crop_change(uid2, trigger="test", now=NOW)
    assert snap["ok"] is True and snap["unlocked_count"] == 12
    assert snap["fast_rank"] and snap["fast_rank"][0]["crop_code"] == "C12"
    assert snap["fast_rank"][0]["name"] == "红色时光珀"
    fast_plan = next(p for p in snap["plans"] if p["key"] == "fast_leveling")
    assert fast_plan["primary_crop_code"] == "C12"


# ================================================================ 5) 背包动态扫描自动解锁
class _BackpackDevice:
    """按 OCR name 返回库存读数：accepted 表命中返回高置信数字，其余返回空。"""

    def __init__(self, table: dict[str, str]):
        self.table = dict(table)
        self.calls: list[str] = []

    def recognize_detailed(self, image, name, language="chi_sim", psm="7",
                           whitelist=None, *, tsv=False, single_line=False, timeout=30):
        self.calls.append(name)
        for prefix, text in self.table.items():
            if name.startswith(prefix):
                return {"text": text, "confidence": 0.97,
                        "lines": [{"text": text, "confidence": 0.97}],
                        "engine": "rapidocr", "elapsed_ms": 5.0, "fallback_reason": ""}
        return {"text": "", "confidence": 0.0, "lines": [], "engine": "rapidocr",
                "elapsed_ms": 5.0, "fallback_reason": ""}


class _BackpackEngine:
    def __init__(self, dev, frame, uid=0):
        self._frame = frame
        self.logs: list[str] = []
        self.runner = SimpleNamespace(owner_user_id=uid, device=dev,
                                      log=self.logs.append,
                                      wait=lambda seconds: None)

    def _screenshot(self):
        return self._frame

    def _click(self, point):
        return None

    def _swipe(self, start, end):
        return None


def test_gate23c_backpack_dynamic_scan_syncs_locked_stock_without_unlocking(env, monkeypatch):
    uid = _insert_user("g23c-backpack@example.com")
    panel = Image.new("RGB", (1280, 2832), (235, 240, 248))
    # 第 12 格（index 11 → slot_codes[11] = C12）有 466 朵；第 13 格读 "0"；第 14 格空白
    # Gate 23C：背包只同步库存，C12 仍未解锁也不得自动解锁（保留 stock_qty）
    dev = _BackpackDevice({
        "bp_stock_2_3": "466",
        "bp_stock_3_0": "0",
    })
    engine = _BackpackEngine(dev, panel, uid=uid)
    monkeypatch.setattr(bp, "inspect_backpack_panel",
                        lambda *a, **k: {"open": True, "texts": [], "white_texts": []})
    monkeypatch.setattr(bp, "_close_backpack", lambda *a, **k: True)
    monkeypatch.setattr(bp, "locate_backpack_entry",
                        lambda *a, **k: {"point": (960, 2549), "source": "fallback"})
    garden = Image.new("RGB", (1280, 2832), (30, 60, 40))
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is True, result
    assert result["newly_unlocked"] == []
    assert result["stocks"]["C12"] == 466
    assert any("仅同步库存，不自动解锁" in line for line in engine.logs)
    assert not any("新解锁作物自动入库" in line for line in engine.logs)
    c12 = db.q1("SELECT is_unlocked, stock_qty, current_tier, harvested_qty"
                " FROM crop_catalog WHERE crop_code = 'C12'")
    assert int(c12["is_unlocked"]) == 0 and int(c12["stock_qty"]) == 466
    assert int(c12["current_tier"]) == 1 and int(c12["harvested_qty"]) == 0
    c13 = db.q1("SELECT is_unlocked FROM crop_catalog WHERE crop_code = 'C13'")
    c14 = db.q1("SELECT is_unlocked FROM crop_catalog WHERE crop_code = 'C14'")
    assert int(c13["is_unlocked"]) == 0 and int(c14["is_unlocked"]) == 0
    # 策略可用作物保持 11 种且 C12 仍在 locked_crops
    state = planting_policy.policy_state(uid, now=NOW)
    codes = [c["crop_code"] for c in state["available_crops"]]
    locked_codes = [c["crop_code"] for c in state["locked_crops"]]
    assert len(codes) == 11 and "C12" not in codes and "C12" in locked_codes


def test_gate23b_backpack_slot_order_and_occupied_pure_functions(env):
    catalog = bp.crop_slot_catalog()
    unlocked = bp.unlocked_crop_codes()
    assert len(catalog) == 18 and unlocked == [f"C{i:02d}" for i in range(1, 12)]
    order = bp.backpack_slot_order(catalog, unlocked)
    assert order[:12] == unlocked + ["C12"]
    # 正库存才计算占有格；None/0/负数均不算
    slots = bp.newly_occupied_locked_slots(order, len(unlocked),
                                           {"C12": 466, "C13": 0, "C14": -1})
    assert slots == [{"slot": 12, "crop_code": "C12", "qty": 466}]
    # 手动锁定中间作物 C05：候选优先排到已解锁最大序号之后的 C12，再回绕 C05
    unlocked2 = [c for c in unlocked if c != "C05"]
    order2 = bp.backpack_slot_order(catalog, unlocked2)
    assert order2[len(unlocked2)] == "C12" and order2[-1] == "C05"
    # Gate 23B 实机修复：千分位逗号被识别成句点（1.024）时仍按千分位解析为 1024
    assert bp.parse_stock_number("1.024") == 1024
    assert bp.parse_stock_number("2.502") == 2502
    assert bp.parse_stock_number("1.024）") == 1024
    assert bp.parse_stock_number("0.668") == 668


# ================================================================ 6) 手动切换 API + 前端兜底
def test_gate23b_crop_progress_toggle_unlock_api_and_locked_crops(env, client):
    uid = _insert_user("g23b-api@example.com")
    digital_twin.ensure_plots(uid)
    login = _client_as(client.app, uid)
    state = login.get("/api/v1/twin/policy").json()
    assert state["ok"] is True
    assert [c["crop_code"] for c in state["locked_crops"]] == [
        f"C{i:02d}" for i in range(12, 19)]
    assert all(c["crop_code"] != "C12" for c in state["available_crops"])

    # 未解锁作物不能直接校准进度（保持旧校验）
    bad = login.put("/api/v1/twin/crop-progress",
                    json={"crop_code": "C13", "current_tier": 2})
    assert bad.status_code == 400

    unlocked = login.put("/api/v1/twin/crop-progress",
                         json={"crop_code": "C12", "is_unlocked": True})
    assert unlocked.status_code == 200
    body = unlocked.json()
    assert body["ok"] is True and body["crop"]["is_unlocked"] is True
    assert body["crop"]["unlocked_changed"] is True
    state2 = login.get("/api/v1/twin/policy").json()
    assert any(c["crop_code"] == "C12" for c in state2["available_crops"])
    assert all(c["crop_code"] != "C12" for c in state2["locked_crops"])

    # 取消解锁 → 回到 locked_crops，可再次补充解锁
    locked = login.put("/api/v1/twin/crop-progress",
                       json={"crop_code": "C12", "is_unlocked": False})
    assert locked.status_code == 200 and locked.json()["crop"]["is_unlocked"] is False
    assert locked.json()["crop"]["unlocked_changed"] is True
    state3 = login.get("/api/v1/twin/policy").json()
    assert any(c["crop_code"] == "C12" for c in state3["locked_crops"])

    # 前端兜底契约：进度区新增补充解锁容器 + 已解锁切换按钮 + 双主题 Token 化样式
    html = (WEB / "templates" / "farm.html").read_text(encoding="utf-8")
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    assert 'id="strategyLockedList"' in html and 'aria-label="补充解锁作物"' in html
    assert "strategyLockedList" in js and "data-unlock-crop" in js
    assert "data-progress-lock" in js and "is_unlocked" in js
    assert "renderStrategyLockedList()" in js
    assert ".strategy-locked-chip" in css and ".strategy-progress-lock" in css
    block = css[css.index(".strategy-progress-lock {"):]
    block = block[:block.index(".strategy-locked-min")]
    assert "#" not in block, "不得硬编码色值"


# ================================================================ 7) 引擎弹窗读取 → 自动解锁 + 日志
def test_gate23b_engine_probe_reads_popup_unlocks_crop_and_logs(env):
    uid = _insert_user("g23b-engine@example.com")
    digital_twin.ensure_plots(uid)
    _set_plot(uid, 1, "growing", "C05", mature_at=NOW + 600)
    logs: list[str] = []
    frame = Image.new("RGB", (852, 1920), (235, 228, 205))

    class _Runner:
        owner_user_id = uid
        crop_code = "C05"
        crop_name = "粉色筑梦花"
        minutes = 30

        def __init__(self):
            self.phase = "idle"
            self.log = logs.append
            self.clicks: list[tuple[int, int]] = []
            self.device = _PopupDevice("红色时光珀", 0.96)
            self._last_probe_remaining = 600.0

        def click(self, point):
            self.clicks.append((int(point[0]), int(point[1])))

        def read_plot_response(self, *, max_frames=3):
            self._last_probe_remaining = 600.0
            return "growing", frame, None

    runner = _Runner()
    engine = be.BlueprintEngine(runner, log=logs.append, clock=lambda: 1_800_000_000.0)
    engine._twin_uid = uid
    blueprint = SimpleNamespace(cells=[
        SimpleNamespace(center=(100 + i, 200), state="growing", crop="") for i in range(24)])
    row = SimpleNamespace(plot_no=1, crop_code="C05", grow_minutes=30)
    result = engine._twin_probe_one(blueprint, 1, {1: row}, now=1_800_000_000.0)
    assert result["state"] == "growing"
    assert result["popup"]["accepted"] is True
    assert result["popup"]["crop_code"] == "C12"
    assert result["crop_code"] == "C12"
    # 弹窗来源自动解锁 C12 + 立即重算策略
    row_c12 = db.q1("SELECT is_unlocked FROM crop_catalog WHERE crop_code = 'C12'")
    assert int(row_c12["is_unlocked"]) == 1
    joined = "\n".join(logs)
    assert "新作物自动解锁：C12 红色时光珀（来源：地块弹窗）" in joined
    assert "策略已立即重算" in joined

    # 弹窗未命中（低置信）时 probe 保留台账 crop_code 并由诊断日志助手输出 1 行
    runner.device = _PopupDevice("红色时光珀", 0.40)
    engine2 = be.BlueprintEngine(runner, log=logs.append, clock=lambda: 1_800_000_000.0)
    engine2._twin_uid = uid
    res2 = engine2._twin_probe_one(blueprint, 1, {1: row}, now=1_800_000_000.0)
    assert res2["popup"]["accepted"] is False
    assert res2["crop_code"] == "C05"
    scan = digital_twin.reconcile_plot_scan(uid, [{
        "plot_no": 1, "state": "growing", "crop_code": res2["crop_code"],
        "mature_at": 1_800_000_600, "popup_crop": res2["popup"]}], now=1_800_000_000)
    assert _plot_row(uid, 1)["crop_code"] == "C05"
    assert len(scan["popup_diagnostics"]) == 1
    engine2._twin_log_popup_diagnostics(scan)
    assert any("保持原 crop_code" in line for line in logs)
