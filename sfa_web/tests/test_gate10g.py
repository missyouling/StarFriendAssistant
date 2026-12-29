"""Gate 10G：Web 全站设计语言统一 + 延迟心跳重绘 + App v0.2.13（1000014）界面精修。

覆盖：
  1. /app/status 重排：顶部统一概览卡（单行顶栏含隧道在线 + 任务倒计时胶囊；5 项等宽指标格）；
     CPU 与延迟心跳并排 128px 平滑渐变面积折线（废弃 .hb-bars 竖条栅栏）；
     一行 5 格紧凑数据卡；底部并排等高两卡；升级进度不折行；存量设备通道兜底「通道 A · 星空助手」；
  2. /app/farm 风格统一：倒计时条合并进主控卡；两卡左右等高；7 项 Toggle Switch 取代原生复选框；
     三个按钮保留；锁屏提醒保留；/app/logs 工具栏胶囊与复制/清屏图标；
  3. App v0.2.13：LogsTab 顶栏三个圆形图标按钮（暂停/继续、复制、清屏）且 LogCard 无按钮行；
     SettingsPage 返回图标去按钮框（纯 fill ic_arrow_left.svg，40×40 热区）；
  4. 版本 0.2.13 / 1000014、5 项零回归基线、手册同步。
"""
from __future__ import annotations

import json
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
MEDIA = HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text


# ================================================================ 1) 状态页重排
def test_status_page_unified_overview_card_and_dual_plots(client, helpers):
    _register(client, helpers, "g10g-status@example.com", bind=True)
    body = client.get("/app/status").text
    # 顶部统一概览卡：单行顶栏含隧道在线 + 任务倒计时胶囊
    hero_start = body.index('id="statusHero"')
    hero_end = body.index("</section>", hero_start)
    hero = body[hero_start:hero_end]
    assert 'id="stateTitle"' in hero and 'id="stateBadge"' in hero
    assert 'id="taskStrip"' in hero and 'id="taskAction"' in hero
    assert "task-strip-inline" in hero
    # 一行 5 项等宽指标格：绑定状态 / 隧道状态 / 在线人数 / 活动任务 / 业务状态
    for marker in ('id="stateBind"', 'id="stateLocal"', 'id="monOnline"',
                   'id="monParallel"', 'id="monBusiness"', 'id="monParallelSub"'):
        assert marker in hero, f"概览卡缺少 {marker}"
    for label in ("绑定状态", "隧道状态", "在线人数", "活动任务", "业务状态"):
        assert label in hero, f"概览卡缺少文案 {label}"
    assert "0 / 20<" in hero
    # 旧的第二张任务指标卡不再独立成卡
    assert 'class="stat-row"' not in body
    # 双图并排：CPU + 延迟心跳 RTT
    for marker in ('id="monitorPanel"', 'id="monCanvas"', 'id="hbCanvas"',
                   'id="monCpuLegend"', 'id="hbRtt"', 'id="hbUptime"', 'id="hbWindow"'):
        assert marker in body, f"监测面板缺少 {marker}"
    assert "服务端 CPU" in body and "延迟心跳 RTT" in body
    assert 'id="hbBars"' not in body and "hb-bar" not in body
    # 5 格紧凑数据卡（Gate 13A：在线时长 / 隧道流量 / CPU / 节点网络 / 负载）
    for label in ("在线时长", "累计", "隧道流量", "CPU", "节点网络", "负载"):
        assert label in body
    assert "CPU 占用" not in body
    assert 'class="kpi-grid kpi-five"' in body
    # 底部并排两卡
    bottom = body[body.index('class="status-bottom"'):]
    assert 'id="clientReleasePanel"' in bottom and 'id="deviceInfoPanel"' in bottom
    assert bottom.index('id="clientReleasePanel"') < bottom.index('id="deviceInfoPanel"')
    # 升级进度标签不折行
    assert 'id="relStatus"' in body
    css = _static("app.css")
    assert "#relStatus { white-space: nowrap; }" in css
    meta_first = css[css.index(".meta > span:first-child {"):]
    meta_first = meta_first[:meta_first.index("}")]
    assert "white-space: nowrap" in meta_first


def test_status_page_css_new_layout_and_no_hb_bars():
    css = _static("app.css")
    for token in (".status-page {", ".status-cols {", "grid-template-columns: repeat(5, minmax(0, 1fr))",
                  ".monitor-plots {", "grid-template-columns: repeat(2, minmax(0, 1fr))",
                  ".plot-card {", ".plot-head {", ".plot-pill {",
                  ".plot-card .canvas-wrap canvas { height: 128px; }",
                  ".kpi-grid.kpi-five", ".status-bottom {", ".task-strip-inline {"):
        assert token in css, f"app.css 缺少 {token}"
    # 粗大竖条栅栏彻底废弃
    assert ".hb-bars" not in css and ".hb-bar" not in css and ".hb-panel" not in css
    assert ".hb-head" not in css and ".hb-foot" not in css
    # 移动端自动堆叠
    assert ".monitor-plots { grid-template-columns: 1fr; }" in css


def test_monitor_js_smooth_area_chart_with_gradient_and_breakpoints():
    js = _static("monitor.js")
    for token in ("function drawAreaChart(", "createLinearGradient", "addColorStop",
                  "bezierCurveTo", "drawHeartbeat", "hbCanvas", "hbCtx",
                  "value: null", "cssVar('--ok'", "cssVar('--gold'", "cssVar('--danger'",
                  "cssVar('--accent'", "fmtHbTime", "toLocaleTimeString",
                  "paintHeartbeats", "heartbeat_history", "last_rtt_ms",
                  "heartbeat_uptime_pct", "RTT ", "在线率 "):
        assert token in js, f"monitor.js 缺少 {token}"
    # 双图：CPU 蓝 / RTT 翡翠绿
    assert "drawAreaChart(canvas, ctx, series, { max: 100, color: accent })" in js
    assert "drawAreaChart(hbCanvas, hbCtx, series, { max: 400, color: okColor })" in js
    # 高延迟点自动过渡橙/红
    assert "lv === 'down' ? dangerColor : (lv === 'warn' ? warnColor : okColor)" in js
    # 旧竖条与 CPU 图例/独立 CPU KPI 逻辑已清除
    assert "hbBars" not in js and "hb-bar" not in js
    assert "monCpu'" not in js and "memPct" not in js and "mem_pct" not in js
    # 主题切换后双图重绘
    assert "draw(); drawHeartbeat();" in js


def test_legacy_bound_device_channel_fallback_to_app(client, helpers):
    """存量已绑定 App 设备 active_channel 为空时，按心跳版本兜底显示通道 A。"""
    _register(client, helpers, "g10g-chan@example.com", bind=True)
    from sfa_web import db

    row = db.q1("SELECT id FROM devices WHERE user_id = (SELECT id FROM users WHERE email = ?)",
                ("g10g-chan@example.com",))
    db.ex("UPDATE users SET active_channel = '' WHERE email = ?", ("g10g-chan@example.com",))
    db.ex("UPDATE devices SET app_version_code = 1000013, app_version_name = '0.2.12' WHERE id = ?",
          (row["id"],))
    body = client.get("/app/status").text
    assert 'id="deviceChannel">通道 A · 星空助手<' in body
    # 新用户未绑定/无版本仍为未选择
    _register(client, helpers, "g10g-chan2@example.com")
    body2 = client.get("/app/status").text
    assert 'id="deviceChannel">未选择<' in body2


# ================================================================ 2) 种植页与日志页风格统一
def test_farm_page_merged_bar_and_toggle_switches(client, helpers):
    _register(client, helpers, "g10g-farm@example.com", bind=True)
    body = client.get("/app/farm").text
    # Gate 12B：倒计时/提示条移到「自动种植」主控卡外部正下方（独立通栏轻提示条）
    bar = body[body.index('id="farmActionBar"'):]
    assert bar.index("</section>") < bar.index('id="live"')
    assert 'class="farm-status-bar"' in body
    assert 'id="task-badge"' in bar
    # Gate 12A：顶栏仅保留开始/停止按钮（重新检测地块迁至识别页、按当前花园状态继续删除）
    for keep in ('id="btn-toggle" disabled',):
        assert keep in body
    assert 'id="btn-redetect"' not in body and 'id="btn-resume"' not in body
    # Gate 21J：放弃双列等高拉伸，改为全宽纵向节奏
    assert 'class="farm-page farm-j"' in body
    assert 'two-col farm-pair' not in body
    # 7 项 Toggle Switch：1 项订单自动提交 + 6 项运行选项，全部 .toggle 结构
    for cid in ("o-order-auto", "o-device-batch", "o-auto-open", "o-auto-recover",
                "o-close-star", "o-slow-mode", "o-grid-beta", "o-cloud-vlm"):
        assert f'id="{cid}"' in body, f"种植页缺少开关 {cid}"
    # Gate 21I：批次进度对齐开关（9 项）；Gate 21L：单作物种植开关纳入策略卡（共 10 项 Toggle）
    # Gate 22A-v2：好友采集融合卡片新增 4 项 Toggle（启用 / 等待窗穿插 / 记录好友信息 / 分享广场）→ 共 14 项
    assert body.count('class="toggle"') == 14
    assert body.count('class="toggle-track"') == 14
    assert 'class="opt-grid"' not in body and 'class="opt"' not in body
    assert 'style="margin-top' not in body
    # 锁屏密码与 OLED 烧屏提醒保留
    assert 'id="close-star-lock-hint"' in body
    for token in ("需手机关闭锁屏密码", "烧屏风险"):
        assert token in body
    # Gate 18A：识别与定位管理大卡片已移除（普通用户不接触样本/校准，管理员走设置页）
    assert 'href="/app/recognition"' not in body and "识别与定位管理" not in body
    css = _static("app.css")
    for token in (".farm-page {", ".farm-pair {", ".farm-rows {", ".farm-rows-grid {"):
        assert token in css, f"app.css 缺少 {token}"
    farm_js = _static("farm.js")
    # 徽标与倒计时状态一致：resume_waiting 时显示等待恢复，不再显示「未运行」
    assert "paintTaskBadge" in farm_js
    assert "等待隧道恢复" in farm_js and "运行中 · 等待唤醒" in farm_js
    # 复选框事件仍绑定全部 8 项
    for cid in ("o-order-auto", "o-device-batch", "o-cloud-vlm"):
        assert f"'{cid}'" in farm_js


def test_logs_page_toolbar_capsules_and_icons(client, helpers):
    _register(client, helpers, "g10g-logs@example.com", bind=True)
    body = client.get("/app/logs").text
    assert 'class="logs-page"' in body
    assert 'class="log-tools"' in body
    for marker in ('id="btn-log-pause"', 'id="btn-log-copy"', 'id="btn-log-clear"',
                   'id="log-copy-toast"', 'id="logs"', 'id="log-status"', 'id="log-phase"'):
        assert marker in body, f"日志页缺少 {marker}"
    assert 'class="icon-btn log-clear-btn"' in body
    css = _static("app.css")
    for token in (".logs-page {", ".logs-head {", ".log-tools {", ".log-clear-btn"):
        assert token in css, f"app.css 缺少 {token}"
    assert ".log-tools .btn.sm" in css and "border-radius: var(--r-pill)" in css


# ================================================================ 3) App v0.2.13
def test_app_logs_tab_circle_tool_buttons_and_card_without_toolbar():
    tab = _text(ETS / "view" / "LogsTab.ets")
    card = _text(ETS / "view" / "LogCard.ets")
    # 三个圆形图标按钮（暂停/继续、复制、清屏）统一在顶栏右上角
    assert "@Builder\n  CircleTool(" in tab
    assert "Button({ type: ButtonType.Circle })" in tab
    assert "AppIcon({ kind: kind, iconSize: 15" in tab
    assert "this.CircleTool(\n            this.autoScroll ? 'pause' : 'play'," in tab
    assert "this.CircleTool('copy', '复制日志', false, () => { this.copyLogs(); })" in tab
    assert "this.CircleTool('trash', '清空日志', false, () => { this.clearLogs(); })" in tab
    # 暂停态切换为继续/播放图标并带轻度高亮
    assert "this.autoScroll ? 'pause' : 'play'" in tab
    assert "active ? Color2.accentSoft : Color2.raised" in tab
    assert "active ? Color2.accent : Color2.label" in tab
    # 条数小胶囊与「日志」标题同一顶栏
    assert "Text(this.lines.length + ' / ' + MAX_LINES)" in tab
    assert "Blank()" in tab
    # 日志卡片内部不再放按钮行
    assert "Button(" not in card and "AppIcon" not in card
    assert "onToggleScroll" not in card and "onClear" not in card and "onCopy" not in card
    # LogCard 调用不再传入工具栏回调
    assert "LogCard({\n          lines: this.lines,\n          autoScroll: this.autoScroll,\n        })" in tab


def test_app_settings_back_icon_plain_arrow_without_button_shell():
    src = _text(ETS / "view" / "SettingsPage.ets")
    assert "AppIcon({ kind: 'arrowLeft', iconSize: 22, color: Color2.label })" in src
    assert ".width(40)" in src and ".height(40)" in src
    assert ".backgroundColor(Color.Transparent)" in src
    # 去掉圆角/边框按钮外壳
    block = src[src.index("Row() {\n        Row() {"):src.index(".onClick(() => { this.onBack(); })")]
    assert "Radius" not in block and "border(" not in block and "raised" not in block
    assert ".hitTestBehavior(HitTestMode.Block)" in block


def test_app_icons_registry_and_all_svgs_fill_only():
    icons = _text(ETS / "view" / "Icons.ets")
    for token in ("if (this.kind === 'arrowLeft')", "$r('app.media.ic_arrow_left')",
                  "if (this.kind === 'pause')", "if (this.kind === 'play')",
                  "if (this.kind === 'trash')", "if (this.kind === 'copy')"):
        assert token in icons, f"Icons.ets 缺少 {token}"
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 17, f"ic_*.svg 数量不应少于 17，实际 {len(svgs)}"
    for path in svgs:
        content = _text(path)
        assert "fill=" in content, f"{path.name} 缺少 fill"
        assert "stroke=" not in content, f"{path.name} 出现 stroke"
    arrow = _text(MEDIA / "ic_arrow_left.svg")
    assert "fill=" in arrow and "stroke=" not in arrow


# ================================================================ 4) 版本 / 基线 / 手册
def test_version_0_2_13_bumped():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000014
    assert app["app"]["versionName"]
    assert app["app"]["icon"] == "$media:app_icon"


def test_zero_regression_baselines():
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest
    keepalive = _text(ETS / "service" / "KeepAlive.ets")
    for token in ("STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS", "avSession.createAVSession",
                  "BG_MODE_AUDIO: string = 'audioPlayback'", "BG_MODE_LOCATION: string = 'location'"):
        assert token in keepalive, f"KeepAlive 基线被破坏：缺少 {token}"
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge
    for path in (HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
                 MEDIA / "app_icon.png"):
        with Image.open(path) as img:
            assert img.size == (1024, 1024) and img.mode == "RGBA"
            px = img.convert("RGBA")
            for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
                assert px.getpixel(xy) == (255, 255, 255, 219)
    assert (ETS / "service" / "AppLifecycle.ets").is_file()
    assert (ETS / "service" / "TunnelWatchdog.ets").is_file()


def test_manuals_synced_for_gate10g():
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 10G", "0.2.13", "1000014", "平滑", "hbCanvas",
                  "ic_arrow_left", "Toggle Switch", "通道 A · 星空助手"):
        assert token in doc1, f"手册 01 缺少 {token}"
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 10G", "0.2.13", "1000014"):
        assert token in readme, f"手册 README 缺少 {token}"
