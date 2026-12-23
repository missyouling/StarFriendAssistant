"""Gate 8D：双模式后台保活 + App/Web 状态文案与红绿状态色 + Web 去大标题/卡片底对齐（v0.2.6）。

覆盖：
  1. 音频保活彻底移除混音并发 API，恢复 Gate 5 稳定路径；新增定位长任务保活
     （module 声明 audioPlayback+location 与三项定位权限；geoLocationManager 极低频监听、
     不读取/不上报坐标；停止时 off + stopBackgroundRunning）；
  2. 设置页新增「后台保活方式」切换（音频保活 / 定位保活（不打断视频）），Index 持久化并平滑重启；
  3. App 与 Web 文案统一：绑定状态/隧道状态/业务状态、本次时长/累计时长/下行流量/累计流量、
     内存仅显示 MB 占用量；正常绿/异常红；业务状态纯文字无圆点；
  4. Web 去掉顶栏大标题，侧栏顶部基准线平齐；状态页/向导页/种植页等网格卡片底边严格对齐；
  5. 版本 0.2.6 / 1000007；手册 01 与 README 同步。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _block(css: str, selector: str) -> str:
    start = css.index(selector)
    end = css.index("}", start)
    return css[start:end + 1]


def _register_bound(client, helpers, email: str) -> None:
    helpers.register(client, email)
    claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert claim.status_code == 200, claim.text


# ================================================================ 1) 鸿蒙双模式保活
def test_harmony_dual_keepalive_audio_stable_and_location_mode():
    src = _text(ETS / "service" / "KeepAlive.ets")
    # Gate 8G：GAME 流 + AudioSession 并发混音（不抢焦点），同时保留 AVSession/长时任务
    assert "STREAM_USAGE_GAME" in src
    assert "CONCURRENCY_MIX_WITH_OTHERS" in src
    assert "activateAudioSession" in src
    assert "deactivateAudioSession" in src
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith(("//", "*", "/*")))
    assert "setSilentModeAndMixWithOthers" not in code
    assert "renderer.setVolume(VOLUME);" in src
    assert "await renderer.start();" in src
    assert "renderer.on('audioInterrupt'" in src
    assert "BG_MODE_AUDIO: string = 'audioPlayback'" in src
    assert "bgModes.push(BG_MODE_AUDIO)" in src
    assert "SAMPLE_RATE: number = 8000" in src
    assert "DITHER_AMPLITUDE: number = 1" in src
    # 定位路径：动态权限 + 低频定位监听 + 多模式长时任务，不读取坐标
    for token in ("BG_MODE_LOCATION: string = 'location'",
                  "LOCATION_INTERVAL_SECONDS",
                  "abilityAccessCtrl.createAtManager()",
                  "requestPermissionsFromUser(",
                  "APPROXIMATELY_LOCATION", "LOCATION_IN_BACKGROUND",
                  "geoLocationManager.isLocationEnabled()",
                  "geoLocationManager.on('locationChange'",
                  "PowerConsumptionScenario.LOW_POWER_CONSUMPTION",
                  "bgModes.push(BG_MODE_LOCATION)",
                  "startBackgroundRunning(context, bgModes, agent)",
                  "geoLocationManager.off('locationChange')",
                  "backgroundTaskManager.stopBackgroundRunning(context)"):
        assert token in src, f"KeepAlive.ets 缺少 {token}"
    # 回调内绝不读取任何坐标字段
    assert "latitude" not in src and "longitude" not in src


def test_harmony_module_declares_dual_background_modes_and_location_permissions():
    manifest = _text(ROOT / "sfa_harmony" / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for permission in ("ohos.permission.APPROXIMATELY_LOCATION",
                       "ohos.permission.LOCATION",
                       "ohos.permission.LOCATION_IN_BACKGROUND"):
        assert permission in manifest, f"module.json5 缺少权限 {permission}"
    for reason in ("$string:reason_approximately_location", "$string:reason_location",
                   "$string:reason_location_background"):
        assert reason in manifest, f"module.json5 缺少权限理由 {reason}"
    strings = _text(ROOT / "sfa_harmony" / "entry" / "src" / "main" / "resources"
                    / "base" / "element" / "string.json")
    for name in ("reason_approximately_location", "reason_location",
                 "reason_location_background"):
        assert name in strings, f"string.json 缺少 {name}"


def test_harmony_settings_and_index_keepalive_mode_switch():
    settings = _text(ETS / "view" / "SettingsPage.ets")
    assert "@Link keepAliveAudio: boolean;" in settings
    assert "@Link keepAliveLocation: boolean;" in settings
    assert "音频长任务保活" in settings and "定位长任务保活" in settings
    assert "onKeepAliveChange" in settings
    assert "keepAliveAudio = value;" in settings
    assert "keepAliveLocation = value;" in settings
    index = _text(ETS / "pages" / "Index.ets")
    for token in ("keepAliveAudio", "keepAliveLocation",
                  "SettingsStore.getString('keep_alive_schema', '') !== 'dual'",
                  "SettingsStore.put('keep_alive_audio', this.keepAliveAudio)",
                  "SettingsStore.put('keep_alive_location', this.keepAliveLocation)",
                  "KeepAlive.apply(ctx, audioOn, locationOn)"):
        assert token in index, f"Index.ets 缺少 {token}"


# ================================================================ 2) App 文案 / 颜色 / 内存单位
def test_harmony_connect_labels_colors_and_memory_units():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for label in ("Text('绑定状态')", "Text('隧道状态')", "Text('服务端')",
                  "Text('在线人数')", "Text('活动任务')", "Text('业务状态')",
                  "Text('在线时长')", "Text('累计 ' + this.totalDurationText())",
                  "Text('隧道流量')", "Text('累计 ' + this.bytesText(this.totalDownBytes))",
                  "Text('CPU 占用')", "Text('内存 ' + this.memUsedText())",
                  "Text('系统负载')", "Text('节点网络')"):
        assert label in src, f"ConnectTab 缺少 {label}"
    # Gate 15B：Bento 卡片去掉冗长的旧副文标签
    for legacy in ("Text('累计时长')", "Text('下行流量')", "Text('累计流量')", "Text('内存占用')"):
        assert legacy not in src, f"ConnectTab 仍残留旧卡片文案 {legacy}"
    assert "Text('本次时长 ' + this.sessionDurationText())" in src
    for gone in ("Text('绑定')", "Text('本地')", "Text('业务')",
                 "Text('本次在线时长')", "Text('累计在线时长')",
                 "Text('本次下行（服务端→客户端）')", "Text('累计下行流量')"):
        assert gone not in src, f"ConnectTab 仍含旧文案 {gone}"
    # 正常绿 / 异常红
    for token in ("this.paired ? Color2.ok : Color2.danger",
                  "this.phase === TunnelPhase.RUNNING ? Color2.ok : Color2.danger",
                  "this.serverOnline ? Color2.ok : Color2.danger",
                  "this.metrics.online_devices > 0 ? Color2.ok : Color2.danger",
                  "this.queueColor()",
                  "this.businessOn() ? Color2.ok : Color2.danger"):
        assert token in src, f"ConnectTab 缺少状态颜色 {token}"
    assert "Text(this.businessOn() ? '运行中' : '已停止')" in src
    assert "Text(this.businessOn() ? '开启' : '关闭')" not in src
    # 内存仅显示占用量（Gate 15B：自适应 GB/MB），不再显示百分比；业务状态无圆点指示灯
    assert "private memUsedText(): string" in src and "Text('内存 ' + this.memUsedText())" in src
    assert "' MB / '" not in src
    assert "serverMemPct" not in src
    # 业务状态列不再包含 Circle 圆点
    start = src.index("Text('业务状态')")
    biz_block = src[start:src.index("// 实时监测面板", start)]
    assert "Circle()" not in biz_block
    # Gate 10D：活动任务按三色负载联动，不再用 parallel > 0 二值判断
    assert "this.metrics.parallel > 0 ? Color2.ok : Color2.danger" not in src
    assert "this.activeTasksText()" in src


# ================================================================ 3) Web 状态页文案 / 颜色 / 无圆点 / 内存 MB
def test_web_status_labels_colors_no_dot_and_memory_only_mb(client, helpers):
    _register_bound(client, helpers, "g8d-web@example.com")
    body = client.get("/app/status").text
    for label in ("绑定状态", "隧道状态", "在线人数", "活动任务", "业务状态",
                  "在线时长", "累计", "隧道流量", "CPU", "节点网络", "负载"):
        assert label in body, f"状态页缺少文案 {label}"
    for gone in ("本次在线时长", "累计在线时长", "本次下行流量", "累计下行流量",
                 "本次下行（服务端→客户端）"):
        assert gone not in body, f"状态页仍含旧文案 {gone}"
    assert 'id="monBusinessDot"' not in body
    assert ">业务<" not in body
    # Gate 13A：内存占用卡已移除，CPU 卡进度条初始 width:0%
    assert 'id="monMem"' not in body
    assert 'id="cfCpuBar" style="width:0%"' in body
    # 已绑定用户：绑定状态绿；未启动/离线为红
    assert 'class="v ok" id="stateBind"' in body
    assert 'class="v bad" id="stateLocal"' in body
    # 业务状态默认纯文字「已停止」红色（Gate 10G 合并进顶部概览卡，统一 .v 样式）
    assert 'class="v bad" id="monBusiness">已停止<' in body
    assert '<span class="v mono bad" id="monOnline">0<' in body
    assert '<span class="v mono bad" id="monParallel"' in body
    assert "0 / 20<" in body, "Gate 9C：活动任务分母同步显示系统设置并行上限（默认 20）"


def test_web_unbound_status_uses_red_binding_state(client, helpers):
    helpers.register(client, "g8d-unbound@example.com")
    body = client.get("/app/status").text
    assert 'class="v bad" id="stateBind"' in body
    assert 'id="deviceInfoPanel"' in body


def test_web_js_unified_status_colors_and_memory_format():
    monitor = _text(ROOT / "sfa_web" / "static" / "monitor.js")
    assert "onlineCount > 0 ? 'ok' : 'bad'" in monitor
    # Gate 10B：活动任务颜色随三色负载联动（ok 绿 / busy 橙 / congested 红）
    assert "queueState === 'congested' ? 'bad' : (queueState === 'busy' ? 'warn' : 'ok')" in monitor
    assert "on ? '运行中' : '已停止'" in monitor
    assert "on ? 'ok' : 'bad'" in monitor
    assert "monBusinessDot" not in monitor
    # Gate 13A：在线时长由 task_duration 同源字段驱动（1 秒平滑递增），不再直接读旧 session_online_seconds
    assert "taskDuration" in monitor and "paintDuration" in monitor
    assert "d.task_session_seconds" in monitor and "d.task_total_seconds" in monitor
    assert "memPct" not in monitor
    status = _text(ROOT / "sfa_web" / "templates" / "status.html")
    assert "本次在线" not in status
    connect = _text(ROOT / "sfa_web" / "static" / "connect.js")
    assert "'v ' + (ok ? 'ok' : 'bad')" in connect
    assert "setState('stateBind', bound ? '已绑定' : '未绑定', bound)" in connect
    assert "setState('stateLocal', online ? '运行中' : '未启动', online)" in connect
    # Gate 10G：服务端状态格已并入顶部概览卡，不再单独渲染 stateServer
    assert "stateServer" not in connect


# ================================================================ 4) Web 去大标题 + 卡片底部对齐
def test_web_topbar_removed_heading_and_rail_baseline():
    base = _text(ROOT / "sfa_web" / "templates" / "base.html")
    topbar = base[base.index('<header class="topbar">'):base.index("</header>")]
    assert "<h1" not in topbar and "block heading" not in base
    # Gate 9A：顶栏 3 个纯图标按钮（主题 / 设置 / 退出）
    assert len(re.findall(r'class="icon-btn', topbar)) == 3
    assert 'data-theme-toggle' in topbar and 'action="/logout"' in topbar
    assert 'href="/app/settings"' in topbar
    for template in (ROOT / "sfa_web" / "templates").glob("*.html"):
        assert "block heading" not in _text(template), f"{template.name} 仍保留页面大标题块"
    css = _text(ROOT / "sfa_web" / "static" / "app.css")
    rail = _block(css, ".rail {")
    assert "margin-top: 0;" in rail
    topbar_css = _block(css, ".topbar {")
    assert "justify-content: flex-end" in topbar_css
    assert "height: var(--topbar-h)" in topbar_css
    assert ".topbar h1" not in css


def test_web_cards_stretch_equal_bottom_in_grids():
    css = _text(ROOT / "sfa_web" / "static" / "app.css")
    # Gate 10G：状态页底部两卡并排等高（.status-bottom）
    status = _block(css, ".status-bottom {")
    assert "align-items: stretch" in status
    bottom_child = _block(css, ".status-bottom > .panel {")
    assert "display: flex" in bottom_child and "flex-direction: column" in bottom_child
    bottom_body = _block(css, ".status-bottom > .panel > .panel-body {")
    assert "flex: 1 1 auto" in bottom_body
    two_col = _block(css, ".two-col {")
    assert "align-items: stretch" in two_col
    two_child = _block(css, ".two-col > .panel,")
    assert "display: flex" in two_child
    assert "flex-direction: column" in two_child
    assert "height: 100%" in two_child
    onboarding = _block(css, ".onboarding-channels {")
    assert "align-items: stretch" in onboarding
    channel = _block(css, ".onboarding-channels > .channel-card {")
    assert "display: flex" in channel and "height: 100%" in channel
    assert "align-items: start" not in two_col and "align-items: start" not in onboarding


def test_web_menu_pages_have_no_big_heading(client, helpers):
    helpers.register(client, "g8d-menu@example.com")
    for path in ("/app/status", "/app/onboarding", "/app/farm", "/app/logs",
                 "/app/recognition", "/app/collect", "/app/friends"):
        body = client.get(path).text
        assert "<h1" not in body, f"{path} 仍存在顶部大标题"
        assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body) == [], f"{path} 出现内联脚本"


# ================================================================ 5) 版本 / 手册
def test_version_0_2_6():
    app = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    assert '"versionCode": 1000026' in app
    assert '"versionName": "0.2.25"' in app


def test_manual_01_synced_for_gate8d():
    doc = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 8D", "音频保活", "定位保活（不打断视频）", "keep_alive_mode",
                  "geoLocationManager.on('locationChange'", "BackgroundMode.LOCATION",
                  "不上报", "绑定状态", "隧道状态", "业务状态", "本次时长", "累计时长",
                  "下行流量", "累计流量", "仅显示占用量", "align-items: stretch",
                  "极简顶栏"):
        assert token in doc, f"手册 01 缺少 {token}"
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("绑定状态", "隧道状态", "业务状态", "音频保活", "定位保活", "模式"):
        assert token in readme, f"手册 README 缺少 {token}"
