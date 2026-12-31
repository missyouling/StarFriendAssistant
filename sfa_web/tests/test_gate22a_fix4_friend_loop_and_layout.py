"""Gate 22A-fix4：好友采集实机闭环重构 + 纯种/主题优先 + 建库进度条 + 订单 OCR 误判修复。

覆盖：
  1. 先执行好友采集再 close_star_after_planting 熄屏的严格顺序（runner.py 源码顺序断言）；
  2. 「好友数量(296/500)」解析、断点全量建库与增量触发、修剪次数读数校准与回家闭环；
  3. 纯种 vs 混种、标准主题 vs 白雪主题的优先级排序与混合园策略；
  4. 新增高级设置变量的读写校验与资料库进度条接口返回 + 页面结构；
  5. 订单已确认面板内单个槽位 OCR:'' 不再触发「不在前台」退避循环。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from sfa_web import db
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.farm_core import garden_orders as gos
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_roster as fr

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"


def _insert_user(email: str) -> int:
    from sfa_web import config

    stamp = db.now()
    version = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, "user", f"用户-{email[:6]}", version, stamp, stamp, stamp)))
    return uid


def _client_as(app, uid: int):
    from fastapi.testclient import TestClient
    from sfa_web import security

    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    login = TestClient(app)
    login.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return login


# ================================================================ 1) 熄屏前好友采集顺序
def test_gate22afix4_collect_before_close_star_ordering():
    """runner.py 熄屏前穿插块必须位于 star_closed / power.enter_wait(close_star) 之前。"""
    src = (WEB / "adapter" / "runner.py").read_text(encoding="utf-8")
    pre_idx = src.index("熄屏前穿插开始")
    close_idx = src.index("star_closed = close_star_enabled()", pre_idx - 4000)
    # 熄屏前穿插块先于 star_closed 计算与 enter_wait(close_star=...) 调用
    assert pre_idx < close_idx, "熄屏前好友采集块必须在 star_closed 判定之前"
    enter_idx = src.index("power.enter_wait(planned_wait, close_star=star_closed", pre_idx)
    assert pre_idx < enter_idx, "熄屏前好友采集块必须在 power.enter_wait(close_star) 之前"
    # 块内必须使用 decide_insertion + run_once 并在结束后重算剩余等待
    block = src[pre_idx - 2500: close_idx]
    assert "decide_insertion(" in block
    assert "friend_collect_runner.run_once(" in block
    assert "next_wait = max(0.0, float(next_wait) - spent)" in block
    # 熄屏前已执行过穿插时，等待循环不再重复自动触发（仅保留手动 collect_requested 路径）
    assert "_fc_enter_wait_checked = bool(pre_fc_checked)" in src
    # 独立直跑（开关即时触发/无种植任务）先拉起星空再采集
    runner_src = (WEB / "services" / "friend_collect_runner.py").read_text(encoding="utf-8")
    assert '"aa", "start", "-a", "EntryAbility"' in runner_src
    assert "独立直跑" in runner_src


# ================================================================ 2) 解析 / 建库 / 校准 / 回家
def test_gate22afix4_parse_friend_total_and_prune_quota():
    assert fh.parse_friend_total("好友数量(296/500)") == 296
    assert fh.parse_friend_total("好友数量（296/500）") == 296
    assert fh.parse_friend_total("296/500") == 296
    assert fh.parse_friend_total("无关文本") is None
    assert fh.parse_prune_quota("修剪次数：77/200") == (77, 200)
    assert fh.parse_prune_quota("修剪次数: 12 / 200") == (12, 200)
    assert fh.parse_prune_quota("没有配额") is None
    assert fh.parse_prune_quota("99/200") == (99, 200)


def test_gate22afix4_total_observed_persist_and_build_status(env):
    uid = _insert_user("g22afix4-build@example.com")
    fc.update_config(uid, {"record_friend_profile": True})
    fc.get_config(uid)
    assert fc.status(uid)["profile_build_status"] == "building"
    # OCR 读到好友总数 296 → 持久化（只增不减）
    assert fc.set_total_friends_observed(uid, 296) == 296
    assert fc.set_total_friends_observed(uid, 100) == 296
    st = fc.status(uid)
    assert st["total_friends_observed"] == 296
    assert st["roster_count"] == 0 and st["profile_build_status"] == "building"
    # 断点续建：已建库 1 人（0 < roster < total）→ 增量就绪
    fr.save_friend_profile(uid, {"star_id": "7000000001", "game_nickname": "星友甲"})
    st = fc.status(uid)
    assert st["roster_count"] == 1 and st["profile_build_status"] == "incremental_ready"
    # 全部入库 → done
    for i in range(2, 297):
        fr.save_friend_profile(uid, {"star_id": f"700000{i:04d}", "game_nickname": f"星友{i}"})
    st = fc.status(uid)
    assert st["roster_count"] == 296 and st["profile_build_status"] == "done"
    # 关闭记录好友信息 → off
    fc.update_config(uid, {"record_friend_profile": False})
    assert fc.status(uid)["profile_build_status"] == "off"


def test_gate22afix4_roster_traits_and_nicknames(env):
    uid = _insert_user("g22afix4-traits@example.com")
    saved = fr.save_friend_profile(uid, {"star_id": "7000001111", "game_nickname": "小星"})
    assert saved["saved"] is True
    assert fr.update_garden_traits(
        uid, star_id="7000001111", nickname="小星", garden_theme="standard",
        crop_variety_count=1, is_pure_garden=True, recent_crop_code="C01") is True
    entry = fr.get_roster_entry(uid, star_id="7000001111")
    assert entry["garden_theme"] == "standard" and entry["is_pure_garden"] == 1
    assert entry["crop_variety_count"] == 1 and entry["recent_crop_code"] == "C01"
    # 未入库但有 star_id → 插入轻量存根
    assert fr.update_garden_traits(
        uid, star_id="7000002222", nickname="新星", garden_theme="snow",
        crop_variety_count=3, is_pure_garden=False) is True
    # 无 star_id 且未入库 → 不写入
    assert fr.update_garden_traits(uid, nickname="路人", garden_theme="snow") is False
    assert "小星" in fr.roster_nicknames(uid) and "新星" in fr.roster_nicknames(uid)
    traits = fr.roster_traits_map(uid)
    assert traits["小星"]["is_pure_garden"] == 1
    assert traits["新星"]["garden_theme"] == "snow"
    # 刷新周期支持自定义天数
    import time as _time

    base = int(_time.time())
    assert fr.profile_capture_due(uid, nickname="小星", now=base + 3 * 86400,
                                  refresh_days=7) is False
    assert fr.profile_capture_due(uid, nickname="小星", now=base + 3 * 86400,
                                  refresh_days=2) is True


def test_gate22afix4_quota_delta_calibration_and_home_anchor():
    harvester = fh.FriendHarvester.__new__(fh.FriendHarvester)
    harvester._quota_mode = ""
    # 已用口径：77 → 74 表示采了 3 朵（remaining 口径）；先验证递增（used）
    assert harvester._calibrate_quota_delta((70, 200), (77, 200)) == 7
    assert harvester._quota_mode == "used"
    # 递减（remaining 口径）
    harvester._quota_mode = ""
    assert harvester._calibrate_quota_delta((77, 200), (74, 200)) == 3
    assert harvester._quota_mode == "remaining"
    assert harvester._calibrate_quota_delta(None, (77, 200)) is None
    # 回家锚点 x≈0.88W, y≈0.765H → (554, 1088)
    assert fh._px_point(fh.HOME_BUTTON_ANCHOR) == (554, 1088)
    # 好友入口锚点 x≈0.89W, y≈0.905H → (561, 1287)
    assert fh._px_point(fh.FRIEND_ENTRY_ANCHOR) == (561, 1287)
    # 大剪刀框域：x∈[0.33W,0.67W], y∈[0.85H,0.95H]
    box = fh._px_box(fh.BIG_SCISSORS_BOX_NORM)
    assert box == (208, 1209, 422, 1351), box
    # 大剪刀按钮中心 (315, 1280) 位于框内
    bx, by = fh._px_point(fh.BIG_SCISSORS_ANCHOR)
    assert box[0] <= bx <= box[2] and box[1] <= by <= box[3]
    # 源码包含 回家 锚点点击与失败 Back 兜底
    src = (WEB / "farm_core" / "friend_harvest.py").read_text(encoding="utf-8")
    assert "HOME_BUTTON_ANCHOR" in src and "self._back()" in src


# ================================================================ 3) 纯种/混种/主题排序
def test_gate22afix4_purity_mixed_strategy_and_theme_ranking():
    pure = fh.evaluate_garden_purity(["粉色初心蕊"] * 6)
    assert pure["is_pure_garden"] is True and pure["crop_variety_count"] == 1
    mixed = fh.evaluate_garden_purity(["玫瑰花", "玫瑰花", "玫瑰花", "百合花"])
    assert mixed["crop_variety_count"] == 2 and mixed["is_pure_garden"] is False
    assert mixed["major_ratio"] == 0.75

    # 混合园策略：pct80（主占比≥80%才整园连剪）/ pure_only / all
    assert fh.mixed_garden_harvest_allowed(False, 0.75, "pct80") is False
    assert fh.mixed_garden_harvest_allowed(False, 0.80, "pct80") is True
    assert fh.mixed_garden_harvest_allowed(False, 0.95, "pure_only") is False
    assert fh.mixed_garden_harvest_allowed(True, 1.0, "pure_only") is True
    assert fh.mixed_garden_harvest_allowed(False, 0.2, "all") is True

    # 主题识别：纯白高亮低饱和 → snow；常规土色 → standard
    white = np.full((1422, 630, 3), 245, dtype=np.uint8)
    assert fh.classify_garden_theme(white) == "snow"
    hsv = np.zeros((1422, 630, 3), dtype=np.uint8)
    hsv[:, :, 0] = 15
    hsv[:, :, 1] = 150
    hsv[:, :, 2] = 160
    soil = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    assert fh.classify_garden_theme(soil) == "standard"
    assert fh.classify_garden_theme(None) == "other"

    # 排序权重：标准土色纯种园(0) < 标准混种(1) < 其他(2) < 白雪(3)；关闭优先时全部同权
    assert fh.garden_theme_rank("standard", True) == 0
    assert fh.garden_theme_rank("standard", False) == 1
    assert fh.garden_theme_rank("snow", True) == 3
    assert fh.garden_theme_rank("snow", False, prefer=False) == 0
    # 按排序键排序：标准纯种园排最前，白雪/混种靠后
    gardens = [
        {"name": "雪园", "theme": "snow", "pure": True},
        {"name": "混种标准园", "theme": "standard", "pure": False},
        {"name": "纯种标准园", "theme": "standard", "pure": True},
    ]
    ordered = sorted(gardens, key=lambda g: fh.garden_theme_rank(g["theme"], g["pure"]))
    assert [g["name"] for g in ordered] == ["纯种标准园", "混种标准园", "雪园"]


def test_gate22afix4_frame_purity_clustering():
    frame = np.zeros((1422, 630, 3), dtype=np.uint8)
    # 同一主色（粉红）两块 → 纯种
    frame[:, :, :] = (180, 180, 255)
    hits = [{"center": (150, 700)}, {"center": (300, 700)}]
    purity = fh.evaluate_frame_purity(frame, hits)
    assert purity["crop_variety_count"] == 1 and purity["is_pure_garden"] is True
    # 两种明显不同的色相 → 混种
    frame2 = frame.copy()
    frame2[650:800, 100:236] = (255, 120, 60)    # 蓝色花
    frame2[650:800, 250:386] = (60, 220, 60)     # 绿色花
    purity2 = fh.evaluate_frame_purity(frame2, hits)
    assert purity2["crop_variety_count"] == 2 and purity2["is_pure_garden"] is False


# ================================================================ 4) 高级设置 + 进度条接口 + 页面
def test_gate22afix4_advanced_config_roundtrip(client):
    uid = _insert_user("g22afix4-cfg@example.com")
    login = _client_as(client.app, uid)
    r = login.patch("/api/v1/collect/config", json={
        "prefer_pure_easy_theme": False,
        "mixed_garden_strategy": "pure_only",
        "profile_refresh_days": 14,
        "profile_build_limit": 30,
        "max_harvest_per_friend": 12,
        "bottom_bar_max_pages": 12,
    })
    assert r.status_code == 200, r.text
    cfg = r.json()["config"]
    assert cfg["prefer_pure_easy_theme"] is False
    assert cfg["mixed_garden_strategy"] == "pure_only"
    assert cfg["profile_refresh_days"] == 14
    assert cfg["profile_build_limit"] == 30
    assert cfg["max_harvest_per_friend"] == 12
    assert cfg["bottom_bar_max_pages"] == 12
    # 越界与非法枚举 → 400
    assert login.patch("/api/v1/collect/config",
                       json={"profile_refresh_days": 0}).status_code == 400
    assert login.patch("/api/v1/collect/config",
                       json={"profile_build_limit": 101}).status_code == 400
    assert login.patch("/api/v1/collect/config",
                       json={"max_harvest_per_friend": 201}).status_code == 400
    assert login.patch("/api/v1/collect/config",
                       json={"bottom_bar_max_pages": 31}).status_code == 400
    assert login.patch("/api/v1/collect/config",
                       json={"mixed_garden_strategy": "bogus"}).status_code == 400
    # 刷新页面后回显一致（get_config 再读）
    st = login.get("/api/v1/collect/status").json()
    assert st["config"]["mixed_garden_strategy"] == "pure_only"
    assert st["config"]["max_harvest_per_friend"] == 12
    assert "total_friends_observed" in st and "profile_build_status" in st


def test_gate22afix4_collect_page_profile_card_and_advanced_contract(client):
    uid = _insert_user("g22afix4-page@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/collect").text
    js = (WEB / "static" / "collect.js").read_text(encoding="utf-8")
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    # 资料库进度卡片位于 KPI 之下、模式区之上
    for marker in ('id="collectProfileCard"', 'id="collectProfileBadge"',
                   'id="collectProfileCount"', 'id="collectProfileBar"',
                   'id="collectProfileFill"', "好友资料库",
                   'id="collectPreferPure"', 'id="collectMixedStrategy"',
                   'id="collectProfileRefreshDays"', 'id="collectProfileBuildLimit"',
                   'id="collectMaxPerFriend"', 'id="collectBottomBarPages"',
                   "目标占比 ≥ 80% 才采", "仅采纯种（跳过混种）", "不挑花整园连剪",
                   "优先纯种与易识别主题（白雪/混种降权）"):
        assert marker in html, f"collect.html 缺少 {marker}"
    assert html.index('id="collectKpiGrid"') < html.index('id="collectProfileCard"')
    assert html.index('id="collectProfileCard"') < html.index('id="collectModeTypeSeg"')
    assert html.index('id="collectPager"') < html.index('id="collectAdvanced"')
    # JS 渲染进度条与提交新配置
    for token in ("renderProfileProgress", "collectPreferPure", "collectMixedStrategy",
                  "profile_refresh_days", "profile_build_limit", "max_harvest_per_friend",
                  "bottom_bar_max_pages", "资料库 ", "建库中", "增量就绪"):
        assert token in js, f"collect.js 缺少 {token}"
    for token in (".collect-profile-card", ".collect-profile-bar", "height: 4px",
                  "var(--accent)"):
        assert token in css, f"app.css 缺少 {token}"
    # 4 格 KPI 依然无外套框、顶栏单行横排覆盖规则仍在
    assert ".collect-kpi-card-panel { border: 0" in css
    assert ".collect-page .collect-head-card > .panel-body" in css


# ================================================================ 5) 订单 OCR:'' 误判修复
def test_gate22afix4_order_slot_unreadable_no_foreground_misjudge(env):
    # 构造对象：不需要完整 GardenOrders 初始化
    orders = object.__new__(gos.GardenOrders)
    logs: list[str] = []
    orders.runner = SimpleNamespace(log=logs.append)
    uid = _insert_user("g22afix4-order@example.com")
    from sfa_web.services import digital_twin

    digital_twin.ensure_order_slots(uid, 5)
    # 预先写入一条刷新中台账（ready_at 未来 1 小时）
    future = int(__import__("time").time()) + 3600
    digital_twin.upsert_order_slot(uid, 2, {
        "status": "refreshing", "ready_at": future,
        "slot_box_json": {"timer_box": [100, 200, 300, 240]}, "last_synced_at": 1})
    exc = gos.OrderViewUnavailable("花园订单槽位倒计时未能读清（OCR：''）。")
    # 已有有效原台账 → 保留原台账，仅打日志，绝不抛异常
    orders._twin_slot_unreadable(uid, digital_twin, 2,
                                 {"timer_box": [100, 200, 300, 240]}, exc)
    slot2 = [r for r in digital_twin.list_order_slots(uid) if int(r["slot_no"]) == 2][0]
    assert int(slot2["ready_at"]) == future, "已有刷新中台账应保留原到期时间"
    assert any("保留原台账" in line for line in logs), logs
    # 无原台账的槽位 → 标记 unknown + 10 分钟复查（不是 900 秒死退避，也不抛异常）
    orders._twin_slot_unreadable(uid, digital_twin, 3,
                                 {"timer_box": [100, 200, 300, 240]}, exc)
    slot3 = [r for r in digital_twin.list_order_slots(uid) if int(r["slot_no"]) == 3][0]
    assert slot3["status"] == "unknown"
    assert int(slot3["ready_at"]) - int(__import__("time").time()) <= 605
    assert any("不视为不在前台" in line for line in logs), logs


def test_gate22afix4_order_source_guards_and_diag_log():
    src = (WEB / "farm_core" / "garden_orders.py").read_text(encoding="utf-8")
    # _step_twin 槽位循环捕获 OrderViewUnavailable → 降级，不让其逃逸到 900s 退避
    assert "except OrderViewUnavailable as exc:" in src
    assert "_twin_slot_unreadable(" in src
    # read_slot_timer 未读清前打印裁剪框与原始/增强 OCR 摘要
    assert "裁剪框 [" in src and "原始 OCR" in src and "增强 OCR" in src
    # 已确认面板时 _step_twin 才会走到 loop；确认 try/except 位于 _step_twin 调用点内
    loop_idx = src.index("self._twin_process_slot(\n                        uid, digital_twin, slot_no, observation, current,")
    assert src[loop_idx - 160: loop_idx].find("try:") >= 0
    # 常量 600 秒（10 分钟）复查
    assert "SLOT_UNREADABLE_RETRY_SECONDS = 600" in src


def test_gate22afix4_db_v30_migration_idempotent(env):
    from sfa_web import config

    db.init()
    db.init()
    conn = sqlite3.connect(config.get().db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 32
    fc_cols = {row[1] for row in conn.execute("PRAGMA table_info(friend_collect_config)")}
    assert {"prefer_pure_easy_theme", "mixed_garden_strategy", "profile_refresh_days",
            "profile_build_limit", "max_harvest_per_friend", "bottom_bar_max_pages",
            "total_friends_observed"} <= fc_cols
    fr_cols = {row[1] for row in conn.execute("PRAGMA table_info(user_friend_roster)")}
    assert {"garden_theme", "crop_variety_count", "is_pure_garden",
            "recent_crop_code"} <= fr_cols
    conn.close()
