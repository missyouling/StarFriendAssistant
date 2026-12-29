"""Gate 21J：Apple 设计规范重构自动种植页 + 样本分页 + 对账器单飞互斥与指数退避。"""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sfa_web import config, db, desired_state, reconciler, security, tunnel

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


# ================================================================ 1) 期望状态对账器
def test_gate21j_reconciler_backoff_exponential_cap_and_recovery_reset(monkeypatch):
    reconciler.reset_state()
    delays = [reconciler.record_failure(9301) for _ in range(6)]
    assert delays == [15.0, 30.0, 60.0, 120.0, 300.0, 300.0]
    assert reconciler.in_backoff(9301) is True
    # 成功运行 / 手动启动调用 record_success 清零退避
    reconciler.record_success(9301)
    assert reconciler.in_backoff(9301) is False
    assert reconciler.record_failure(9301) == 15.0

    # tunnel-online 真实恢复事件：清空退避计数并立刻允许一次新尝试
    for _ in range(3):
        reconciler.record_failure(9301)
    assert reconciler.in_backoff(9301) is True
    fired: list[int] = []
    monkeypatch.setattr(reconciler.desired_state, "get",
                        lambda uid: {"desired_running": True, "config": {}})
    monkeypatch.setattr(reconciler, "_try_resume",
                        lambda uid, tasks=None, *, reason="timer": (fired.append(uid), True)[1])
    timer = reconciler.schedule_event_reconcile(9301, None, delay=0.02, reason="tunnel-online")
    timer.join(2)
    assert fired == [9301]
    assert reconciler.in_backoff(9301) is False
    reconciler.reset_state()


def test_gate21j_reconciler_single_flight_blocks_concurrent_trigger(monkeypatch):
    reconciler.reset_state()
    uid = 9302
    started: list[dict] = []
    entered = threading.Event()
    release = threading.Event()

    class _Manager:
        def status(self, user_id):
            return {"running": False}

        def start(self, user_id, options):
            started.append(dict(options))
            entered.set()
            release.wait(3)
            return SimpleNamespace(log=lambda text: None)

        def get(self, user_id):
            return None

    monkeypatch.setattr(tunnel, "device_for", lambda user_id: {"id": 7, "user_id": user_id})
    monkeypatch.setattr(tunnel, "is_bound", lambda user_id: True)
    monkeypatch.setattr(tunnel, "device_online", lambda device: True)
    monkeypatch.setattr(reconciler, "snapshot_config", lambda user_id: {"crop": "向日葵"})
    monkeypatch.setattr(reconciler.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(desired_state, "list_running", lambda: [uid])

    manager = _Manager()
    result: dict[str, bool] = {}

    def _first():
        result["first"] = reconciler._try_resume(uid, manager, reason="tunnel-online")

    worker = threading.Thread(target=_first)
    worker.start()
    assert entered.wait(2), "首个恢复尝试未能进入 start"
    # 在飞期间：timer 与 tunnel-online 的重复触发必须被单飞互斥忽略，绝不并发打两次 start
    assert reconciler.inflight(uid) is True
    assert reconciler._try_resume(uid, manager, reason="timer") is False
    assert reconciler.reconcile_once(manager, reason="timer") == []
    assert len(started) == 1
    release.set()
    worker.join(3)
    assert result.get("first") is True
    assert len(started) == 1
    assert reconciler.inflight(uid) is False
    # 飞行结束后可再次正常触发
    assert reconciler._try_resume(uid, manager, reason="timer") is True
    assert len(started) == 2
    reconciler.reset_state()


# ================================================================ 2) 自动种植页重构
def test_gate21j_farm_page_apple_full_width_layout_and_button_semantics(client):
    uid = _insert_user("g21j-farm@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    js = (STATIC / "farm.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    theme = (STATIC / "theme.css").read_text(encoding="utf-8")

    # 2.1 彻底放弃 2x2 双列失衡容器，改为全宽纵向节奏（1120px 居中，16px 间距）
    assert 'class="farm-page farm-j"' in html
    assert "two-col farm-pair" not in html
    assert "farm-top-row" not in html and "farm-mid-row" not in html
    assert html.index('id="farmActionBar"') < html.index('id="live"')
    assert html.index('id="live"') < html.index('id="gameProfileCard"')
    assert html.index('id="gameProfileCard"') < html.index('id="plotTwinCard"')
    assert html.index('id="plotTwinCard"') < html.index('id="orderTwinCard"')
    assert html.index('id="orderTwinCard"') < html.index('id="strategyCard"')
    assert ".farm-page.farm-j" in css
    block = css[css.index(".farm-page.farm-j"):]
    assert "max-width: 1120px" in block and "gap: 16px" in block

    # 2.2 开始种植恒为 Apple 蓝主按钮；仅运行中显示红色停止种植
    action = html[html.index('id="farmActionBar"'):html.index('id="live"')]
    assert 'class="btn primary" id="btn-toggle" disabled>开始种植</button>' in action
    assert "btn danger farm-stop" in js and "btn primary" in js
    assert "btn start" not in js
    assert "开始种植" in js and "停止种植" in js
    assert ".farm-j .farm-stop" in css and "var(--danger-fill)" in css
    assert ".farm-j .farm-head .action-controls .btn.primary" in css
    assert "var(--accent-fill)" in css and "var(--on-accent)" in css

    # 2.3 个人资料横向信息带：无边框指标 + 轻量元信息行 + 顶部同步日期/同步广场（重采已移除）
    profile = html[html.index('id="gameProfileCard"'):html.index('id="plotTwinCard"')]
    for marker in ('id="gameProfileBadge"', 'id="profileSharePlaza"', "同步广场",
                   'data-avatar-seed=', 'id="gameProfileBody"'):
        assert marker in profile, f"个人资料带缺少 {marker}"
    assert 'id="gameProfileRefresh"' not in profile and "重采" not in profile
    for token in ("profile-band", "profile-id-col", "profile-meta-line", "profile-meta-item",
                  "/api/v1/avatar/", "profile-avatar-img"):
        assert token in js, f"farm.js 缺少资料信息带标记 {token}"
    assert "profile-chips" not in js and "sync_label" in js
    assert ".farm-j .profile-band" in css and ".farm-j .profile-metrics" in css
    assert ".farm-j .profile-metric" in css and "background: transparent" in css
    assert "border-left: 1px solid var(--divider-subtle)" in css

    # 2.4 24 格数字孪生全宽 6x4 冷静矩阵：无边框浅填充，可收获仅淡绿底 + 小绿点
    plot_css = css[css.index(".farm-j .plot-twin-grid"):]
    for token in ("grid-template-columns: repeat(6, minmax(0, 1fr))",
                  ".farm-j .plot-tile.state-ready", "background: var(--plot-ready-bg)",
                  ".farm-j .plot-tile.state-ready .plot-tile-crop::before",
                  "border: 0"):
        assert token in plot_css, f"24 格矩阵样式缺少 {token}"
    assert "plotTwinDots" in html and "plot-twin-dots" in js
    # 可收获态不得再使用亮绿全边框（旧覆盖必须被 Gate 21J 段覆盖为 border: 0）
    ready_block = css[css.index(".farm-j .plot-tile.state-ready {"):]
    ready_block = ready_block[:ready_block.index("}")]
    assert "border: 0" in ready_block and "background: var(--plot-ready-bg)" in ready_block
    assert "var(--ok)" not in ready_block
    # 生长中保留 3px 柔色细进度条；非生长中隐藏进度条占位保证高度一致
    assert ".farm-j .plot-tile:not(.state-growing) .plot-tile-bar { visibility: hidden; }" in css
    assert ".farm-j .plot-tile .plot-tile-bar-fill" in css
    for token in ("--surface-subtle", "--divider-subtle", "--plot-ready-bg", "--on-accent"):
        assert theme.count(token) >= 2, f"theme.css 双主题缺少 {token}"
    assert "rgba(48, 209, 88, 0.10)" in theme and "rgba(36, 138, 61, 0.08)" in theme

    # 2.5 花园订单全宽 5 列横向紧凑带 + 底部高级参数折叠（点击/滑动/订单速度与间隔）
    order_region = html[html.index('id="orderTwinCard"'):html.index('id="strategyCard"')]
    assert order_region.index('id="orderTwinSummary"') < order_region.index('id="orderTwinSlots"')
    for field_id in ("f-order-scroll", "f-order-interval", "f-interval", "f-scroll"):
        assert f'id="{field_id}"' in order_region, f"高级参数 {field_id} 应位于花园订单卡内"
    assert 'id="orderAdvanced"' in order_region and "高级参数" in order_region
    assert 'id="strategyAdvanced"' not in html
    order_css = css[css.index(".farm-j .order-merged-panel .order-twin-slots"):]
    for token in ("grid-template-columns: repeat(5, minmax(0, 1fr))",
                  "background: var(--surface-subtle)", "height: 3px",
                  "border-radius: 999px"):
        assert token in order_css, f"花园订单样式缺少 {token}"
    # 顶栏摘要精简为「N 槽位 · 下次 HH:MM:SS」
    assert "' 槽位'" in js and "'下次 ' + fmtOrderClock" in js

    # 2.6 种植策略保留 Gate 21I 全部功能并统一去除嵌套边框
    strategy_region = html[html.index('id="strategyCard"'):]
    for marker in ('id="strategyBatchAlign"',
                   'id="strategyPixelPresets"', 'id="strategyBoard"',
                   'id="strategyFancyApply"', 'id="strategyProgressList"'):
        assert marker in strategy_region, f"种植策略区域缺少 Gate 21L 功能 {marker}"
    assert 'id="strategyBatchWait"' not in html and 'id="strategyPixelPreview"' not in html
    for token in (".farm-j .strategy-plan-card", ".farm-j .strategy-progress-row",
                  ".farm-j .strategy-pixel-btn", ".farm-j .strategy-pixel-preview-wrap",
                  ".farm-j .strategy-pixel-cell"):
        assert token in css, f"策略卡去边框样式缺少 {token}"

    # 2.7 Gate 21J 样式段零硬编码色值
    section = css[css.index("Gate 21J · Apple 设计规范重构自动种植页"):]
    assert "#" not in section and "rgb(" not in section and "rgba(" not in section


# ================================================================ 3) 样本管理页分页
def test_gate21j_samples_pagination_default_24(client):
    admin_uid = _insert_user("g21j-samples-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_uid)
    html = admin.get("/app/settings?tab=samples").text
    for marker in ('id="samplePager"', 'id="samplePagePrev"', 'id="samplePageInfo"',
                   'id="samplePageNext"', "上一页", "下一页"):
        assert marker in html, f"样本分页条缺少 {marker}"
    assert html.index('id="sampleCards"') < html.index('id="samplePager"')

    js = (STATIC / "samples.js").read_text(encoding="utf-8")
    for token in ("pageSize: 24", "renderSamplePager", "goSamplePage",
                  "slice(start, start + pageSize)", "state.page = 1",
                  "samplePagePrev", "samplePageNext", "第 ' + page + ' / ' + totalPages + ' 页'"):
        assert token in js, f"samples.js 缺少分页逻辑 {token}"
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21J · Apple 设计规范重构自动种植页"):]
    for token in (".sample-pager", ".sample-pager-info", ".sample-pager[hidden]"):
        assert token in section, f"app.css 缺少样本分页样式 {token}"


def test_gate21j_short_sleep_guard():
    # Gate 22A-fix：退避常量扩展为 300s 封顶
    assert reconciler.BACKOFF_STEPS == (15.0, 30.0, 60.0, 120.0, 300.0)
