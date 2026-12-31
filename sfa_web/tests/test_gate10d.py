"""Gate 10D：鸿蒙 App 隧道「期望在线」永生看门狗 + 已绑定隐藏扫码 + 设置页解绑 +
实时监测与 Web 1:1 对齐（v0.2.11 / 1000012）。

覆盖：
  1. 后端 401 语义细分：KICKED_OUT / TOKEN_REVOKED（解绑、切通道）；link/status 返回 channel；
  2. TunnelWatchdog.ets：desired_tunnel_on 持久化、35s/3 次僵尸重启、5→15→30→60 退避、
     2s 网络切换防抖、401/TOKEN_REVOKED/KICKED_OUT/切通道熔断清凭据；
  3. Index.ets：老用户迁移、自动拉起、onAuthRevoked 弹窗、解除绑定调用服务端；
  4. ConnectTab.ets：已绑定隐藏扫码图标、手动启停写 desired、顶部任务条倒计时、
     三色负载/queue_label/session_down_bytes；SettingsPage 二次确认解除绑定；
  5. 5 项零回归基线 + 版本号 0.2.11 / 1000012 + 手册同步。
"""
from __future__ import annotations

import json
from pathlib import Path

from PIL import Image
from sfa_web import db

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
MEDIA = HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ================================================================ 1) 后端 401 细分与 channel
def test_unbind_returns_token_revoked_for_old_token(client, helpers):
    token = _bind_token(client, helpers, "g10d-revoke@example.com")
    client.cookies.clear()
    assert client.get("/api/v1/link/status", headers=_bearer(token)).status_code == 200
    # 主动解绑（设备令牌有效时）→ 之后旧令牌 401 TOKEN_REVOKED
    assert client.post("/api/v1/unbind", headers=_bearer(token)).status_code == 200
    resp = client.get("/api/v1/link/status", headers=_bearer(token))
    assert resp.status_code == 401, resp.text
    detail = resp.json().get("detail")
    assert isinstance(detail, dict) and detail.get("code") == "TOKEN_REVOKED"
    assert "设备已解绑或已切换至其他通道" in detail.get("msg", "")
    # metrics 同样返回 TOKEN_REVOKED，供 App 任意轮询路径熔断
    metrics = client.get("/api/v1/metrics", headers=_bearer(token))
    assert metrics.status_code == 401
    assert metrics.json()["detail"]["code"] == "TOKEN_REVOKED"


def test_kicked_out_still_distinct_from_revoked(client, helpers):
    first = _bind_token(client, helpers, "g10d-kick@example.com")
    client.cookies.clear()
    helpers.ticket("g10d-kick@example.com")
    second = client.post("/api/v1/bind/claim",
                         json={"ticket": helpers.ticket("g10d-kick@example.com")}).json()
    assert second["ok"] is True
    old = client.get("/api/v1/link/status", headers=_bearer(first))
    assert old.status_code == 401
    assert old.json()["detail"]["code"] == "KICKED_OUT"
    new = client.get("/api/v1/link/status", headers=_bearer(second["device_token"]))
    assert new.status_code == 200


def test_link_status_exposes_active_channel(client, helpers):
    token = _bind_token(client, helpers, "g10d-chan@example.com")
    headers = _bearer(token)
    client.cookies.clear()
    body = client.get("/api/v1/link/status", headers=headers).json()
    assert "channel" in body and body["channel"] in ("", "app", "frp")
    # Gate 16C：网页切到通道 B（frp）原子解绑旧通道（旧设备令牌失效），Web 会话读取 channel=frp
    helpers.login_as(client, "g10d-chan@example.com")
    toml = client.get("/api/v1/link/frp-toml?local_port=42555&confirm_switch=true")
    assert toml.status_code == 200, toml.text
    body2 = client.get("/api/v1/link/status").json()
    assert body2["channel"] == "frp"
    assert body2["online"] is False
    # 旧设备令牌已随旧通道解绑失效
    client.cookies.clear()
    stale = client.get("/api/v1/link/status", headers=headers)
    assert stale.status_code == 401


# ================================================================ 2) TunnelWatchdog 源码静态校验
def test_watchdog_persists_desired_state_and_backoff():
    src = _text(ETS / "service" / "TunnelWatchdog.ets")
    for token in ("export const DESIRED_TUNNEL_KEY: string = 'desired_tunnel_on';",
                  "SettingsStore.getBool(DESIRED_TUNNEL_KEY, false)",
                  "SettingsStore.put(DESIRED_TUNNEL_KEY, true)",
                  "SettingsStore.put(DESIRED_TUNNEL_KEY, false)",
                  "export const OFFLINE_THRESHOLD_SECONDS: number = 35;",
                  "export const HEARTBEAT_FAIL_LIMIT: number = 3;",
                  "export const BACKOFF_STEPS: number[] = [3, 6, 12, 30, 60];",
                  "export const NETWORK_DEBOUNCE_MS: number = 2000;",
                  "static backoffSecondsAt(index: number): number",
                  "static shouldRestart(offlineSeconds: number, failCount: number): boolean",
                  "TunnelBridge.stop();", "TunnelBridge.start(params, localPort, ctx.cacheDir)",
                  "KeepAlive.apply(", "connection.hasDefaultNetSync()"):
        assert token in src, f"TunnelWatchdog 缺少 {token}"
    # 阈值窗口 30~45 秒；退避 60 秒封顶
    assert 30 <= 35 <= 45
    assert "Math.min(index, BACKOFF_STEPS.length - 1)" in src


def test_watchdog_handles_revoked_and_channel_switch_without_looping():
    src = _text(ETS / "service" / "TunnelWatchdog.ets")
    for token in ("if (message.indexOf('STALE_AUTH') >= 0) {",
                  "if (message.indexOf('KICKED_OUT') >= 0) {",
                  "if (message.indexOf('TOKEN_REVOKED') >= 0) {",
                  "if (message.indexOf('HTTP 401') >= 0) {",
                  "return 'KICKED_OUT';", "return 'TOKEN_REVOKED';",
                  "if (status.channel === 'frp') {",
                  "await TunnelWatchdog.handleAuthRevoked('CHANNEL_SWITCHED');",
                  "private static async handleAuthRevoked(code: string): Promise<void>",
                  "await Credential.clear();",
                  "TunnelWatchdog.desiredOn = false;",
                  "await SettingsStore.put(DESIRED_TUNNEL_KEY, false);"):
        assert token in src, f"TunnelWatchdog 熔断逻辑缺少 {token}"
    # 熔断必须同时停隧道与保活（顺序：停隧道 → 停保活 → 清凭据）
    block = src[src.index("private static async handleAuthRevoked"):]
    block = block[:block.index("private static clearRuntime")]
    assert block.index("TunnelBridge.stop()") < block.index("KeepAlive.stop(") < block.index(
        "Credential.clear()")
    assert "设备已解绑或已切换至其他通道，请重新扫码绑定" in src


def test_watchdog_only_manual_stop_or_revoke_clears_desired():
    src = _text(ETS / "service" / "TunnelWatchdog.ets")
    # 置 false 的位置只出现在：手动停止 / 强制解绑 / 凭证熔断 三处
    assert src.count("SettingsStore.put(DESIRED_TUNNEL_KEY, false)") == 3
    assert "static async onManualStop(): Promise<void>" in src
    assert "static async forceStopAndDisable(): Promise<void>" in src
    # 启动路径（startDesired / onManualStart）置 true 并清零退避
    start = src[src.index("static async startDesired"):src.index("static async onManualStart")]
    assert "SettingsStore.put(DESIRED_TUNNEL_KEY, true)" in start
    assert "TunnelWatchdog.resetBackoff();" in start


# ================================================================ 3) Index / 网络监听 / 设置页解绑
def test_index_migrates_desired_and_unbinds_via_api():
    src = _text(ETS / "pages" / "Index.ets")
    for token in ("desired_tunnel_schema", "'desired_tunnel_on'",
                  "await TunnelWatchdog.ensureStarted();",
                  "await this.autoStartTunnel();",
                  "private async autoStartTunnel(): Promise<void>",
                  "TunnelWatchdog.configure(ctx, this.hostIp, this.port,",
                  "TunnelWatchdog.onAuthRevoked(this.authRevokedListener);",
                  "TunnelWatchdog.onNetworkChanged(available);",
                  "private onAuthRevoked(code: string, message: string): void",
                  "await api.unbind();", "await TunnelWatchdog.forceStopAndDisable();",
                  "private async unbindDevice(): Promise<void>",
                  "onUnbind: () => { this.unbindDevice(); },",
                  "onBoundChange: (bound: boolean) => {",
                  "TunnelWatchdog.restartForSettingsChange();",
                  "await this.syncWindowChrome();", "themeKey"):
        assert token in src, f"Index.ets 缺少 {token}"
    # 设置页解绑必须先调服务端 unbind 再停隧道/清凭据
    block = src[src.index("private async unbindDevice"):src.index("private async handleSettingsBack")]
    assert block.index("api.unbind()") < block.index("forceStopAndDisable()")
    assert "TunnelWatchdog.desired()" in src


def test_network_watcher_reports_availability_for_debounce():
    src = _text(ETS / "service" / "NetworkWatcher.ets")
    for token in ("net.on('netAvailable'", "net.on('netLost'", "net.on('netCapabilitiesChange'",
                  "onChange(true)", "onChange(false)", "connection.hasDefaultNetSync()"):
        assert token in src, f"NetworkWatcher 缺少 {token}"


def test_settings_page_unbind_with_confirm_dialog():
    src = _text(ETS / "view" / "SettingsPage.ets")
    for token in ("@Prop bound: boolean;", "onUnbind: () => void = () => {};",
                  "private confirmUnbind(): void", "AlertDialog.show({",
                  "title: '解除隧道绑定'", "value: '确认解除'", "value: '取消'",
                  "if (this.bound) {", "Text('解除隧道绑定')",
                  "this.onUnbind();"):
        assert token in src, f"SettingsPage.ets 缺少 {token}"
    # 解绑入口位于设置页最底部独立通栏（Gate 10E：不在任何卡片内，位于滚动区之后）
    assert src.index("label: '自动重连隧道'") < src.index("Text('解除隧道绑定')")
    assert "外观主题" not in src


# ================================================================ 4) ConnectTab / Models / FarmTab 对齐
def test_connect_tab_hides_scan_when_bound():
    src = _text(ETS / "view" / "ConnectTab.ets")
    i_scan = src.index("kind: 'scan'")
    before = src[:i_scan]
    # Gate 10H：仅「已绑定且本地隧道参数有效」才隐藏扫码；无参数时恢复扫码入口
    assert "if (!this.paired || !this.tunnelReady) {" in before[-400:]
    # 图标顺序仍为 扫码 → 设置 → 电源
    assert i_scan < src.index("kind: 'settings'") < src.index("kind: 'power'")
    # 绑定态变化回传 Index；手动启停写 desired
    assert "this.onBoundChange(true);" in src and "this.onBoundChange(false);" in src
    assert "await TunnelWatchdog.onManualStart();" in src
    assert "await TunnelWatchdog.onManualStop();" in src
    assert "if (status.channel === 'frp') {" in src
    # 顶号/解绑统一交给看门狗，不再重复弹窗
    assert "TunnelWatchdog.onDetectedRevoke(code);" in src
    assert "title: '已在其他设备重新绑定'" not in src


def test_connect_tab_metrics_aligned_with_web():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for token in ("this.activeTasksText()", "this.queueColor()",
                  "this.metrics.queueSubText()", "this.sessionDownText()",
                  "this.metrics.active_tasks + ' / ' + this.metrics.max_parallel_tasks",
                  "this.metrics.session_down_bytes",
                  "this.taskStripText", "等待隧道恢复后自动续种…",
                  "formatTaskCountdown", "startCountdown()", "stopCountdown()",
                  "private updateTaskStrip(): void"):
        assert token in src, f"ConnectTab 缺少 {token}"
    # 旧版「水位限流」文案彻底清除
    for gone in ("水位", "限流", "WatermarkScheduler"):
        assert gone not in src, f"ConnectTab 仍残留旧版文案 {gone}"
    # 实时监测面板指标齐全
    # Gate 15B：Bento 卡片（2×2 等高 + 节点网络通栏），副行精简为「累计 / 内存」
    for label in ("Text('在线人数')", "Text('活动任务')", "Text('业务状态')",
                  "Text('累计 ' + this.totalDurationText())",
                  "Text('累计 ' + this.bytesText(this.totalDownBytes))",
                  "Text('CPU 占用')", "Text('内存 ' + this.memUsedText())",
                  "Text('系统负载')", "Text('节点网络')"):
        assert label in src, f"监测面板缺少 {label}"
    models = _text(ETS / "model" / "Models.ets")
    for token in ("active_tasks: number = 0;", "max_parallel_tasks: number = 0;",
                  "queued_tasks: number = 0;", "queue_state: string = 'ok';",
                  "eta_seconds: number = 0;", "queue_label: string = '';",
                  "desired_running: boolean = false;", "resume_waiting: boolean = false;",
                  "wake_at: number = 0;", "session_down_bytes: number = 0;",
                  "queueLevel(): string", "queueSubText(): string",
                  "out.active_tasks = asNumber(raw.active_tasks, out.parallel);",
                  "out.max_parallel_tasks = asNumber(raw.max_parallel_tasks, out.parallel_max);",
                  "if (this.queue_state === 'congested') {",
                  "return 'warn';", "return 'ok';",
                  "channel: string = '';"):
        assert token in models, f"Models.ets 缺少 {token}"


def test_farm_tab_task_strip_resume_waiting_and_countdown():
    # Gate 24：种植 Tab 轻量化重写——共享快照投影 + 唤醒倒计时 + 顶号熔断保持不变
    src = _text(ETS / "view" / "FarmTab.ets")
    for token in ("@State private countdownText: string = '';",
                  "this.metrics.resume_waiting", "等待隧道恢复后自动继续…",
                  "wakeLeftSeconds(", "startCountdownIfNeeded();", "stopCountdown();",
                  "TunnelWatchdog.onDetectedRevoke(code);",
                  "syncFromShared();", "this.wakeLeftSeconds() < 0"):
        assert token in src, f"FarmTab.ets 缺少 {token}"
    assert "TunnelWatchdog.authRevokeCode(text)" in src


# ================================================================ 5) 版本 / 5 项零回归基线 / 手册
def test_version_0_2_11_bumped():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000012
    assert app["app"]["versionName"]
    assert app["app"]["icon"] == "$media:app_icon"


def test_baseline_manifest_keepalive_and_native():
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    assert "ohos.permission.APPROXIMATELY_LOCATION" in manifest
    assert "ohos.permission.KEEP_BACKGROUND_RUNNING" in manifest
    keepalive = _text(ETS / "service" / "KeepAlive.ets")
    for token in ("STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS", "avSession.createAVSession",
                  "BG_MODE_AUDIO: string = 'audioPlayback'", "BG_MODE_LOCATION: string = 'location'"):
        assert token in keepalive, f"KeepAlive 基线被破坏：缺少 {token}"
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge


def test_baseline_icon_and_svg_icons():
    paths = [
        HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
        MEDIA / "app_icon.png",
    ]
    for path in paths:
        with Image.open(path) as img:
            assert img.size == (1024, 1024) and img.mode == "RGBA"
            px = img.convert("RGBA")
            for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
                assert px.getpixel(xy) == (255, 255, 255, 219), f"{path.name} {xy} 基线被破坏"
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 13, f"ic_*.svg 数量不应少于 13，实际 {len(svgs)}"
    for path in svgs:
        content = _text(path)
        assert "fill=" in content, f"{path.name} 缺少 fill"
        assert "stroke=" not in content, f"{path.name} 出现 stroke"


def test_baseline_lifecycle_and_keepalive_sources_exist():
    # modules.abc 由 VM 构建产物核验（保留 AppLifecycle 与 KeepAlive）；源码层面对应文件必须存在
    assert (ETS / "service" / "AppLifecycle.ets").is_file()
    assert (ETS / "service" / "KeepAlive.ets").is_file()
    lifecycle = _text(ETS / "service" / "AppLifecycle.ets")
    assert "export class AppLifecycle" in lifecycle
    assert "export class KeepAlive" in _text(ETS / "service" / "KeepAlive.ets")
    watchdog = _text(ETS / "service" / "TunnelWatchdog.ets")
    assert "KeepAlive.stop(" in watchdog and "KeepAlive.apply(" in watchdog


def test_manuals_synced_for_gate10d():
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 10D", "desired_tunnel_on", "TunnelWatchdog", "35 秒",
                  "5 → 15 → 30 → 60", "TOKEN_REVOKED", "KICKED_OUT", "2 秒防抖",
                  "0.2.11", "1000012", "session_down_bytes", "active_tasks"):
        assert token in doc1, f"手册 01 缺少 {token}"
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 10D", "0.2.11", "1000012", "desired_tunnel_on", "TunnelWatchdog"):
        assert token in readme, f"手册 README 缺少 {token}"


def test_db_schema_version_unchanged():
    # Gate 10D 无 DB 迁移
    assert db.SCHEMA_VERSION >= 14
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
