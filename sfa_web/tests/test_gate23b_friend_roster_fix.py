"""Gate 23B：好友采集生产路径 OCR 修复（Device.device 字符串遮蔽）+ 全角解析 + 0 行诊断 + 建库衔接阶段 B。"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
from sfa_web import db
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.services import ocr_engine


def _insert_user(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    if row:
        return int(row["id"])
    from sfa_web import config

    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, email.split("@")[0], version, stamp, stamp, stamp)))


class _DeviceLikeRunner:
    """模拟真实 Device：.device 是 host:port 字符串（property），自身提供 recognize_detailed。"""

    def __init__(self, rows):
        self._rows = list(rows)
        self._calls = 0
        self.calls: list[dict] = []

    @property
    def device(self) -> str:
        return "127.0.0.1:10002"

    def recognize_detailed(self, image, name, language="chi_sim", psm="7",
                           whitelist=None, *, tsv=False, single_line=False, timeout=30):
        item = self._rows[min(self._calls, len(self._rows) - 1)]
        self._calls += 1
        self.calls.append({"name": name, "single_line": single_line})
        return item


class _TextDevice:
    """仅提供 recognize（旧假设备契约），按 name 前缀返回文本。"""

    def __init__(self, table):
        self.table = dict(table)
        self.calls: list[str] = []

    def recognize(self, image, name, language="chi_sim", psm="7", whitelist=None):
        self.calls.append(name)
        for prefix, text in self.table.items():
            if name.startswith(prefix):
                return text
        return ""

    def _input(self, *args):
        return ""


def test_gate23b_device_property_string_does_not_break_friend_ocr():
    frame = np.full((1422, 630, 3), 240, dtype=np.uint8)
    runner = _DeviceLikeRunner([
        {"text": "好友数量（296/500）", "confidence": 0.97,
         "lines": [{"text": "好友数量（296/500）", "confidence": 0.97}]}])
    assert runner.device == "127.0.0.1:10002"
    # 关键：生产 run_once(uid, engine, device) 传入的 runner 就是 Device 本身
    assert ocr_engine.resolve_device(runner) is runner
    h = fh.FriendHarvester(SimpleNamespace(), runner, 1, config={"enabled": True})
    assert h._ocr_available() is True
    assert h._read_friend_total(frame) == 296
    assert runner.calls and all(call["single_line"] is True for call in runner.calls)
    # 旧写法 getattr(runner, "device") 是字符串 → 必须被 resolve_device 拦截
    assert ocr_engine.resolve_device(SimpleNamespace(device=runner)) is runner
    assert ocr_engine.resolve_device(SimpleNamespace(device="127.0.0.1:10002")) is not None


def test_gate23b_parse_friend_total_fullwidth_and_spaces():
    assert fh.parse_friend_total("好友数量（296/500）") == 296
    assert fh.parse_friend_total("好友数量(296/500)") == 296
    assert fh.parse_friend_total("好友数量 ( 296 / 500 )") == 296
    assert fh.parse_friend_total("好友数量（２９６／５００）") == 296
    assert fh.parse_friend_total("好友数 296") == 296
    assert fh.parse_friend_total("好友数量(0/500)") == 0
    assert fh.parse_friend_total("296/500") == 296
    assert fh.parse_friend_total("无关文本") is None


def test_gate23b_friend_total_line_confidence_ignores_noise():
    frame = np.full((1422, 630, 3), 240, dtype=np.uint8)
    runner = _DeviceLikeRunner([
        {"text": "噪声行\n好友数量(296/500)", "confidence": 0.30,
         "lines": [{"text": "噪声行", "confidence": 0.30},
                   {"text": "好友数量(296/500)", "confidence": 0.96}]}])
    h = fh.FriendHarvester(SimpleNamespace(), runner, 1, config={"enabled": True})
    assert h._read_friend_total(frame) == 296
    # 所有行都低置信 → 仍拒绝
    low = _DeviceLikeRunner([
        {"text": "好友数量(296/500)", "confidence": 0.40,
         "lines": [{"text": "好友数量(296/500)", "confidence": 0.40}]}])
    h2 = fh.FriendHarvester(SimpleNamespace(), low, 1, config={"enabled": True})
    assert h2._read_friend_total(frame) is None


def _synth_list_frame(button: bool = True) -> np.ndarray:
    frame = np.full((1422, 630, 3), (228, 236, 240), dtype=np.uint8)
    if button:
        h, w = frame.shape[:2]
        by = int(h * 0.5)
        frame[by - 19:by + 19, int(w * 0.78):int(w * 0.88)] = (60, 140, 240)
    return frame


def test_gate23b_list_scan_zero_rows_structured_diag():
    frame = _synth_list_frame(button=True)
    dev = _TextDevice({})
    engine = SimpleNamespace(runner=SimpleNamespace(device=dev), _screenshot=lambda: frame)
    h = fh.FriendHarvester(engine, engine.runner, 1, config={"enabled": True})
    assert h._scan_list_rows(frame) == []
    line = h._list_zero_row_diag("建库第 1 页")
    assert "\n" not in line
    assert "列表页解析 0 行诊断" in line and "拜访按钮=1" in line
    assert "原因=row_ocr_empty" in line and "原始OCR前5段=[无]" in line
    # 没有任何拜访按钮 → no_visit_button
    blank = _synth_list_frame(button=False)
    assert h._scan_list_rows(blank) == []
    assert "拜访按钮=0" in h._list_zero_row_diag() and "原因=no_visit_button" in h._list_zero_row_diag()

    # 有原始 OCR 文本但解析不到昵称/星域 → 仍打印原始文本前 5 段
    dev2 = _TextDevice({"friend_list_row_name": "拜访", "friend_list_rows_all": "拜访\n添加好友"})
    engine2 = SimpleNamespace(runner=SimpleNamespace(device=dev2), _screenshot=lambda: frame)
    h2 = fh.FriendHarvester(engine2, engine2.runner, 1, config={"enabled": True})
    assert h2._scan_list_rows(frame) == []
    diag = h2._list_zero_row_diag()
    assert "原因=row_parse_rejected" in diag and "拜访" in diag


def _build_harvester(uid: int, *, record: bool = True) -> fh.FriendHarvester:
    frame = np.full((1422, 630, 3), 200, dtype=np.uint8)
    engine = SimpleNamespace(runner=SimpleNamespace(device=_TextDevice({})), _screenshot=lambda: frame)
    h = fh.FriendHarvester(engine, engine.runner, uid,
                           config={"enabled": True, "record_friend_profile": record,
                                   "mode_type": "auto", "auto_strategy": "fast_cap"})
    h.locate_friend_entry = lambda f: {"found": True, "center": (560, 1287),
                                       "method": "anchor_fallback"}
    h._is_list = lambda f: True
    h._click = lambda p: None
    h._wait = lambda s: None
    h._return_own_garden = lambda: True
    return h


def test_gate23b_build_zero_not_valid_and_success_enters_phase_b(env):
    uid = _insert_user("g23b-friend@example.com")
    # ---- 场景 A：建库写入 0 人 → roster_empty，绝不算有效建库完成
    h = _build_harvester(uid)
    h._list_build_phase = lambda lf, mode="full": (0, lf)
    res = h.run()
    assert res.stop_reason == "roster_empty" and res.visits == 0 and res.harvested == 0
    assert any("不视为有效建库完成" in line for line in h.logs)

    # ---- 场景 B：建库写入 >=1 人且时间/配额充足 → 同一轮无缝进入阶段 B 并完成采集
    h2 = _build_harvester(uid)
    list_frame = np.full((1422, 630, 3), 210, dtype=np.uint8)
    h2._list_build_phase = lambda lf, mode="full": (1, list_frame)
    h2._ensure_list_frame_for_phase_b = lambda lf: list_frame
    row = {"nickname": "刘强", "domain": "织音茧", "has_scissors": True,
           "visit_center": (520, 700), "center": (520, 700)}
    scans = []

    def _scan(frame):
        scans.append(1)
        return [row] if len(scans) == 1 else []

    h2._scan_list_rows = _scan
    h2._rank_list_candidates = lambda rows: list(rows)

    def _visit(target, return_to_list=True):
        h2._visit_harvested = 2
        return True

    h2._visit_friend = _visit
    h2._can_continue_harvest = lambda max_visits: False
    res2 = h2.run()
    assert res2.visits == 1 and res2.harvested == 2
    assert res2.stop_reason in ("completed", "bottom_bar_end")
    assert any("无缝进入阶段 B" in line for line in h2.logs)
    assert not any("原因=roster_built" in line for line in h2.logs)

    # ---- 场景 C：建库写入 >=1 人但临近唤醒/配额不足 → 保留 roster_built 待下一窗
    h3 = _build_harvester(uid)
    h3._list_build_phase = lambda lf, mode="full": (1, list_frame)
    h3._can_start_phase_b = lambda: False
    res3 = h3.run()
    assert res3.stop_reason == "roster_built" and res3.visits == 0
    assert any("转入下一可调度窗" in line for line in h3.logs)


def test_gate23b_roster_empty_triggers_failure_cooldown():
    from sfa_web.services import friend_collect_runner as fcr

    assert "roster_empty" in fcr.FAILURE_STOP_REASONS
    assert fcr.classify_result_cooldown({"ok": True, "stop_reason": "roster_empty"}) is True
    assert fcr.classify_result_cooldown({"ok": True, "stop_reason": "roster_built"}) is False
