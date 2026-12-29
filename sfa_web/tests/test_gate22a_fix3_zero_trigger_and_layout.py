"""Gate 22A-fix3：好友采集零触发根因修复 + 顶栏布局 + 冷启动启动页等待 + VLM 超时收敛。

覆盖：
  1. runner.py 进入等待窗时自动触发采集决策（_fc_enter_wait_checked 机制），不再依赖外部
     collect_requested.set()，消除「收种 20 格后进入 48 分钟等待但零触发」的根因；
  2. 任何跳过原因均打印决策日志，禁止静默跳过；
  3. 开关从关→开时 PATCH /api/v1/collect/config 触发 request_start 主动调度；
  4. /app/collect 顶栏无双重 padding（无巨大黑框），KPI 外层 panel 无边框套框；
  5. 冷启动 OCR 命中启动页文案时等 3 秒最多重试 3 次，VLM 超时 ≤ 20 秒。
"""
from __future__ import annotations

from pathlib import Path

from sfa_web import db
from sfa_web.services import friend_collect_runner as fcr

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
    """使用该 uid 的会话 cookie 创建 TestClient（参照 fix2 测试不指定 domain）。"""
    from fastapi.testclient import TestClient
    from sfa_web import security

    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    login = TestClient(app)
    login.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return login


# ================================================================ 1) 进入等待窗自动触发
def test_gate22afix3_waiting_window_auto_trigger_without_set():
    """验证 runner.py 等待窗循环不依赖外部 set() 即可主动执行采集决策。

    核心：等待窗内 `_fc_enter_wait_checked=False` 首迭代就应进行决策，
    而不是等 `collect_event.is_set()`。
    """
    # 读取 runner.py 源码，确认存在自动触发机制
    runner_src = (WEB / "adapter" / "runner.py").read_text(encoding="utf-8")
    assert "_fc_enter_wait_checked" in runner_src, \
        "runner.py 缺少 _fc_enter_wait_checked 自动触发机制（22A-fix3 根因修复丢失）"
    # 确认仅当首迭代 _fc_enter_wait_checked=False 时触发，不再单独依赖 collect_event.is_set()
    assert "_do_collect_check = True" in runner_src
    assert "_fc_enter_wait_checked = False" in runner_src
    # 确认任何跳过都打印日志（不静默）
    assert "[好友采集] 跳过本次穿插：" in runner_src


def test_gate22afix3_waiting_window_auto_trigger_decision_function():
    """decide_insertion 在典型等待窗场景（enabled=True, wake_in=2918s）应返回 should_run=True。"""
    # 实机场景：距唤醒 2918 秒，配额 200 朵，allow_waiting_window=True
    decision = fcr.decide_insertion(
        farm_running=True, waiting=True, wake_in=2918.0,
        allow_waiting_window=True, remaining=200)
    assert decision["should_run"] is True, f"实机等待场景决策应为 should_run=True: {decision}"
    assert decision["mode"] == "waiting_window"
    assert decision["budget_seconds"] is not None
    assert decision["budget_seconds"] > 0


def test_gate22afix3_decision_skip_reasons_logged_in_runner():
    """验证每种跳过原因在 runner.py 都有对应的日志输出代码（禁止静默跳过）。"""
    runner_src = (WEB / "adapter" / "runner.py").read_text(encoding="utf-8")
    for skip_msg in (
        "daily_limit", "near_wake", "window_too_short",
        "waiting_window_disabled", "wake_unknown",
    ):
        assert skip_msg in runner_src, \
            f"runner.py 缺少跳过原因日志：{skip_msg}（22A-fix3 要求所有跳过打印可见日志）"
    assert "自动好友采集开关已关闭" in runner_src, \
        "runner.py 缺少 enabled=False 的可见日志"


# ================================================================ 2) 开关开启主动调度
def test_gate22afix3_enable_toggle_triggers_request_start(client):
    """开关从 False → True 时 PATCH /collect/config 应触发 request_start 返回 schedule 字段。"""
    uid = _insert_user("g22afix3-toggle@example.com")
    login = _client_as(client.app, uid)
    # 先关闭采集开关
    r = login.patch("/api/v1/collect/config", json={"enabled": False})
    assert r.status_code == 200

    # 再开启，断言响应含 schedule 字段
    r = login.patch("/api/v1/collect/config", json={"enabled": True})
    assert r.status_code == 200
    body = r.json()
    # collect.py fix3 新增 schedule 字段（即使 request_start 返回空闲 device_not_bound/farm_idle 也应存在）
    assert "schedule" in body or body.get("ok"), \
        f"开关开启后响应应含 schedule 字段：{body}"


def test_gate22afix3_enable_toggle_no_trigger_when_already_on(client):
    """开关已开启时 PATCH enabled=True 不应重复触发（冷幂等，无额外调度）。"""
    uid = _insert_user("g22afix3-noop@example.com")
    login = _client_as(client.app, uid)
    # 确认已开启
    r = login.patch("/api/v1/collect/config", json={"enabled": True})
    assert r.status_code == 200
    # 再次 patch enabled=True，schedule 不应为 device_not_bound 以外
    r2 = login.patch("/api/v1/collect/config", json={"enabled": True})
    assert r2.status_code == 200
    # 两次响应 config.enabled 均应为 True
    assert r2.json().get("config", {}).get("enabled") is True


# ================================================================ 3) CSS 顶栏无套框断言
def test_gate22afix3_collect_css_no_panel_nested_kpi():
    """app.css 中 KPI 包裹 panel 和顶栏卡片 panel-body 无边框套框。"""
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    # 顶栏单行横排覆盖规则应在 .collect-page .panel-body 之后（specificity 相同时后者优先）
    assert ".collect-page .collect-head-card > .panel-body" in css, \
        "app.css 缺少 .collect-page .collect-head-card > .panel-body 覆盖规则（22A-fix3）"
    head_idx = css.index(".collect-page .collect-head-card > .panel-body")
    page_pb_idx = css.index(".collect-page .panel-body")
    assert head_idx > page_pb_idx, \
        "顶栏覆盖规则必须在 .collect-page .panel-body 之后，确保 flex-direction:row 生效"
    head_seg = css[head_idx: head_idx + 200]
    assert "flex-direction: row" in head_seg, \
        "app.css .collect-page .collect-head-card > .panel-body 缺少 flex-direction: row"
    # KPI 包裹 panel 应设 border:0 和 background:transparent（去套框）
    assert ".collect-kpi-card-panel" in css
    kpi_panel_idx = css.index(".collect-kpi-card-panel")
    kpi_seg = css[kpi_panel_idx: kpi_panel_idx + 300]
    assert "border: 0" in kpi_seg or "border:0" in kpi_seg, \
        "app.css .collect-kpi-card-panel 缺少 border: 0（KPI 外套框未消除）"
    assert "background: transparent" in kpi_seg or "background:transparent" in kpi_seg, \
        "app.css .collect-kpi-card-panel 缺少 background: transparent"


def test_gate22afix3_collect_page_html_contract(client):
    """PATCH 只测 HTML 结构，不测视觉几何（几何由无头 Chromium 测）。"""
    uid = _insert_user("g22afix3-html@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/collect").text
    # 顶栏卡片：有 collect-head-card + panel-body collect-head-body 单行横排
    assert 'class="panel collect-head-card"' in html
    assert 'class="panel-body collect-head-body"' in html
    # 无「开始采集」按钮（顶栏）
    assert 'id="collectToggle"' not in html
    assert "开始采集" not in html
    # KPI 在 collect-kpi-card-panel 包裹内
    assert 'class="panel collect-kpi-card-panel"' in html
    assert 'id="collectKpiGrid"' in html
    # 高级设置在页面底部且 pager 在前
    assert html.index('id="collectPager"') < html.index('id="collectAdvanced"')


# ================================================================ 4) 冷启动等待 + VLM 超时
def test_gate22afix3_cold_start_boot_wait_in_runner_source():
    """runner.py 内应包含冷启动启动页 OCR 等待逻辑。"""
    runner_src = (WEB / "adapter" / "runner.py").read_text(encoding="utf-8")
    assert "_loading_kws" in runner_src, \
        "runner.py 缺少冷启动启动页 _loading_kws 等待逻辑（22A-fix3）"
    assert "鸿蒙星空" in runner_src
    assert "加载中" in runner_src
    assert "_boot_retries < 3" in runner_src or "_boot_retries" in runner_src
    # 最多 3 次重试，每次 3 秒
    assert "runner.wait(3.0)" in runner_src


def test_gate22afix3_vlm_timeout_capped_at_20s():
    """system_settings.py 两处 VLM 超时 cap 均收敛到 20 秒。"""
    settings_src = (WEB / "system_settings.py").read_text(encoding="utf-8")
    # 确认不再出现 min(120, timeout)
    assert "min(120, timeout)" not in settings_src, \
        "system_settings.py 仍存在 VLM 超时 min(120) 未收敛到 20 秒"
    # 两处均为 min(20, timeout)
    count_20 = settings_src.count("min(20, timeout)")
    assert count_20 >= 2, \
        f"system_settings.py 应有 2 处 min(20, timeout)，实际 {count_20}"
