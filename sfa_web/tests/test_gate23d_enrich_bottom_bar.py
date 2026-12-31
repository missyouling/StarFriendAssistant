"""Gate 23D：好友资料库深度补全改「底部卡片条连续切换」——一次进园、连续补全、仅统一点击一次回家。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image as PILImage
from sfa_web import config, db
from sfa_web.adapter.device import STAR_BUNDLE
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.services import friend_roster, game_profile

OWN_COLOR = 7
LIST_COLOR = 251
GARDEN_BASE = 40
STRIP_Y0, STRIP_Y1 = int(1422 * 0.84), int(1422 * 0.99)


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


def _garden_idx(frame) -> int:
    if frame is None:
        return -1
    value = int(frame[0, 0, 0])
    if value < GARDEN_BASE or value in (LIST_COLOR, OWN_COLOR):
        return -1
    return (value - GARDEN_BASE) // 7


class _CardBarEngine:
    """Gate 23D 状态机：own / list / garden_i；底条卡片点击与左滑翻页在好友花园内切换好友。"""

    def __init__(self, *, friend_count: int = 9, page_size: int = 5, pages: int = 2,
                 own_on_slot=None, list_on_slot=None, stuck_cards: bool = False,
                 popup_idx=(), clock=None):
        self.state = "list"
        self.friend_count = friend_count
        self.page_size = page_size
        self.pages = pages
        self.bar_page = 0
        self.own_on_slot = set(own_on_slot or ())
        self.list_on_slot = set(list_on_slot or ())
        self.stuck_cards = stuck_cards
        self.popup_idx = set(popup_idx or ())
        self.clock = clock
        self.clicks: list[tuple[int, int]] = []
        self.swipes: list[tuple] = []
        self.back_calls = 0
        self.home_clicks = 0
        self.list_close_clicks = 0
        self.visit_clicks = 0
        self.bar_swipes = 0
        self.popup_closes = 0

    def current_idx(self) -> int:
        if self.state.startswith("garden_"):
            return int(self.state.split("_")[1])
        if self.state.startswith("popup_"):
            return int(self.state.split("_")[1])
        return -1

    def frame(self) -> np.ndarray:
        if self.state == "own":
            return np.full((1422, 630, 3), OWN_COLOR, dtype=np.uint8)
        if self.state == "list":
            return np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
        if self.state.startswith("popup_"):
            return np.full((1422, 630, 3), 210, dtype=np.uint8)
        idx = self.current_idx()
        frame = np.full((1422, 630, 3), GARDEN_BASE + idx * 7, dtype=np.uint8)
        frame[STRIP_Y0:STRIP_Y1, :, :] = (60 + self.bar_page * 40) % 255
        return frame

    def _screenshot(self):
        return self.frame()

    def _wait(self, seconds: float) -> None:
        if self.clock is not None:
            self.clock[0] += max(0.5, float(seconds))

    def _back(self) -> None:
        self.back_calls += 1

    def _click(self, point) -> None:
        x, y = int(point[0]), int(point[1])
        self.clicks.append((x, y))
        home = fh._px_point(fh.HOME_BUTTON_ANCHOR)
        close = fh._px_point((fh.LIST_CLOSE_ANCHOR[0], fh.LIST_CLOSE_ANCHOR[1]))
        popup_close = fh._px_point((0.857, 0.202))
        if (self.state.startswith("popup_")
                and abs(x - popup_close[0]) <= 8 and abs(y - popup_close[1]) <= 8):
            self.popup_closes += 1
            self.state = "garden_" + str(self.current_idx())
            return
        if abs(x - home[0]) <= 6 and abs(y - home[1]) <= 6:
            self.home_clicks += 1
            self.state = "own"
            return
        if abs(x - close[0]) <= 6 and abs(y - close[1]) <= 6:
            self.list_close_clicks += 1
            if self.state == "list":
                self.state = "own"
            return
        if self.state == "list":
            if abs(x - 520) <= 20 and abs(y - 700) <= 20:
                self.visit_clicks += 1
                self.state = "garden_0"
                self.bar_page = 0
            return
        if self.state.startswith("garden_"):
            card_y = fh._px_point((0.5, fh.BOTTOM_BAR_CARD_Y))[1]
            if abs(y - card_y) <= 18:
                for slot, nx in enumerate(fh.BOTTOM_BAR_CARD_XS):
                    sx = fh._px_point((nx, fh.BOTTOM_BAR_CARD_Y))[0]
                    if abs(x - sx) <= 16:
                        self._click_card(slot)
                        return

    def _click_card(self, slot: int) -> None:
        if self.stuck_cards or self.bar_page >= self.pages:
            return
        if (self.bar_page, slot) in self.own_on_slot:
            self.state = "own"
            return
        if (self.bar_page, slot) in self.list_on_slot:
            self.state = "list"
            return
        idx = self.bar_page * self.page_size + slot
        if idx >= self.friend_count:
            return
        self.state = f"garden_{idx}"

    def _swipe(self, start, end) -> None:
        self.swipes.append((tuple(start), tuple(end)))
        bar_y = fh._px_point((0.5, fh.BOTTOM_BAR_CARD_Y))[1]
        if (abs(int(start[1]) - bar_y) <= 18 and abs(int(end[1]) - bar_y) <= 18
                and int(start[0]) > int(end[0])):
            self.bar_swipes += 1
            if self.bar_page + 1 < self.pages:
                self.bar_page += 1


def _install_capture(monkeypatch, engine, calls=None, fail_idx=()):
    calls = calls if calls is not None else []

    def fake_capture(adapter, runner_shim, garden_pil, *, allow_back_fallback=True):
        idx = engine.current_idx()
        calls.append(idx)
        if idx in engine.popup_idx:
            engine.state = f"popup_{idx}"
            return None
        if idx in fail_idx:
            return None
        return {"star_id": f"90000000{idx:02d}", "game_nickname": f"好友{idx}"}

    monkeypatch.setattr(game_profile, "capture_profile_card", fake_capture)
    return calls


def _make_harvester(uid, engine, *, limit=5, refresh_days=7, max_pages=2,
                    name_map=None, clock=None):
    logs: list[str] = []
    kwargs = {}
    if clock is not None:
        kwargs = {"clock": lambda: clock[0]}
    h = fh.FriendHarvester(
        engine, engine, uid,
        config={"enabled": True, "record_friend_profile": True,
                "profile_build_limit": limit, "profile_refresh_days": refresh_days,
                "bottom_bar_max_pages": max_pages, "mode_type": "auto",
                "auto_strategy": "fast_cap"},
        log=logs.append, **kwargs)
    h._ocr_available = lambda: True
    h._is_list_strong = lambda frame: (frame is not None
                                       and int(frame[0, 0, 0]) == LIST_COLOR)
    h.is_garden_frame = lambda frame: (frame is not None
                                       and int(frame[0, 0, 0]) == OWN_COLOR)
    names = dict(name_map or {})

    def _name(frame):
        return names.get(_garden_idx(frame), "")

    h._read_garden_friend_name = _name
    return h, logs


def _row(nickname="好友0"):
    return {"nickname": nickname, "visit_center": (520, 700), "center": (520, 700)}


def test_gate23d_enrich_bottom_bar_continuous_walk_single_home_by_click(env, monkeypatch):
    uid = _insert_user("g23d-walk@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2)
    calls = _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=7, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own"
    assert engine.visit_clicks == 1, "只在开始时点击 1 次「拜访」进入第 1 位好友花园"
    assert engine.home_clicks == 1, "全程仅最后统一点击 1 次「回家」"
    assert engine.back_calls == 0
    assert engine.bar_swipes == 1, "当前屏 5 张卡片扫完后必须左滑底条翻页"
    assert stats["profiled"] == 7 and stats["card_clicks"] >= 7
    assert stats["switches"] == 6 and stats["swipes"] == 1
    assert sorted(calls) == list(range(7)), calls
    assert friend_roster.roster_count(uid) == 7
    assert any("深度补全连续扫库开始" in ln for ln in logs)
    end_line = next(ln for ln in logs if "连续扫库结束：补全 7 人" in ln)
    assert "回家点击 1 次" in end_line and "左滑翻页 1 次" in end_line
    assert any("已统一点击一次「回家」回到自家花园" in ln for ln in logs)
    assert int(frame[0, 0, 0]) == OWN_COLOR


def test_gate23d_enrich_dedupe_skips_recent_friend_and_switches_next(env, monkeypatch):
    uid = _insert_user("g23d-dedupe@example.com")
    # 好友3 在刷新周期内已补全 → 切换到它时按去重跳过（不重复打开资料卡/不覆写）
    friend_roster.save_friend_profile(
        uid, {"star_id": "9000000003", "game_nickname": "好友3"}, now=int(time.time()))
    engine = _CardBarEngine(friend_count=9, pages=2)
    calls = _install_capture(monkeypatch, engine)
    # profile_build_limit 下限 5（5~100）：去重跳过后仍可补满 5 人（0/1/2/4 + 第 2 页的 5）
    h, logs = _make_harvester(
        uid, engine, limit=5, max_pages=2,
        name_map={0: "好友0", 1: "好友1", 2: "好友2", 3: "好友3", 4: "好友4",
                  5: "好友5"})
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, _frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own" and engine.home_clicks == 1
    assert 3 not in calls, "近期已补全好友应按昵称去重直接跳过，不重复打开资料卡"
    assert stats["skipped"] >= 1
    assert any("连续扫库去重" in ln and "好友3" in ln for ln in logs)
    assert stats["profiled"] == 5
    assert calls == [0, 1, 2, 4, 5]
    assert friend_roster.roster_count(uid) == 6  # 5 位新补全 + 好友3 预置


def test_gate23d_enrich_dedupe_by_star_id_when_name_unknown(env, monkeypatch):
    uid = _insert_user("g23d-dedupe-star@example.com")
    friend_roster.save_friend_profile(
        uid, {"star_id": "9000000001", "game_nickname": "旧昵称"}, now=int(time.time()))
    engine = _CardBarEngine(friend_count=9, pages=2)
    calls = _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=5, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, _frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.home_clicks == 1
    assert calls == [0, 1, 2, 3, 4, 5], calls
    assert stats["skipped"] == 1 and stats["profiled"] == 5
    assert any("连续扫库去重" in ln and "9000000001" in ln for ln in logs)


def test_gate23d_enrich_abnormal_own_garden_exits_without_loop(env, monkeypatch):
    uid = _insert_user("g23d-own@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2, own_on_slot={(0, 2)})
    _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=10, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own"
    assert stats["stop_reason"] == "own_garden"
    assert engine.home_clicks == 0, "已在自家花园时不得再次点击「回家」误触其他区域"
    assert engine.bar_swipes == 0
    assert stats["card_clicks"] == 3  # slot0 同帧 + slot1 切换 + slot2 误回自家花园后立即退出
    assert stats["profiled"] == 2
    assert any("已回到自家花园，立即安全退出循环" in ln for ln in logs)
    assert int(frame[0, 0, 0]) == OWN_COLOR


def test_gate23d_enrich_abnormal_list_frame_exits_safely(env, monkeypatch):
    uid = _insert_user("g23d-list@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2, list_on_slot={(0, 1)})
    _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=10, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own"
    assert stats["stop_reason"] == "list_frame"
    assert engine.list_close_clicks == 1 and engine.home_clicks == 0
    assert engine.bar_swipes == 0
    assert stats["card_clicks"] == 2
    assert any("脱离好友花园" in ln for ln in logs)
    assert int(frame[0, 0, 0]) == OWN_COLOR


def test_gate23d_enrich_bottom_bar_stuck_stops_without_infinite_loop(env, monkeypatch):
    uid = _insert_user("g23d-stuck@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2, stuck_cards=True)
    calls = _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=10, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, _frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own" and engine.home_clicks == 1
    assert stats["stop_reason"] == "bottom_bar_stuck"
    assert stats["card_clicks"] == len(fh.BOTTOM_BAR_CARD_XS)
    assert stats["swipes"] == 0 and stats["profiled"] == 1
    assert calls == [0]
    assert len(engine.clicks) < 40, "异常场景必须有界退出，禁止死循环"
    assert any("统一点击一次「回家」" in ln for ln in logs)


def test_gate23d_enrich_bottom_bar_swipe_no_change_ends(env, monkeypatch):
    uid = _insert_user("g23d-bar-end@example.com")
    engine = _CardBarEngine(friend_count=5, page_size=5, pages=1)
    _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=20, max_pages=3)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, _frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own" and engine.home_clicks == 1
    assert stats["stop_reason"] == "bottom_bar_end"
    assert stats["profiled"] == 5 and stats["swipes"] == 1
    assert engine.bar_swipes == 1
    assert any("底条左滑无新卡片变化" in ln for ln in logs)


def test_gate23d_enrich_respects_time_budget(env, monkeypatch):
    uid = _insert_user("g23d-budget@example.com")
    clock = [0.0]
    engine = _CardBarEngine(friend_count=9, pages=2, clock=clock)
    _install_capture(monkeypatch, engine)
    # 预算 95s，剩 <=90s（t>=5s）即视为临近唤醒 → 扫完最初 1~2 位后停止
    h = fh.FriendHarvester(
        engine, engine, uid,
        config={"enabled": True, "record_friend_profile": True,
                "profile_build_limit": 20, "bottom_bar_max_pages": 2,
                "mode_type": "auto", "auto_strategy": "fast_cap"},
        time_budget_seconds=95.0, clock=lambda: clock[0], log=lambda *_: None)
    h._ocr_available = lambda: True
    h._is_list_strong = lambda frame: (frame is not None and int(frame[0, 0, 0]) == LIST_COLOR)
    h.is_garden_frame = lambda frame: (frame is not None and int(frame[0, 0, 0]) == OWN_COLOR)
    h._read_garden_friend_name = lambda frame: ""
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, _frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own" and engine.home_clicks == 1
    assert stats["stop_reason"] == "near_deadline"
    assert 1 <= stats["profiled"] < 20


def test_gate23d_list_build_phase_single_sweep_instead_of_per_friend_home(env, monkeypatch):
    uid = _insert_user("g23d-build@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2)
    h, logs = _make_harvester(uid, engine, limit=5, max_pages=2, name_map=None)
    pages = {
        0: [dict(_row("甲"), nickname="甲"), dict(_row("乙"), nickname="乙")],
        1: [dict(_row("丙"), nickname="丙"), dict(_row("丁"), nickname="丁")],
    }
    page_no = [0]
    own_frame = np.full((1422, 630, 3), OWN_COLOR, dtype=np.uint8)

    h._scan_list_rows = lambda frame: list(pages.get(page_no[0], []))

    def _swipe_list():
        if page_no[0] >= 1:
            return False  # 列表翻页到底
        page_no[0] += 1
        return True

    h._swipe_list = _swipe_list
    h._is_list_strong = lambda frame: frame is not None
    frames = [np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8),
              np.full((1422, 630, 3), LIST_COLOR - 10, dtype=np.uint8)]

    def _shot():
        return frames[min(page_no[0], len(frames) - 1)]

    h._screenshot = _shot
    sweep_calls = []

    def fake_sweep(list_frame, rows, *, first_row=None):
        sweep_calls.append({"frame_color": int(list_frame[0, 0, 0]),
                            "rows": [r["nickname"] for r in rows],
                            "first": (first_row or {}).get("nickname")})
        return True, own_frame

    h._enrich_roster_via_bottom_bar = fake_sweep
    built, list_after = h._list_build_phase(
        np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8), mode="full")
    assert built >= 4
    assert len(sweep_calls) == 1, "建库分页结束后仅触发一次连续扫库"
    assert sweep_calls[0]["rows"] == ["丙", "丁"]
    assert sweep_calls[0]["first"] == "丙"
    assert int(list_after[0, 0, 0]) == OWN_COLOR
    # 建库阶段对 4 位好友全部完成列表占位入库（无逐人拜访/回家）
    assert friend_roster.roster_count(uid) == 4
    assert not any("已记录好友" in ln for ln in logs)


def test_gate23d_enrich_profile_failure_recovers_popup_and_continues(env, monkeypatch):
    uid = _insert_user("g23d-fail-recover@example.com")
    # 好友1 资料卡打开后标题未识别（弹窗残留）→ 必须取真实画面、点弹窗 × 关闭并继续下一位
    engine = _CardBarEngine(friend_count=9, pages=2, popup_idx={1})
    calls = _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=5, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    stats = h._enrich_sweep_stats
    assert ok is True and engine.state == "own"
    assert stats["failed"] == 1 and stats["profiled"] == 5
    assert engine.popup_closes == 1, "残留资料弹窗必须点 × 关闭，不能发送 Back 退回桌面"
    assert engine.back_calls == 0
    assert calls == [0, 1, 2, 3, 4, 5], calls
    assert engine.home_clicks == 1
    assert any("资料卡未识别" in ln for ln in logs)
    assert any("切换到新好友花园" in ln for ln in logs)
    assert int(frame[0, 0, 0]) == OWN_COLOR


def test_gate23d_roster_enrich_limit_alias(env):
    uid = _insert_user("g23d-limit@example.com")
    engine = _CardBarEngine()
    h, _logs = _make_harvester(uid, engine, limit=30)
    assert h.roster_enrich_limit == 30
    h2, _ = _make_harvester(uid, engine, limit=5)
    assert h2.roster_enrich_limit == 5


# ================================================================ Gate 23D P0：前台硬校验熔断
def _fg_device(bundles_fn):
    return SimpleNamespace(bundle=STAR_BUNDLE, foreground_bundles=bundles_fn)


def test_gate23d_foreground_not_star_aborts_with_zero_clicks(env):
    uid = _insert_user("g23d-fg-desktop@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2)
    engine.device = _fg_device(
        lambda: {"com.ohos.sceneboard.desktop", "com.example.weather"})
    h, logs = _make_harvester(uid, engine, limit=5, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    with pytest.raises(fh.ForegroundLostError):
        h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    assert engine.clicks == [], "非鸿蒙星空前台必须立即熔断：0 次点击"
    assert engine.bar_swipes == 0 and engine.back_calls == 0
    assert h._enrich_sweep_stats.get("home_clicks", 0) == 0
    assert any("[安全熔断]" in ln and "严禁盲点" in ln for ln in logs)


def test_gate23d_foreground_lost_mid_sweep_stops_without_more_input(env, monkeypatch):
    uid = _insert_user("g23d-fg-mid@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2)
    calls = _install_capture(monkeypatch, engine)
    seq = {"n": 0}

    def fg():
        seq["n"] += 1
        # 第 1~4 次校验（进园前、首帧资料、卡片点击×2）为星空，第 5 次掉到桌面
        return {STAR_BUNDLE} if seq["n"] <= 4 else {"com.ohos.sceneboard.desktop"}

    engine.device = _fg_device(fg)
    h, logs = _make_harvester(uid, engine, limit=10, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    with pytest.raises(fh.ForegroundLostError):
        h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    # 熔断发生在第 2 次底条卡片点击后的资料补全前：不再产生任何后续点击/滑动
    assert seq["n"] == 5
    assert len(engine.clicks) == 3, engine.clicks  # 拜访 + 卡片×2，绝无后续输入
    assert engine.bar_swipes == 0 and engine.back_calls == 0
    assert h._enrich_sweep_stats.get("home_clicks", 0) == 0
    assert any("[安全熔断]" in ln and "严禁盲点" in ln for ln in logs)
    assert calls, "熔断前已完成的资料采集不回滚"


def test_gate23d_foreground_star_allows_full_sweep(env, monkeypatch):
    uid = _insert_user("g23d-fg-star@example.com")
    engine = _CardBarEngine(friend_count=9, pages=2)
    engine.device = _fg_device(lambda: {STAR_BUNDLE})
    _install_capture(monkeypatch, engine)
    h, logs = _make_harvester(uid, engine, limit=5, max_pages=2)
    list_frame = np.full((1422, 630, 3), LIST_COLOR, dtype=np.uint8)
    ok, _frame = h._enrich_roster_via_bottom_bar(list_frame, [_row()], first_row=_row())
    assert ok is True and engine.state == "own" and engine.home_clicks == 1
    assert h._enrich_sweep_stats["profiled"] == 5
    assert not any("[安全熔断]" in ln for ln in logs)


def test_gate23d_close_profile_popup_never_sends_back_when_disabled():
    sent: list[tuple] = []
    dev = SimpleNamespace(_input=lambda *args: sent.append(args))
    runner = SimpleNamespace(wait=lambda _s: None, device=dev,
                             log=lambda _text: None)
    garden = PILImage.new("RGB", (1280, 2832), (250, 250, 250))
    popup = garden

    class _Eng:
        clicks: list = []

        def _screenshot(self):
            return PILImage.new("RGB", (1280, 2832), (10, 20, 30))

        def _click(self, _point):
            self.clicks.append(_point)

    engine = _Eng()
    ok = game_profile._close_profile_popup(
        engine, runner, popup, garden, allow_back_fallback=False)
    assert ok is False
    assert sent == [], "禁用回退键时绝不能发送 keyEvent Back"
    assert engine.clicks, "必须先点击过弹窗右上角 ×"

    ok2 = game_profile._close_profile_popup(
        engine, runner, popup, garden, allow_back_fallback=True)
    assert ok2 is False
    assert sent == [("keyEvent", "Back")], "显式允许时才回退一次系统返回键"
