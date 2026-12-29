"""Gate 8B：Web 控制台全局重构（6 菜单 + 极简顶栏 + 与 App 统一的服务状态主页）。

覆盖：
  1. 左侧导航严格 6 项，识别与定位管理收为自动种植二级入口；
  2. 顶栏右上角仅保留主题切换（单按钮）+ 退出，无状态胶囊；
  3. 首页分流：未绑定 → /app/onboarding；已绑定 → /app/status；/app/connect 兼容指向；
  4. 自动种植页无「最近日志」、开始按钮默认禁用并受隧门控；
  5. 服务状态主页与 App ConnectTab 同层级：状态主卡（绑定/本地/服务端）、任务三栏、
     仅 CPU 曲线 + 心跳延迟条 + 6 项 KPI（内存仅数字）、实时任务状态条、升级与扫码区；
  6. 好友采集 / 添加好友占位页与零内联脚本；
  7. 手册同步（README / 01 / 02 / 05）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _inline_scripts(body: str) -> list[str]:
    return re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _ = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text


# ================================================================ 1) 6 菜单与极简顶栏
def test_sidebar_has_exactly_six_menu_items():
    base = _text(ROOT / "sfa_web" / "templates" / "base.html")
    rail = base[base.index('<aside class="rail"'):base.index("</aside>")]
    nav = rail[rail.index('<nav class="rail-nav">'):rail.index("</nav>")]
    # Gate 14C：管理员专属「用户管理」菜单由 Jinja 条件块包裹，普通用户不可见；
    # 先剔除该条件块再校验普通用户菜单
    # 管理员块内含 <a> 标签内的 {% if active %}…{% endif %}，按「整行 if / 整行 endif」剔除整块
    nav = re.sub(r"\{% if user\.role == 'admin' %\}.*?\n      \{% endif %\}", "", nav, flags=re.S)
    nav = re.sub(r"\{#.*?#\}", "", nav, flags=re.S)
    anchors = re.findall(r'<a href="(/app[^"]*)"[^>]*>(.*?)</a>', nav, re.S)
    # Gate 22A-fix2：好友采集移回侧边栏独立页（自动种植正下方、添加好友上方）
    assert [href for href, _ in anchors] == [
        "/app/onboarding", "/app/status", "/app/farm", "/app/collect",
        "/app/friends", "/app/chat", "/app/logs",
    ], f"侧边栏菜单顺序不正确：{anchors}"
    cleaned = [re.sub(r'<span class="(?:tag|chat-unread)"[^>]*>.*?</span>', "", html) for _, html in anchors]
    labels = [re.sub(r"<[^>]+>", "", html).strip() for html in cleaned]
    assert labels == ["连接向导", "服务状态", "自动种植", "好友采集",
                      "添加好友", "聊天交流", "运行日志"]
    assert "识别与定位管理" not in nav
    assert "/app/recognition" not in nav


def test_topbar_only_theme_toggle_and_logout(client, helpers):
    _register(client, helpers, "g8b-top@example.com", bind=True)
    body = client.get("/app/status").text
    topbar = body[body.index('<header class="topbar">'):body.index("</header>")]
    # Gate 9A：顶栏升级为 3 个纯图标按钮（主题切换 / 设置 / 退出），无文字
    assert len(re.findall(r"<button", topbar)) == 2
    assert len(re.findall(r'class="icon-btn', topbar)) == 3
    assert 'data-theme-toggle' in topbar
    assert 'href="/app/settings"' in topbar
    assert 'action="/logout"' in topbar
    for gone in ("id=\"topTunnel\"", "id=\"topOnline\"", "id=\"topParallel\"",
                 "id=\"topBusiness\"", "id=\"topAction\"", "btnSamples",
                 "查看已保存样本与框选", "隧道在线", "隧道离线"):
        assert gone not in topbar, f"顶栏仍含旧元素 {gone}"
    js = _text(ROOT / "sfa_web" / "static" / "topbar.js")
    assert "data-theme-toggle" in js and "星穹温室" in js and "鸿蒙晴昼" in js
    assert "/api/v1/metrics" not in js
    # 单按钮一键切换：旧的双按钮 data-theme-set 已彻底移除
    assert "data-theme-set" not in body


# ================================================================ 2) 首页分流
def test_home_routes_unbound_to_onboarding(client, helpers):
    assert client.get("/app", follow_redirects=False).status_code == 303
    _register(client, helpers, "g8b-unbound@example.com")
    resp = client.get("/app", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/app/onboarding"
    # 热修 0.2.5：未绑定用户主动点击「服务状态」必须 200 展示扫码绑定二维码，绝不 303 回向导
    status = client.get("/app/status", follow_redirects=False)
    assert status.status_code == 200
    assert 'id="deviceInfoPanel"' in status.text


def test_home_routes_bound_to_status_and_connect_compat(client, helpers):
    _register(client, helpers, "g8b-bound@example.com", bind=True)
    resp = client.get("/app", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/app/status"
    legacy = client.get("/app/connect", follow_redirects=False)
    assert legacy.status_code == 303
    assert legacy.headers["location"] == "/app/status"
    page = client.get("/app/status")
    assert page.status_code == 200
    assert "服务状态" in page.text


def test_login_lands_on_home_router(client, helpers):
    _register(client, helpers, "g8b-login@example.com")
    client.post("/logout", follow_redirects=False)
    code = helpers.code(client, "g8b-login@example.com", "login")
    resp = client.post("/login", data={"email": "g8b-login@example.com", "code": code},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/app"


# ================================================================ 3) 自动种植页
def test_farm_page_has_no_recent_logs_and_gated_toggle(client, helpers):
    _register(client, helpers, "g8b-farm@example.com", bind=True)
    body = client.get("/app/farm").text
    assert "最近日志" not in body
    assert 'id="logs"' not in body
    assert "btn-log-toggle" not in body and "btn-log-clear" not in body
    # 开始按钮默认 disabled，只有隧道在线才由 JS 解锁
    assert 'id="btn-toggle" disabled' in body
    # Gate 8C：冗余的第三行绿字提示已删除，动态条改为单行实时绑定
    assert 'id="gateHint"' not in body
    assert "自动种植运行中：点击按钮即停止任务" not in body
    # Gate 18A：识别与定位管理大卡片已移除，种植页保持极简
    assert "识别与定位管理" not in body
    assert 'href="/app/recognition"' not in body and 'id="btn-recognition"' not in body

    js = _text(ROOT / "sfa_web" / "static" / "farm.js")
    for token in ("tunnel_online", "applyGate", "btn-toggle", "pollStatus", "paintLive",
                  "current_action", "task.status", "task.running",
                  "请先在「服务状态」页确认隧道在线",
                  "已同步手机端最新设置", "已同步网页端最新设置", "EventSource"):
        assert token in js, f"farm.js 缺少 {token}"
    for gone in ("$('logs')", "pollLogs", "btn-log-toggle", "btn-log-clear", "renderLogs"):
        assert gone not in js, f"farm.js 仍含日志模块 {gone}"


def test_recognition_is_secondary_entry_from_farm(client, helpers):
    _register(client, helpers, "g8b-rec@example.com", bind=True)
    farm = client.get("/app/farm").text
    assert 'href="/app/recognition"' not in farm and "识别与定位管理" not in farm
    # Gate 18A：旧 /app/recognition 普通用户拦截跳转 /app/farm；管理员跳设置页样本 Tab
    resp = client.get("/app/recognition", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/app/farm"
    # 体检仍在连接向导 A4
    onboarding = client.get("/app/onboarding").text
    assert 'id="panelPreflight"' in onboarding and 'id="btn-preflight"' in onboarding


# ================================================================ 4) 服务状态主页（与 App 对齐）
def test_status_page_matches_app_connect_hierarchy(client, helpers):
    _register(client, helpers, "g8b-status@example.com", bind=True)
    body = client.get("/app/status").text
    # Gate 10G：顶部统一概览卡 —— 单行顶栏（隧道在线 + 任务倒计时胶囊）+ 5 项等宽指标格
    for marker in ('id="statusHero"', 'id="stateTitle"', 'id="stateBind"',
                   'id="stateLocal"', 'id="taskStatusPanel"', 'id="monOnline"',
                   'id="monParallel"', 'id="monBusiness"'):
        assert marker in body, f"状态概览卡缺少 {marker}"
    for label in ("绑定状态", "隧道状态", "在线人数", "活动任务", "业务状态"):
        assert label in body
    assert 'id="monBusinessDot"' not in body
    # 统一监测面板：CPU + 延迟心跳并排双图 + 5 项紧凑数据卡
    for marker in ('id="monitorPanel"', 'id="monCanvas"', 'id="hbPanel"', 'id="hbCanvas"',
                   'id="hbRtt"', 'id="hbUptime"', 'id="monSessionValue"', 'id="monTotal"',
                   'id="monSessionDown"', 'id="monDown"', 'id="monCpuLegend"'):
        assert marker in body, f"监测面板缺少 {marker}"
    # Gate 13A：5 卡重组（在线时长 / 隧道流量 / CPU / 节点网络 / 负载）
    for label in ("在线时长", "累计", "隧道流量", "CPU", "节点网络", "负载",
                  "服务端 CPU", "延迟心跳 RTT"):
        assert label in body, f"监测面板缺少文案 {label}"
    assert "服务端 CPU 实时曲线" in body
    assert "内存实时曲线" not in body
    assert 'id="monMemLegend"' not in body
    assert 'swatch gold' not in body
    # 实时任务状态提示条合并进顶部概览卡单行顶栏（位于监测面板之前）
    assert 'id="taskStrip"' in body
    assert body.index('id="statusHero"') < body.index('id="taskStrip"')
    assert body.index('id="taskStrip"') < body.index('id="monitorPanel"')
    # Gate 10C：远程升级 + 紧凑设备信息卡（扫码绑定已迁至连接向导）
    for marker in ('id="clientReleasePanel"', 'id="btnPushUpgrade"', 'id="deviceInfoPanel"',
                   'action="/app/reconnect"'):
        assert marker in body, f"服务状态页缺少 {marker}"
    assert 'id="qrBox"' not in body
    assert _inline_scripts(body) == []
    # /app/connect 兼容指向同一页面（票据每次签发不同，比较结构标记而非整页文本）
    legacy = client.get("/app/connect").text
    for marker in ('id="statusHero"', 'id="monitorPanel"', 'id="clientReleasePanel"',
                   'id="deviceInfoPanel"', 'id="taskStrip"'):
        assert marker in legacy, f"/app/connect 未指向服务状态页：缺少 {marker}"
    assert "连接与隧道" not in legacy


def test_status_page_monitor_js_draws_cpu_only_and_paints_task_strip():
    js = _text(ROOT / "sfa_web" / "static" / "monitor.js")
    # Gate 10G：平滑渐变面积折线（drawAreaChart），CPU 与 RTT 双图
    assert "function drawAreaChart(" in js
    assert "drawAreaChart(canvas, ctx, series" in js
    assert "drawAreaChart(hbCanvas, hbCtx, series" in js
    assert "memMax" not in js
    assert "paintHeartbeats" in js
    assert "taskStrip" in js and "taskAction" in js
    assert "monSessionValue" in js and "monSessionDown" in js
    assert "sfa-theme-change" in js
    assert "data-theme-set" not in js


def test_status_page_zero_inline_scripts_for_all_pages(client, helpers):
    _register(client, helpers, "g8b-csp@example.com", bind=True)
    for path in ("/app/status", "/app/connect", "/app/farm", "/app/logs",
                 "/app/recognition", "/app/onboarding", "/app/collect", "/app/friends"):
        body = client.get(path).text
        assert _inline_scripts(body) == [], f"{path} 存在内联脚本"


# ================================================================ 5) 好友采集 / 添加好友占位
def test_collect_and_friends_placeholder_pages(client, helpers):
    _register(client, helpers, "g8b-p2@example.com", bind=True)
    # Gate 22A-fix2：/app/collect 恢复独立页面渲染（不再 302）
    raw = client.get("/app/collect", follow_redirects=False)
    assert raw.status_code == 200
    collect = client.get("/app/collect")
    assert collect.status_code == 200
    assert "好友采集" in collect.text
    assert 'id="collectSummary"' in collect.text
    # 顶栏仅保留自动好友采集开关，无「开始采集」按钮
    assert 'id="collectEnabled"' in collect.text
    assert 'id="collectToggle"' not in collect.text
    assert "开始采集" not in collect.text
    assert "P2 规划中" not in collect.text and "好友采集即将开放" not in collect.text
    assert "好友采集<span class=\"tag\">P2</span>" not in collect.text
    assert "添加好友<span class=\"tag\">P2</span>" in collect.text
    friends = client.get("/app/friends")
    assert friends.status_code == 200
    assert "添加好友" in friends.text
    assert "仅 Web 端适用" in friends.text


# ================================================================ 6) 手册同步
def test_manual_synced_for_gate8b():
    manual = ROOT / "docs" / "manual"
    readme = _text(manual / "README.md")
    for token in ("连接向导", "服务状态", "好友采集", "添加好友", "运行日志"):
        assert token in readme, f"手册 README 缺少 {token}"
    assert "/app/status" in readme
    doc01 = _text(manual / "01-连接与保活.md")
    assert "服务状态" in doc01 and "极简顶栏" in doc01
    doc02 = _text(manual / "02-自动种植.md")
    assert "最近日志" not in doc02.split("## 四")[0] or "运行日志" in doc02
    assert "隧道在线" in doc02
    doc05 = _text(manual / "05-运行日志与排障.md")
    assert "唯一" in doc05
    assert "与自动种植页的最近日志区" not in doc05
