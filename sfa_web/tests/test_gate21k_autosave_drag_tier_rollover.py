"""Gate 21K：满档自动进阶 + 全局自动保存/四方案卡 + 进度列对齐 + 拖拽排布 + 样本页细节收口。"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import config, db, security
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.services import digital_twin, planting_policy, sample_registry

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
TEMPLATES = WEB / "templates"
STATIC = WEB / "static"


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


# ================================================================ 1) 满档自动进阶与极速冲级重算
def test_gate21k_normalize_tier_state_rolls_over_and_caps_at_max():
    crop = {"crop_code": "C05", "current_tier": 6, "harvested_qty": 600,
            "stage_tiers": [{"tier": i, "need_qty": need, "exp": 0}
                            for i, need in enumerate(
                                (20, 40, 80, 200, 400, 600, 800, 1000, 1200), 1)]}
    # 6 阶 600 朵（已满第 6 档门槛）→ 自动进阶 7 阶 0 朵
    assert ps.normalize_tier_state(crop) == (7, 0)
    gap = ps.next_tier_gap(crop)
    assert gap["current_tier"] == 7 and gap["harvested_qty"] == 0
    assert gap["is_maxed"] is False and gap["remaining_qty"] == 800
    # 跨多档循环：1 阶 2000 朵 → 连续进位直至满阶 9 阶、已培育归 0
    crop_high = dict(crop, current_tier=1, harvested_qty=99999)
    assert ps.normalize_tier_state(crop_high) == (9, 0)
    assert ps.next_tier_gap(crop_high)["is_maxed"] is True
    # 未达门槛保持原档位
    crop_mid = dict(crop, current_tier=6, harvested_qty=599)
    assert ps.normalize_tier_state(crop_mid) == (6, 599)
    assert ps.next_tier_gap(crop_mid)["remaining_qty"] == 1


def test_gate21k_recommended_fast_plan_no_zero_gap_after_rollover():
    crop = {"crop_code": "C05", "name": "粉色筑梦花", "grow_minutes": 30,
            "is_unlocked": True, "current_tier": 6, "harvested_qty": 600,
            "stage_tiers": [{"tier": i, "need_qty": need, "exp": 0}
                            for i, need in enumerate(
                                (20, 40, 80, 200, 400, 600, 800, 1000, 1200), 1)]}
    plots = [{"plot_no": no, "is_unlocked": True, "state": "empty"}
             for no in range(1, 21)]
    plans = ps.generate_recommended_plans([crop], plots, {}, {"fallback_crop_code": "C05"})
    fast = next(plan for plan in plans if plan.key == "fast_leveling")
    assert fast.remaining_qty == 800 and fast.rounds >= 1
    assert "差 0 朵" not in fast.summary
    assert all("差 0 朵" not in line for line in fast.bullets)
    assert fast.target_tier_from == 7


def test_gate21k_progress_api_rollover_and_harvest_accumulation(env):
    uid = _insert_user("g21k-rollover@example.com")
    # 手动校准 6 阶 600 朵 → 自动进阶为 7 阶 0 朵
    result = planting_policy.update_crop_progress(uid, {
        "crop_code": "C05", "current_tier": 6, "harvested_qty": 600})
    assert result["current_tier"] == 7 and result["harvested_qty"] == 0
    # 历史脏数据（直接写库 6 阶 600）读取目录时兼容修正并持久化
    db.ex("UPDATE crop_catalog SET current_tier = 6, harvested_qty = 600 WHERE crop_code = 'C05'")
    catalog = {row["crop_code"]: row for row in planting_policy.crop_strategy_catalog()}
    assert catalog["C05"]["current_tier"] == 7 and catalog["C05"]["harvested_qty"] == 0
    fixed = db.q1("SELECT current_tier, harvested_qty FROM crop_catalog WHERE crop_code = 'C05'")
    assert int(fixed["current_tier"]) == 7 and int(fixed["harvested_qty"]) == 0

    # 精准收获累加触发自动进阶：6 阶 599 朵 + 收获 1 朵 → 7 阶 0 朵，实时库存 +1
    db.ex("UPDATE crop_catalog SET current_tier = 6, harvested_qty = 599, stock_qty = 5"
          " WHERE crop_code = 'C05'")
    digital_twin.ensure_plots(uid)
    digital_twin.update_plot(uid, 1, {
        "is_unlocked": True, "state": "mature", "crop_code": "C05",
        "planted_at": 100, "mature_at": 200, "data_source": "server_planted"})
    digital_twin.mark_plots_harvested(uid, [1])
    row = db.q1("SELECT current_tier, harvested_qty, stock_qty FROM crop_catalog"
                " WHERE crop_code = 'C05'")
    assert int(row["current_tier"]) == 7 and int(row["harvested_qty"]) == 0
    assert int(row["stock_qty"]) == 6


def test_gate21k_policy_state_exposes_rolled_fast_rank(client):
    uid = _insert_user("g21k-state@example.com")
    login = _client_as(client.app, uid)
    db.ex("UPDATE crop_catalog SET current_tier = 6, harvested_qty = 600 WHERE crop_code = 'C05'")
    state = login.get("/api/v1/twin/policy").json()
    assert state["ok"] is True
    crop = next(item for item in state["available_crops"] if item["crop_code"] == "C05")
    assert crop["current_tier"] == 7 and crop["harvested_qty"] == 0
    assert crop["remaining_qty"] == 800


# ================================================================ 2) 齐步收敛唯一配置源
def test_gate21k_convergence_window_unified_user_policy(env):
    uid = _insert_user("g21k-conv@example.com")
    # 默认用户策略未开启批次对齐 → 唯一源返回 0（关闭合并）
    assert planting_policy.convergence_window_minutes(uid) == 0
    planting_policy.update_policy(uid, {
        "batch_align_enabled": True, "batch_align_max_wait_min": 22})
    # Gate 21L：等待间隔固定 15 分钟（忽略传入 22）
    assert planting_policy.get_policy(uid)["batch_align_max_wait_min"] == 15
    assert planting_policy.convergence_window_minutes(uid) == 15
    planting_policy.update_policy(uid, {"batch_align_enabled": False})
    assert planting_policy.convergence_window_minutes(uid) == 0
    # 无用户上下文时兼容回退旧 system_settings（仅后端只读兼容）
    sample_registry.update_policy({"hetero_convergence_minutes": 30})
    assert planting_policy.convergence_window_minutes(None) == 30
    assert planting_policy.convergence_window_minutes(uid) == 0


# ================================================================ 3) Web 契约：自动种植页 + 样本页
def test_gate21k_farm_page_single_crop_card_autosave_and_run_options_layout(client):
    uid = _insert_user("g21k-web@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    js = (STATIC / "farm.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")

    # 3.1 游戏个人资料：无重采按钮、无重复同步日期；复用系统聊天头像源
    profile = html[html.index('id="gameProfileCard"'):html.index('id="plotTwinCard"')]
    assert 'id="gameProfileRefresh"' not in html and "重采" not in profile
    assert "重采" not in js and "sync_label" in js
    assert 'data-avatar-seed=' in profile
    assert "/api/v1/avatar/" in js and "profile-avatar-img" in js
    assert "refreshGameProfile" not in js
    assert "/api/v1/twin/profile/refresh" not in js

    # 3.2 Gate 21L：单作物种植回退为单行开关形态，与 3 套推荐方案严格互斥
    assert "strategy-base-grid" not in html
    assert 'id="strategyPlanGrid"' in html
    single = html[html.index('id="strategySingleRow"'):html.index('id="strategyPlans"')]
    assert 'id="strategySingleToggle"' in single
    assert 'id="f-crop"' in single and 'id="f-minutes"' in single
    assert "单作物种植" in single
    assert html.index('id="strategySingleRow"') < html.index('id="strategyPlans"')
    assert "采用此方案" not in js and "重新采用" not in js
    assert "保存策略" not in html and "strategySaveRow" not in html
    assert 'id="strategySave"' not in html
    assert "function saveStrategy(" not in js and "saveStrategy:" not in js
    assert "生效中" in js and "已自动保存" in js
    assert "data-adopt-plan" in js and "adoptStrategyPlan" in js
    for token in ("commitStrategyPolicy", "scheduleProgressSave", "scheduleCustomAutoSave",
                  "autoPending", "flashStrategySaved", "ensureSingleCropMode"):
        assert token in js, f"farm.js 缺少自动保存逻辑 {token}"
    # 每行校准按钮移除
    assert "data-save-progress" not in js and "data-save-progress" not in html
    assert "校准</button>" not in html
    assert "校准</button>" not in js and "库存已校准" in js, \
        "farm.js 仅保留 Gate 21M 库存校准时间展示，不应有手动校准按钮文案"

    # 3.3 Gate 21L：批次进度对齐迁入运行选项 4×2 网格，固定 15 分钟无分钟输入框
    assert 'id="farmOptionsCard"' in html
    options_block = html[html.index('id="farmOptionsCard"'):]
    assert 'id="strategyBatchAlign"' in options_block
    assert 'id="strategyBatchWait"' not in options_block
    assert "种植批次进度对齐时间线" in options_block
    assert "默认等待间隔时间 15 分钟" in options_block
    strategy_only = html[html.index('id="strategyCard"'):html.index('id="farmOptionsCard"')]
    assert 'id="strategyBatchAlign"' not in strategy_only
    assert 'id="strategyBatchWait"' not in strategy_only
    assert 'id="strategyAlignHint"' not in options_block

    # 3.4 进度表固定列宽 CSS Grid（严格列对齐）+ 移动端折行
    gate21k_css = css[css.index("Gate 21K · 自动种植交互统一"):]
    assert ".farm-j .strategy-progress-row" in gate21k_css
    row_css = gate21k_css[gate21k_css.index(".farm-j .strategy-progress-row {"):]
    row_css = row_css[:row_css.index("}")]
    assert "display: grid" in row_css
    # Gate 23D：新增「已解锁/未解锁」胶囊列（auto），7 列内容严格同行不换行
    assert "grid-template-columns: minmax(150px, 1fr) auto 104px 128px 96px 96px 104px" in row_css
    assert "data-col=\"tier\"" in js and "data-col=\"qty\"" in js
    assert "data-progress-reserve-action" in js
    assert "@media (max-width: 520px)" in css and "repeat(2, minmax(0, 1fr))" in css
    assert ".farm-j .strategy-progress-field input:focus" in css
    focus_idx = css.index(".farm-j .strategy-progress-field input:focus")
    focus_blk = css[focus_idx:focus_idx + 280]
    for expected in ("border-color: var(--accent)", "outline: none", "box-shadow: none"):
        assert expected in focus_blk

    # 3.5 极速冲级过滤满阶 + 实时重算
    for token in ("computeFastRanking", "if (isMaxed) { return; }",
                  "Math.ceil(remaining / unlocked)", "rows.sort", "remaining_qty",
                  "total_minutes", "tier_need_qty"):
        assert token in js, f"farm.js 缺少极速冲级实时重算逻辑 {token}"

    # 3.6 拼积木拖拽排布（花种胶囊拖入 / 连续刷涂 / 格间互换）
    for token in ("pointerdown", "pointermove", "pointerup", "cellFromPoint",
                  "strategy-drag-ghost", "drag-over", "已互换第", "连续拖涂", "拖入第"):
        assert token in js, f"farm.js 缺少拖拽排布逻辑 {token}"
    for token in (".strategy-cell.drag-over", ".strategy-drag-ghost",
                  "touch-action: none", "strategy-dragging"):
        assert token in css, f"app.css 缺少拖拽样式 {token}"

    # 3.7 Gate 21K 样式段零硬编码色值
    section = css[css.index("Gate 21K · 自动种植交互统一"):]
    assert "#" not in section and "rgb(" not in section and "rgba(" not in section


def test_gate21k_samples_pager_hidden_and_duplicate_convergence_removed(client):
    admin_uid = _insert_user("g21k-samples-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_uid)
    html = admin.get("/app/settings?tab=samples").text
    js = (STATIC / "samples.js").read_text(encoding="utf-8")
    tpl = (TEMPLATES / "_settings_samples.html").read_text(encoding="utf-8")

    # 齐步收敛重复配置移除（仅后端 API 保留兼容读取）
    assert 'id="hetero-convergence-minutes"' not in html
    assert "齐步收敛合并窗口" not in html and "齐步收敛" not in tpl and "齐步收敛" not in js
    assert "hetero_convergence_minutes" not in js
    assert "hetero-convergence-minutes" not in js

    # 分页条：非通用样本视图或总页数 <= 1 时隐藏
    assert 'id="samplePager"' in html
    assert "total <= 0 || totalPages <= 1" in js
    assert "if (pager) { pager.hidden = true; }" in js
    render_block = js[js.index("function renderSamplePager"):]
    render_block = render_block[:render_block.index("function goSamplePage")]
    assert "totalPages <= 1" in render_block
    assert "String(state.view || 'samples') !== 'samples'" in render_block
