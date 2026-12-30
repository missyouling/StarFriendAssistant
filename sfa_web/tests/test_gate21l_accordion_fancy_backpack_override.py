"""Gate 21L：自动种植终态收口（手风琴三卡 + 花式种植所见即所得 + 吸顶 Toast + 背包库存每日同步 + 低库存自动接管）。

覆盖：
  1. 背包库存数字清洗解析（含 `2,409` 千分位逗号）、每日 1 次防重入与写回 crop_catalog.stock_qty；
  2. 低库存自动切单作物补种 → 库存达标后自动恢复原策略的完整状态机（主策略快照不被破坏）；
  3. 花式种植自定义预置方案保存/加载/删除接口 + 预估成型耗时计算；
  4. 顶栏当前生效策略渲染、三卡默认折叠手风琴、单作物开关与 3 推荐方案互斥、
     运行选项 4×2 网格（种植批次进度对齐时间线无分钟输入框）、统一吸顶 Toast、无散落「已保存」文字；
  5. DB v25 幂等迁移（reserve_override_json / backpack_synced_date / user_fancy_presets）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin, planting_policy
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
NOW = 1_800_000_000.0


def _insert_user(email: str, *, role: str = "user") -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, role, "星海管理员" if role == "admin" else f"用户-{email[:6]}",
         version, stamp, stamp, stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return client


def _make_crop(code: str, name: str, minutes: int, *, unlocked: bool = True,
               stock: int = 0, reserve: int = 0, action: str = "auto") -> dict:
    return {
        "crop_code": code, "name": name, "grow_minutes": minutes,
        "is_unlocked": unlocked, "stock_qty": stock, "reserve_min_qty": reserve,
        "reserve_action": action, "current_tier": 1, "harvested_qty": 0,
        "stage_tiers": [{"tier": 1, "need_qty": 10, "exp": 5},
                        {"tier": 2, "need_qty": 30, "exp": 8}],
    }


def _plots(count: int = 20) -> list[dict]:
    return [{"plot_no": no, "is_unlocked": no <= count, "state": "empty",
             "crop_code": ""} for no in range(1, 25)]


# ================================================================ 1) 背包库存解析与每日同步
def test_gate21l_backpack_stock_number_cleaning():
    assert bp.parse_stock_number("2,409") == 2409
    assert bp.parse_stock_number("1,039") == 1039
    assert bp.parse_stock_number("13,317朵") == 13317
    assert bp.parse_stock_number(" 2，409 ") == 2409
    assert bp.parse_stock_number("2409") == 2409
    assert bp.parse_stock_number("0") == 0
    assert bp.parse_stock_number("") is None
    assert bp.parse_stock_number("库存不足") is None
    assert bp.parse_stock_number("99999999999") is None
    assert bp.parse_stock_grid(["2,409", "", "1,039"], start_index=2) == {2: 2409, 4: 1039}


class _FakeDevice:
    def __init__(self, overrides=None, fail=None):
        self.calls: list[tuple] = []
        self.overrides = dict(overrides or {})
        self.fail = fail

    def recognize(self, image, name, language="eng", psm="6", whitelist=None, **kw):
        self.calls.append((name, psm, language, whitelist))
        if self.fail is not None:
            raise self.fail
        for prefix, text in self.overrides.items():
            if name.startswith(prefix):
                return text
        if name.startswith("bp_title"):
            return "我的背包"
        return ""


class _FakeEngine:
    def __init__(self, runner, shots):
        self.runner = runner
        self.shots = list(shots)
        self.clicks: list[tuple[int, int]] = []
        self.shot_calls = 0
        self.swipes: list[tuple] = []

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _screenshot(self):
        idx = min(self.shot_calls, len(self.shots) - 1)
        self.shot_calls += 1
        return self.shots[idx]

    def _swipe(self, start, end):
        self.swipes.append((tuple(start), tuple(end)))


def _make_backpack_engine(uid: int, device, *, shots=None, logs=None):
    garden = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    panel = Image.new("RGB", (gp.REF_W, gp.REF_H), (235, 240, 248))
    logs = logs if logs is not None else []
    runner = SimpleNamespace(owner_user_id=uid, device=device,
                             log=logs.append, wait=lambda seconds: None)
    engine = _FakeEngine(runner, shots or [panel, garden])
    return engine, garden, logs


def test_gate21l_backpack_daily_collect_writes_stock_and_dedupes(env):
    uid = _insert_user("g21l-backpack@example.com")
    device = _FakeDevice({
        "bp_stock_0_0": "2,409", "bp_stock_0_1": "1,039",
        "bp_stock_0_2": "37", "bp_stock_1_0": "0",
    })
    engine, garden, logs = _make_backpack_engine(uid, device)
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is True
    codes = bp.unlocked_crop_codes()
    assert len(codes) >= 3
    rows = {row["crop_code"]: int(row["stock_qty"] or 0)
            for row in db.q("SELECT crop_code, stock_qty FROM crop_catalog")}
    assert rows[codes[0]] == 2409 and rows[codes[1]] == 1039 and rows[codes[2]] == 37
    assert rows[codes[4]] == 0
    assert bp.backpack_synced_day(uid) == gp.game_day(NOW)
    assert any("[背包]" in line for line in logs)
    # 每次仅 2 次点击：点开背包 + 关闭返回
    assert len(engine.clicks) == 2

    # 同日第二次：跳过，不再 OCR / 点击
    calls_before = len(device.calls)
    clicks_before = len(engine.clicks)
    second = bp.collect_if_due(engine, garden, now=NOW + 600)
    assert second.get("skipped") is True and second.get("reason") == "backpack_not_due"
    assert len(device.calls) == calls_before
    assert len(engine.clicks) == clicks_before

    # 跨日自动重采
    device.overrides["bp_stock_0_0"] = "3,000"
    engine.shot_calls = 0
    next_day = bp.collect_if_due(engine, garden, now=NOW + 86400)
    assert next_day["collected"] is True
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?",
                     (codes[0],))["stock_qty"]) == 3000
    assert bp.backpack_synced_day(uid) == gp.game_day(NOW + 86400)


def test_gate21l_backpack_overflow_rows_swipe_and_failure_isolation(env):
    uid = _insert_user("g21l-backpack-more@example.com")
    # 解锁全部 18 种，触发上滑补采第 5 行
    db.ex("UPDATE crop_catalog SET is_unlocked = 1")
    codes = bp.unlocked_crop_codes()
    assert len(codes) > 16
    device = _FakeDevice({"bp_stock_0_0": "11", "bp_stock_0_1": "22"})
    garden = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    panel = Image.new("RGB", (gp.REF_W, gp.REF_H), (235, 240, 248))
    runner = SimpleNamespace(owner_user_id=uid, device=device,
                             log=lambda s: None, wait=lambda seconds: None)
    engine = _FakeEngine(runner, [panel, panel, garden])
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result["collected"] is True
    assert len(engine.swipes) == 1
    assert result["stocks"].get(codes[0]) == 11
    assert result["stocks"].get(codes[1]) == 22

    # 识别异常：温和日志 + 安全返回，不抛出、不阻塞主循环
    uid2 = _insert_user("g21l-backpack-fail@example.com")
    bad = _FakeDevice(fail=RuntimeError("ocr crash"))
    logs: list[str] = []
    engine2, garden2, _ = _make_backpack_engine(uid2, bad, logs=logs)
    # 面板标题同样会抛异常 → 走异常隔离分支
    res2 = bp.collect_if_due(engine2, garden2, now=NOW)
    assert res2 is not None and res2["collected"] is False
    assert any("[背包]" in line for line in logs)
    # 识别异常也已占用当日唯一窗口，避免每轮重复打扰收种
    assert bp.backpack_synced_day(uid2) == gp.game_day(NOW)


# ================================================================ 2) 低库存保底自动接管与恢复
def test_gate21l_reserve_override_enters_and_restores_original_policy(env):
    uid = _insert_user("g21l-reserve@example.com")
    digital_twin.ensure_plots(uid)
    # 用户原策略：极速升阶（主策略配置不得被保底接管破坏）
    planting_policy.update_policy(uid, {
        "mode": "fast_leveling", "day_start": "09:00", "day_end": "21:00",
        "day_min_minutes": 60, "low_stock_action": "plant_first"})
    before = planting_policy.get_policy(uid)
    assert before["mode"] == "fast_leveling"
    # 蓝色听海铃配置保底数量 3、补种动作、库存 0
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C08", "stock_qty": 0, "reserve_min_qty": 3,
        "reserve_action": "plant"})

    state = planting_policy.policy_state(uid)
    override = state["reserve_override"]
    assert override["active"] is True
    assert override["crop_code"] == "C08"
    assert override["crop_name"] == "蓝色听海铃"
    assert override["label"] == "保底补种 · 蓝色听海铃（达标后恢复原策略）"
    assert state["active_strategy"]["reserve_active"] is True
    assert state["active_strategy"]["display"] == "保底补种 · 蓝色听海铃（达标后恢复原策略）"
    assert state["effective_mode"] == "single_crop"
    # 用户主策略原封不动
    stored = planting_policy.get_policy(uid)
    assert stored["mode"] == "fast_leveling"
    assert stored["day_start"] == "09:00" and stored["day_min_minutes"] == 60

    # 决策层：下一轮按单作物 C08 补种
    decision = planting_policy.decision_for_cycle(uid, "C05", plots=_plots(20), now=NOW)
    assert decision.mode == "single_crop"
    assert decision.plot_crop_plan
    assert set(decision.plot_crop_plan.values()) == {"C08"}
    assert "低库存保底补种" in decision.summary_text

    # 收获补足 3 朵 → 自动退出接管态并恢复原策略
    for no in (1, 2, 3):
        digital_twin.update_plot(uid, no, {
            "is_unlocked": True, "state": "mature", "crop_code": "C08",
            "planted_at": 100, "mature_at": 200, "data_source": "server_planted"})
    result = digital_twin.mark_plots_harvested(uid, [1, 2, 3], now=int(NOW))
    assert result["harvested_by_crop"] == {"C08": 3}
    assert result["reserve_override"]["restored"] is True
    assert result["reserve_override"]["original_mode"] == "fast_leveling"
    after = planting_policy.get_policy(uid)
    assert after["reserve_override"] == {}
    assert after["mode"] == "fast_leveling"
    assert after["day_start"] == "09:00" and after["day_min_minutes"] == 60
    restored_state = planting_policy.policy_state(uid)
    assert restored_state["reserve_override"]["active"] is False
    assert restored_state["effective_mode"] == "fast_leveling"
    assert restored_state["active_strategy"]["reserve_active"] is False
    assert restored_state["active_strategy"]["display"].startswith("极速升阶")


def test_gate21l_reserve_override_ignores_friend_harvest_only_target(env):
    uid = _insert_user("g21l-reserve-friend@example.com")
    digital_twin.ensure_plots(uid)
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C05", "stock_qty": 1, "reserve_min_qty": 4,
        "reserve_action": "friend_harvest"})
    res = planting_policy.reconcile_reserve_override(uid, trigger="test")
    assert res["active"] is False and res["restored"] is False
    assert planting_policy.get_policy(uid)["reserve_override"] == {}


def test_gate21l_policy_api_exposes_active_strategy_and_reserve_override(client):
    uid = _insert_user("g21l-policy-api@example.com")
    login = _client_as(client.app, uid)
    planting_policy.update_policy(uid, {"mode": "long_cycle"})
    body = login.get("/api/v1/twin/policy").json()
    assert body["ok"] is True
    assert body["effective_mode"] == "long_cycle"
    assert body["active_strategy"]["display"] == "长效省电"
    assert body["reserve_override"]["active"] is False
    assert "fancy_estimate" in body
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C08", "stock_qty": 0, "reserve_min_qty": 2,
        "reserve_action": "plant"})
    body2 = login.get("/api/v1/twin/policy").json()
    assert body2["reserve_override"]["active"] is True
    assert body2["reserve_override"]["crop_code"] == "C08"
    assert body2["active_strategy"]["display"].startswith("保底补种 · 蓝色听海铃")
    # 主策略仍保留长效省电（未被临时接管覆盖）
    assert body2["policy"]["mode"] == "long_cycle"


# ================================================================ 3) 花式种植自定义预置 + 预估耗时
def test_gate21l_fancy_completion_estimate():
    crops = [
        _make_crop("C05", "粉色筑梦花", 30),
        _make_crop("C08", "蓝色听海铃", 60),
        _make_crop("C09", "珊瑚星云球", 120),
    ]
    est = ps.estimate_fancy_completion(
        {"1": "C05", "2": "C08", "3": "C05", "6": "C05"}, crops)
    assert est["total_minutes"] == 60
    assert est["label"] == "1 小时"
    assert est["parallel_plots"] == 4 and est["assigned_cells"] == 4
    assert est["dominant_crop_code"] == "C08"
    assert est["by_crop"]["C05"]["count"] == 3
    fast = ps.estimate_fancy_completion({"1": "C05", "2": "C05"}, crops)
    assert fast["total_minutes"] == 30 and fast["label"] == "30 分钟"
    empty = ps.estimate_fancy_completion({}, crops, fallback_crop_code="C09")
    assert empty["total_minutes"] == 120 and empty["label"] == "2 小时"
    assert ps.estimate_fancy_completion({}, crops)["total_minutes"] == 0


def test_gate21l_fancy_preset_crud_and_isolation(client):
    uid = _insert_user("g21l-fancy@example.com")
    other = _insert_user("g21l-fancy-other@example.com")
    login = _client_as(client.app, uid)
    other_login = _client_as(client.app, other)

    bad = login.post("/api/v1/twin/fancy-presets", json={"name": "", "custom_plan": {"1": "C05"}})
    assert bad.status_code == 400
    empty = login.post("/api/v1/twin/fancy-presets", json={"name": "空画板", "custom_plan": {}})
    assert empty.status_code == 400
    bad_code = login.post("/api/v1/twin/fancy-presets",
                          json={"name": "坏编码", "custom_plan": {"1": "C99"}})
    assert bad_code.status_code == 400

    created = login.post("/api/v1/twin/fancy-presets", json={
        "name": "夏日星空", "custom_plan": {"1": "C05", "2": "C08", "5": "C05"}})
    assert created.status_code == 200
    preset = created.json()["preset"]
    assert preset["name"] == "夏日星空"
    assert preset["custom_plan"] == {"1": "C05", "2": "C08", "5": "C05"}

    # 同名再次保存 → 覆盖更新而非新增
    updated = login.post("/api/v1/twin/fancy-presets", json={
        "name": "夏日星空", "custom_plan": {"1": "C03"}})
    assert updated.status_code == 200
    assert updated.json()["preset"]["id"] == preset["id"]
    assert updated.json()["preset"]["custom_plan"] == {"1": "C03"}

    listing = login.get("/api/v1/twin/fancy-presets").json()
    assert listing["ok"] is True and listing["total"] == 1
    assert listing["presets"][0]["name"] == "夏日星空"
    # 严格用户隔离
    assert other_login.get("/api/v1/twin/fancy-presets").json()["total"] == 0
    assert other_login.delete(f"/api/v1/twin/fancy-presets/{preset['id']}").status_code == 404

    # 预估接口
    est = login.post("/api/v1/twin/fancy-presets/estimate",
                     json={"custom_plan": {"1": "C05", "2": "C08"}}).json()
    assert est["ok"] is True and est["estimate"]["total_minutes"] == 60

    removed = login.delete(f"/api/v1/twin/fancy-presets/{preset['id']}")
    assert removed.status_code == 200 and removed.json()["deleted"] is True
    assert login.get("/api/v1/twin/fancy-presets").json()["total"] == 0
    assert login.delete(f"/api/v1/twin/fancy-presets/{preset['id']}").status_code == 404

    # 保存花式方案后 /policy 返回预估与生效策略
    planting_policy.update_policy(uid, {
        "mode": "custom_blocks", "custom_plan": {"1": "C05", "2": "C08"}})
    state = login.get("/api/v1/twin/policy").json()
    assert state["effective_mode"] == "custom_blocks"
    assert state["active_strategy"]["display"].startswith("花式种植 · ")
    assert state["fancy_estimate"]["total_minutes"] == 60


# ================================================================ 4) DB v25 迁移与 Web 契约
def test_gate21l_db_v25_migration_idempotent(env):
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("PRAGMA user_version = 24")
    raw.commit()
    raw.close()
    db.init()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 30
    policy_cols = {row[1] for row in check.execute("PRAGMA table_info(user_planting_policy)")}
    profile_cols = {row[1] for row in check.execute("PRAGMA table_info(user_game_profile)")}
    tables = {row[0] for row in check.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "reserve_override_json" in policy_cols
    assert "backpack_synced_date" in profile_cols
    assert "user_fancy_presets" in tables
    check.close()
    # 批次对齐等待间隔固定 15 分钟（忽略传入值）
    uid = _insert_user("g21l-mig@example.com")
    planting_policy.update_policy(uid, {"batch_align_enabled": True,
                                        "batch_align_max_wait_min": 99})
    policy = planting_policy.get_policy(uid)
    assert policy["batch_align_enabled"] is True
    assert policy["batch_align_max_wait_min"] == 15
    assert planting_policy.convergence_window_minutes(uid) == 15


def test_gate21l_web_accordion_toast_and_fancy_contract(client):
    uid = _insert_user("g21l-web@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    js = (STATIC / "farm.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")

    # 4.1 顶栏生效策略 + 吸顶 Toast
    assert 'id="activeStrategyBadge"' in html
    assert html.index('id="activeStrategyBadge"') < html.index('id="live"')
    assert 'id="farmToast"' in html and 'role="status"' in html
    for token in ("showFarmToast", "activeStrategyBadge", "active_strategy",
                  "reserve_override", "strategy-active-badge"):
        assert token in js, f"farm.js 缺少生效策略/Toast 逻辑 {token}"
    # 不再有散落卡片内的已保存元素
    assert 'id="strategySaveHint"' not in html and 'id="strategyAlignHint"' not in html
    assert "strategySaveHint" not in js and "strategyAlignHint" not in js

    # 4.2 三张默认折叠手风琴卡，取消 4 个 Tab
    assert 'id="strategyModeSeg"' not in html and "data-strategy-mode" not in html
    assert "data-strategy-mode" not in js
    for marker in ('id="strategyCard"', 'id="fancyCard"', 'id="farmOptionsCard"',
                   'id="strategyAccordionToggle"', 'id="fancyAccordionToggle"',
                   'id="optionsAccordionToggle"', 'id="strategyAccordionBody"',
                   'id="fancyAccordionBody"', 'id="optionsAccordionBody"'):
        assert marker in html, f"缺少手风琴标记 {marker}"
    # 首屏三卡默认全部折叠
    for toggle_id, body_id in (
            ("strategyAccordionToggle", "strategyAccordionBody"),
            ("fancyAccordionToggle", "fancyAccordionBody"),
            ("optionsAccordionToggle", "optionsAccordionBody")):
        seg = html[html.index(f'id="{toggle_id}"'):]
        tag = seg[:seg.index(">")]
        assert 'aria-expanded="false"' in tag
        body_tag = html[html.index(f'id="{body_id}"'):]
        assert body_tag[:body_tag.index(">")].rstrip().endswith("hidden")
    for token in ("renderAccordion", "toggleAccordion", "accordionOpen",
                  "strategyAccordionToggle", "ACCORDIONS"):
        assert token in js, f"farm.js 缺少手风琴逻辑 {token}"

    # 4.3 种植策略卡：单作物开关 + 3 推荐方案互斥
    strategy_block = html[html.index('id="strategyCard"'):html.index('id="fancyCard"')]
    assert 'id="strategySingleToggle"' in strategy_block
    assert 'id="f-minutes"' in strategy_block and 'id="f-crop"' in strategy_block
    assert "推荐方案" in strategy_block
    strategy_src = (WEB / "farm_core" / "planting_strategy.py").read_text(encoding="utf-8")
    assert 'title="极速升阶"' in strategy_src
    for removed_text in ("系统推荐方案", "昼夜分时", "极速冲级", "拼积木配田"):
        assert removed_text not in html, f"仍残留旧 Tab 文案 {removed_text}"
    for token in ("strategySingleToggle", "adoptStrategyPlan('single_crop')",
                  "applyFancyPlan", "strategyAdoptedKey", "strategySingleState",
                  "data-adopt-plan"):
        assert token in js, f"farm.js 缺少互斥逻辑 {token}"

    # 4.4 花式种植：仅唯一 6×4 画板（无重复文本列表），预置/保存/删除/预估
    assert 'id="strategyPixelPreview"' not in html and "strategyPixelPreview" not in js
    assert 'id="strategyApplyPreset"' not in html and "strategyApplyPreset" not in js
    fancy_block = html[html.index('id="fancyCard"'):html.index('id="farmOptionsCard"')]
    assert fancy_block.count('id="strategyBoard"') == 1
    for marker in ('id="strategyPixelPresets"', 'id="strategyBrushBar"',
                   'id="strategyBoard"', 'id="fancyEstimate"', 'id="strategyFancyApply"',
                   'id="fancyPresetName"', 'id="fancyPresetSave"', "应用方案",
                   "预估成型耗时"):
        assert marker in fancy_block, f"花式种植缺少 {marker}"
    for token in ("computeFancyEstimate", "renderFancyEstimate", "loadFancyPresets",
                  "saveFancyPreset", "deleteFancyPreset", "loadPixelPreset",
                  "loadCustomPreset", "/api/v1/twin/fancy-presets",
                  "data-fancy-preset", "data-fancy-delete", "应用方案"):
        assert token in js, f"farm.js 缺少花式种植逻辑 {token}"
    for preset in ("heart", "star", "rainbow", "checker", "gradient", "frame"):
        assert preset in js, f"缺少内置像素画模板 {preset}"
    # 点击已有作物格清除
    assert "直接清除该格作物" in js

    # 4.5 运行选项：8 个设置行（4×2 网格），批次对齐固定 15 分钟无分钟输入框
    options_block = html[html.index('id="farmOptionsCard"'):]
    assert options_block.count('class="setting-row"') == 8
    assert 'id="strategyBatchAlign"' in options_block
    assert "种植批次进度对齐时间线" in options_block
    assert "默认等待间隔时间 15 分钟" in options_block
    assert 'id="strategyBatchWait"' not in html and "strategyBatchWait" not in js
    assert "最大等待间隔（分钟）" not in html
    options_region = options_block[options_block.index('class="farm-rows'):]
    assert options_region.index('id="cloud-vlm-row"') < options_region.index('id="strategyAlignRow"')

    # 4.6 Gate 21L 样式段：吸顶 Toast / 手风琴 / 三列方案 / 零硬编码色值
    section = css[css.index("Gate 21L · 自动种植终态收口"):]
    assert ".farm-toast" in section
    toast_css = section[section.index(".farm-toast {"):]
    toast_css = toast_css[:toast_css.index("}")]
    assert "position: sticky" in toast_css and "top:" in toast_css
    for token in (".accordion-toggle", ".accordion-summary", ".accordion-chevron",
                  ".strategy-single-row", ".strategy-single-toggle",
                  ".strategy-plan-grid", "repeat(3, minmax(0, 1fr))",
                  ".fancy-preset-item", ".fancy-preset-del", ".fancy-estimate",
                  ".strategy-active-badge"):
        assert token in section, f"app.css Gate 21L 缺少 {token}"
    assert "#" not in section and "rgb(" not in section and "rgba(" not in section
