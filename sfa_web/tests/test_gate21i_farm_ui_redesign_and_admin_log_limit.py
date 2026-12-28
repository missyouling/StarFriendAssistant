"""Gate 21I：自动种植页重组瘦身 + 像素画预览 + 行内保底/批次对齐 + 日志设置迁入系统设置 + 样本页去重合并。"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import config, db, security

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


def test_gate21i_farm_page_reorganized_and_copy_slimmed(client):
    uid = _insert_user("g21i-farm@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    # 1.1 撤除独立「种植参数」卡片；基础作物字段并入策略卡；低频输入折叠进 + 高级参数
    assert "<h2>种植参数</h2>" not in html
    assert "种植参数" not in html
    assert html.count('class="order-adv') >= 1
    assert 'id="orderAdvanced"' in html
    assert 'id="strategyAdvanced"' not in html
    for marker in ('id="f-crop"', 'id="f-minutes"', 'id="f-interval"', 'id="f-scroll"',
                   'id="strategyCard"', 'id="seed-state"'):
        assert marker in html, f"自动种植页缺少 {marker}"
    assert html.index('id="f-interval"') > html.index('id="orderTwinCard"')
    # 版面三层：顶部启停+个人资料 → 数字孪生+花园订单 → 种植策略
    assert html.index('id="farmActionBar"') < html.index('id="gameProfileCard"')
    assert html.index('id="gameProfileCard"') < html.index('id="plotTwinCard"')
    assert html.index('id="plotTwinCard"') < html.index('id="orderTwinCard"')
    assert html.index('id="orderTwinCard"') < html.index('id="strategyCard"')

    # 1.2 个人资料：称号无「佩戴中」、同步时间无括号冗余、同步广场勾选框
    assert 'id="profileSharePlaza"' in html
    assert "同步广场" in html
    js = (STATIC / "farm.js").read_text(encoding="utf-8")
    for removed in ("佩戴中", "今日已同步", "已标记下次进园重采", "今日进园将自动重采",
                    "种植参数 · 循环作物", "系统按已解锁满田数自动测算",
                    "按游戏内图鉴校准后", "花园订单槽位前 5 槽", "底部分槽",
                    "当前沿用上方「种植参数"):
        assert removed not in js, f"farm.js 仍残留冗余文案：{removed}"
    for token in ("profileSharePlaza", "share_to_plaza", "/api/v1/twin/profile",
                  "saveProfileShare"):
        assert token in js, f"farm.js 缺少同步广场逻辑 {token}"

    # 1.3 花园订单：移除顶栏两个冗余徽章、槽位规则长说明；高级参数仅保留简洁标题
    for removed in ('id="orderTwinBadge"', 'id="order-state"', "order-twin-note",
                    "花园订单槽位前 5 槽", "高级参数（滑动速度 / 点击间隔）"):
        assert removed not in html, f"花园订单卡仍残留 {removed}"
    assert 'id="orderAdvanced"' in html
    assert ">高级参数</summary>" in html

    # 1.4 数字孪生：移除副标题统计行与底部脚注
    for removed in ('id="plotTwinSummary"', "plot-twin-note",
                    "已解锁 20/24 · 生长中", "编号 1 号在右上、24 号在左下，按 6×4 等轴测棋盘排布"):
        assert removed not in html, f"数字孪生卡仍残留 {removed}"

    # 1.5 作物进度与库存保底：移除全局横条；行内 reserve_action 下拉
    for removed in ('id="strategyLowStockBanner"', 'id="strategyLowStockSeg"',
                    'id="strategyLowStockHint"', "低于保底处理方式", "strategy-lowstock"):
        assert removed not in html, f"策略卡仍残留全局低库存横条 {removed}"
    for token in ("data-progress-reserve-action", "data-progress-reserve",
                  "RESERVE_ACTION_LABELS", "friend_harvest", "reserve_action"):
        assert token in js, f"farm.js 缺少行内保底逻辑 {token}"
    for label in ("自动", "补种", "好友采集"):
        assert label in js, f"行内保底下拉缺少选项 {label}"

    # 1.6 策略卡：文案瘦身、批次进度对齐、拼积木像素画预设与实时预览
    for removed in ("strategy-note", "系统按已解锁满田数", "空地占多数",
                    "1 号在右上、24 号在左下；点击已解锁地块涂上当前画笔花种"):
        assert removed not in html, f"策略卡仍残留冗余说明 {removed}"
    for marker in ('id="strategyBatchAlign"',
                   'id="strategyPixelPresets"', 'id="strategyBoard"',
                   'id="strategyFancyApply"', "种植批次进度对齐时间线",
                   "默认等待间隔时间 15 分钟", "应用方案"):
        assert marker in html, f"策略卡缺少 Gate 21L 控件 {marker}"
    assert 'id="strategyBatchWait"' not in html and 'id="strategyPixelPreview"' not in html
    assert "最大等待间隔（分钟）" not in html
    for token in ("batch_align_enabled", "saveStrategyBatchAlign",
                  "PIXEL_PRESETS", "renderStrategyPixelPresets", "loadPixelPreset",
                  "applyFancyPlan", "data-pixel-preset", "data-adopt-plan"):
        assert token in js, f"farm.js 缺少 Gate 21L 策略逻辑 {token}"
    for preset in ("heart", "star", "rainbow", "checker", "gradient", "frame",
                   "爱心", "星芒", "彩虹条纹", "棋盘格", "渐变花海", "双色边框"):
        assert preset in js, f"farm.js 缺少内置像素画模板 {preset}"
    assert "已保存" in js
    assert "已保存并即时生效" not in js

    # 策略接口返回行内保底字段
    state = login.get("/api/v1/twin/policy").json()
    assert state["ok"] is True
    assert all("reserve_action" in crop for crop in state["available_crops"])
    assert state["policy"]["batch_align_enabled"] is False
    assert state["policy"]["batch_align_max_wait_min"] == 15


def test_gate21i_logs_page_and_admin_system_settings(client):
    uid = _insert_user("g21i-log-user@example.com")
    admin_uid = _insert_user("g21i-log-admin@example.com", role="admin")
    login = _client_as(client.app, uid)
    admin = _client_as(client.app, admin_uid)

    # 日志页工具栏仅保留日志操作按钮，不再渲染条数上限输入框
    logs_html = login.get("/app/logs").text
    for removed in ('id="logLinesLimit"', 'id="logLinesLimitCustom"', "条数上限",
                    "log-limit-field"):
        assert removed not in logs_html, f"日志页仍渲染 {removed}"
    for keep in ('id="btn-log-pause"', 'id="btn-log-copy"', 'id="btn-log-clear"',
                 'id="logs"'):
        assert keep in logs_html, f"日志页缺少 {keep}"

    # 系统设置：仅管理员渲染运行日志条数上限配置
    admin_settings_html = admin.get("/app/settings").text
    for marker in ('id="logLimitBlock"', 'id="a-log-lines-limit"',
                   'id="btn-save-log-limit"', "运行日志条数上限（100~5000，默认 500）"):
        assert marker in admin_settings_html, f"管理员系统设置缺少 {marker}"
    normal_settings_html = login.get("/app/settings").text
    for hidden in ('id="logLimitBlock"', 'id="a-log-lines-limit"', "运行日志条数上限"):
        assert hidden not in normal_settings_html, f"普通用户设置页不应展示 {hidden}"

    # 权限与保存行为
    denied = login.patch("/api/v1/settings/user", json={"log_lines_limit": 1200})
    assert denied.status_code == 403
    allowed = admin.patch("/api/v1/settings/user", json={"log_lines_limit": 1200})
    assert allowed.status_code == 200
    assert allowed.json()["settings"]["log_lines_limit"] == 1200
    assert admin.patch("/api/v1/settings/user",
                       json={"log_lines_limit": 5001}).status_code == 400
    # 日志页与接口仍按管理员设置的上限只读跟随
    logs = admin.get("/api/v1/logs?cursor=0")
    assert logs.status_code == 200 and logs.json()["limit"] == 1200

    js = (STATIC / "logs.js").read_text(encoding="utf-8")
    for token in ("loadLineLimit", "log_lines_limit", "&limit=' + lineLimit"):
        assert token in js
    for removed in ("saveLineLimit", "logLinesLimit", "LINE_PRESETS"):
        assert removed not in js
    settings_js = (STATIC / "settings.js").read_text(encoding="utf-8")
    for token in ("saveLogLimit", "loadLogLimit", "a-log-lines-limit", "log_lines_limit"):
        assert token in settings_js, f"settings.js 缺少管理员日志上限逻辑 {token}"


def test_gate21i_samples_page_deduplicated_and_merged(client):
    admin_uid = _insert_user("g21i-samples-admin@example.com", role="admin")
    normal_uid = _insert_user("g21i-samples-user@example.com")
    admin = _client_as(client.app, admin_uid)
    normal = _client_as(client.app, normal_uid)
    admin_html = admin.get("/app/settings?tab=samples").text
    normal_html = normal.get("/app/settings?tab=samples").text

    # 底部独立「数字孪生底座」卡片已移除，合并进统一样本管理 Tab
    for removed in ('id="digitalTwinCard"', "数字孪生底座", 'data-dt-tab',
                    'id="dtTabCrops"', 'id="dtTabPlots"'):
        assert removed not in admin_html, f"样本页仍残留独立数字孪生底座 {removed}"
    for marker in ('id="sampleCategoryChips"', 'id="sampleTabCropArchive"',
                   'id="sampleTabPlotsThemes"', "作物种子 / 作物档案",
                   "地块编号与主题 UI 样本", 'id="sampleArchivePane"',
                   'id="samplePlotsPane"', 'id="dtCropGrid"', 'id="dtBoard"',
                   'id="dtThemeList"', 'id="dtCoverageLegend"',
                   "已生效", "待审候选", "缺失"):
        assert marker in admin_html, f"样本页合并后缺少 {marker}"
    # 只保留一份样本列表与一份作物档案网格（去重）
    assert admin_html.count('id="dtCropGrid"') == 1
    assert admin_html.count('id="sampleCards"') == 1
    assert admin_html.count('id="digitalTwinCard"') == 0
    # 普通用户不可见样本管理区
    assert 'id="sampleArchivePane"' not in normal_html
    assert "samples.js" not in normal_html

    tpl = (TEMPLATES / "_settings_samples.html").read_text(encoding="utf-8")
    assert tpl.count("dtCropGrid") == 1
    assert 'id="digitalTwinCard"' not in tpl
    for token in ("data-sample-view", "sampleTabCropArchive", "sampleTabPlotsThemes"):
        assert token in tpl
    js = (STATIC / "samples.js").read_text(encoding="utf-8")
    for token in ("sampleArchivePane", "samplePlotsPane",
                  "data-sample-view", "loadDigitalTwin", "renderCropMatrix",
                  "renderPlotBoard", "renderThemeAssets", "data-dt-edit", "编辑档案"):
        assert token in js, f"samples.js 缺少合并逻辑 {token}"
    assert "data-dt-tab" not in js
    assert "switchDtTab" not in js


def test_gate21i_design_system_tokens_and_focus_rules():
    theme = (STATIC / "theme.css").read_text(encoding="utf-8")
    for token in ("--twin-progress-fill", "--twin-progress-track"):
        assert theme.count(token) >= 2, f"theme.css 双主题缺少 {token}"
    assert "rgba(41, 151, 255, 0.55)" in theme
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21I · 自动种植页重组瘦身"):]
    for token in (".plot-tile-bar", "height: 3px", "flex: 0 0 3px",
                  "border-radius: 999px", "var(--twin-progress-fill)",
                  "var(--twin-progress-track)", ".strategy-progress-field select[data-progress-reserve-action]",
                  ".strategy-align-row", ".strategy-align-wait input:focus",
                  ".strategy-base-grid select:focus", ".strategy-pixel",
                  ".strategy-pixel-preview", ".profile-share"):
        assert token in section, f"Gate 21I 样式缺少 {token}"
    assert "#" not in section and "rgb(" not in section and "rgba(" not in section
    # 输入控件焦点为单线 1px 细框且无 outline-offset / 光晕
    for focus_sel in (".strategy-base-grid select:focus", ".strategy-align-wait input:focus",
                      ".strategy-progress-field select:focus"):
        idx = section.index(focus_sel)
        block = section[idx:idx + 260]
        for expected in ("border-color: var(--accent)", "outline: none", "box-shadow: none"):
            assert expected in block, f"{focus_sel} 缺少 {expected}"
        assert "outline-offset" not in block
