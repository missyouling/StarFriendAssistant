"""Gate 12B：P0 真机溯源根治 App 熄屏掉线 + App 三态主题与切换零跳动 +
Web 邮件通知订阅 + 状态/种植页细节对齐（v0.2.16 / 1000017）。

覆盖：
  1. App 保活根治（v0.2.16）：
     - KeepAlive 改用 writeData 回调喂帧（不再 setInterval + 同步 renderer.write 2 秒缓冲）；
       保活巡检检测 writeData 回调停摆（WRITE_STALL_MS）并重建；
       注册 continuousTaskCancel / continuousTaskSuspend 监听，长时任务丢失自动重建；
       长时任务申请成功/失败（含错误码）与 AVSession PLAY 激活回执日志；
     - 版本 0.2.16 / 1000017 + 5 项零回归基线（含 ic_theme_auto.svg 纯 fill、stroke=0）；
  2. App 三态主题与全局共享状态源：
     - ThemeStore 三态（daylight / orbital / auto）+ 06:00~18:59 浅色 / 19:00~05:59 深色；
     - 顶栏图标浅色太阳 / 深色月亮 / 自动日夜图标；Index 每 60 秒检测自动切换；
       与 Web user_settings.theme 双向同步（patchUserTheme）；
     - AppState（AppStorage 单例）收口 tunnelOnline / taskRunning / desiredRunning /
       resumeWaiting / metrics；FarmTab @StorageProp 绑定 + 乐观更新 + 短防抖锁；
  3. Web 邮件通知订阅：
     - user_settings 新增 4 个通知偏好字段（默认全关）；
     - notifier 异步发送 + 冷却防刷屏 + 隧道离线 ≥ 2 分钟阈值 + 离线→在线边沿恢复通知；
     - 设置页「邮件通知」卡片（4 个 Toggle Switch 自动保存 + SMTP 未配置提示）；
  4. Web 状态页双按钮等高齐底 + 种植页状态条外置 + 删清点订单。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from sfa_web import db, notifier, user_settings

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
        return claim.json()["device_token"]
    return ""


# ================================================================ 1) App 保活根治
def test_keepalive_uses_writedata_callback_not_blocking_write():
    src = _text(ETS / "service" / "KeepAlive.ets")
    # 真机根因：setInterval + 同步 renderer.write(2 秒缓冲) 在后台被冻结阻塞 19~27 秒；
    # 必须改为 writeData 回调由音频服务按帧率主动拉取 PCM。
    for token in (
        "renderer.on('writeData'",
        "audio.AudioDataCallbackResult.VALID",
        "KeepAlive.lastWriteAt = Date.now();",
        "KeepAlive.writeFrames += 1;",
        "WRITE_STALL_MS: number = 30000;",
    ):
        assert token in src, f"KeepAlive.ets 缺少 writeData 回调保活修复 {token}"
    # 旧的阻塞式同步写入必须彻底移除
    assert "await renderer.write(KeepAlive.buffer);" not in src
    assert "BUFFER_SECONDS * 1000 - 200" not in src
    # 保活巡检：回调停摆判定 + 自动重建
    for token in ("writeData 回调停摆", "KeepAlive.writeFailures += 1;", "await KeepAlive.rebuildAudio('writeData 回调停摆');",
                  "保活巡检 state="):
        assert token in src, f"KeepAlive.ets 缺少回调停摆巡检 {token}"
    # isAlive 必须把「回调长时间未触发」判为失效
    is_alive = src[src.index("static isAlive(): boolean"):src.index("static async ensure(")]
    assert "KeepAlive.lastWriteAt > 0" in is_alive and "WRITE_STALL_MS" in is_alive


def test_keepalive_registers_continuous_task_listeners_and_receipt_logs():
    src = _text(ETS / "service" / "KeepAlive.ets")
    for token in (
        "backgroundTaskManager.on('continuousTaskCancel'",
        "backgroundTaskManager.on('continuousTaskSuspend'",
        "private static bindTaskListeners(): void",
        "private static handleTaskLost(reason: string): void",
        "长时任务被取消 id=%{public}d reason=%{public}d",
        "长时任务被挂起 id=%{public}d state=%{public}s reason=%{public}d",
        "长时任务丢失（%{public}s），触发保活重建",
    ):
        assert token in src, f"KeepAlive.ets 缺少长时任务监听 {token}"
    # 保活回执日志：申请成功/失败（含错误码）与 AVSession PLAY 激活
    for token in (
        "长时任务申请成功 modes=%{public}s notificationId=%{public}d",
        "长时任务申请失败 modes=%{public}s code=%{public}d detail=%{public}s",
        "AVSession PLAY 激活成功 sessionTag=sfa_keepalive",
        "AVSession 元数据与 PLAY 状态已更新 label=%{public}s",
        "static receipt(): string",
    ):
        assert token in src, f"KeepAlive.ets 缺少保活回执日志 {token}"
    # 四件套基线仍在
    for token in ("STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS", "avSession.createAVSession",
                  "BG_MODE_AUDIO: string = 'audioPlayback'", "BG_MODE_LOCATION: string = 'location'",
                  "setAVPlaybackState", "session.activate()"):
        assert token in src, f"KeepAlive 基线被破坏：缺少 {token}"
    assert "setSilentModeAndMixWithOthers" not in src


def test_version_0_2_16_and_zero_regression_baselines():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000017
    assert app["app"]["versionName"] >= "0.2.16"
    assert app["app"]["icon"] == "$media:app_icon"
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge
    # 全部 ic_*.svg 纯 fill、stroke=0（含新增 ic_theme_auto.svg）
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 18, f"ic_*.svg 数量不应少于 18，实际 {len(svgs)}"
    for path in svgs:
        content = _text(path)
        assert "fill=" in content, f"{path.name} 缺少 fill"
        assert "stroke=" not in content, f"{path.name} 出现 stroke"
    auto_svg = _text(MEDIA / "ic_theme_auto.svg")
    assert "fill=" in auto_svg and "stroke=" not in auto_svg
    assert (ETS / "service" / "AppLifecycle.ets").is_file()
    assert (ETS / "service" / "TunnelWatchdog.ets").is_file()


# ================================================================ 2) App 三态主题 + 共享状态
def test_theme_store_three_state_cycle_and_auto_hours():
    src = _text(ETS / "common" / "Theme.ets")
    for token in (
        "export type ThemePref = 'orbital' | 'daylight' | 'auto';",
        "export const AUTO_DAY_START_HOUR: number = 6;",
        "export const AUTO_DAY_END_HOUR: number = 19;",
        "static prefName(): ThemePref",
        "static autoThemeForHour(hour: number): ThemeName",
        "static refreshAuto(): boolean",
        "const pref: ThemePref = name === 'daylight' ? 'daylight' : (name === 'auto' ? 'auto' : 'orbital');",
        "ThemeStore.current = ThemeStore.autoThemeForHour(new Date().getHours());",
        "return (h >= AUTO_DAY_START_HOUR && h < AUTO_DAY_END_HOUR) ? 'daylight' : 'orbital';",
    ):
        assert token in src, f"Theme.ets 缺少三态主题 {token}"


def test_index_three_state_toggle_auto_tick_and_web_sync():
    src = _text(ETS / "pages" / "Index.ets")
    for token in (
        "@State private themePref: string = 'orbital';",
        "private autoThemeTimer: number = -1;",
        "private startAutoThemeTick(): void",
        "}, 60000);",
        "if (ThemeStore.refreshAuto()) {",
        "const pref: string = ThemeStore.prefName();",
        "next = 'orbital';",
        "next = 'auto';",
        "await SettingsStore.put('theme', this.themePref);",
        "await this.stateApi.patchUserTheme(this.themePref);",
        "themePref: this.themePref,",
        "this.themePref = ThemeStore.prefName();",
    ):
        assert token in src, f"Index.ets 缺少三态主题/同步 {token}"
    api = _text(ETS / "service" / "ApiClient.ets")
    assert "async patchUserTheme(theme: string): Promise<void>" in api
    assert "{ theme: theme, source: 'app' }" in api


def test_connect_tab_theme_glyph_three_states():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for token in (
        "@Prop themePref: string;",
        "private themeGlyphKind(): string",
        "if (this.themePref === 'auto') {",
        "return 'auto';",
        "kind: this.themeGlyphKind(),",
        "private themeGlyphTip(): string",
        "当前自动切换（随日夜自适应），点击切换到鸿蒙晴昼",
    ):
        assert token in src, f"ConnectTab.ets 缺少三态主题图标 {token}"
    icons = _text(ETS / "view" / "Icons.ets")
    assert "if (this.kind === 'auto')" in icons and "$r('app.media.ic_theme_auto')" in icons


def test_app_state_shared_source_and_farm_tab_no_flicker():
    state = _text(ETS / "service" / "AppState.ets")
    for token in (
        "export const KEY_TUNNEL_ONLINE: string = 'sfa_tunnel_online';",
        "export const KEY_TASK_RUNNING: string = 'sfa_task_running';",
        "export const KEY_DESIRED_RUNNING: string = 'sfa_desired_running';",
        "export const KEY_RESUME_WAITING: string = 'sfa_resume_waiting';",
        "export const KEY_METRICS_REV: string = 'sfa_metrics_rev';",
        "static publishMetrics(metrics: Metrics): void",
        "static optimisticRunning(running: boolean): void",
        "static ensureDefaults(): void",
    ):
        assert token in state, f"AppState.ets 缺少共享状态字段 {token}"
    farm = _text(ETS / "view" / "FarmTab.ets")
    # Gate 24：种植 Tab 轻量化后仍以 AppState 共享快照为唯一真相源（@StorageProp + 乐观更新防抖锁）
    for token in (
        "@StorageProp(KEY_TUNNEL_ONLINE) private sharedTunnelOnline: boolean = false;",
        "@StorageProp(KEY_TASK_RUNNING) @Watch('onSharedRunningChanged') private sharedTaskRunning: boolean = false;",
        "@StorageProp(KEY_METRICS_REV) @Watch('onMetricsChanged') private metricsRev: number = 0;",
        "private tunnelOnline(): boolean",
        "private toggleLockUntil: number = 0;",
        "this.toggleLockUntil = Date.now() + 4000;",
        "AppState.optimisticRunning(wantRun);",
        "if (Date.now() >= this.toggleLockUntil) {",
        "AppState.publishMetrics(m);",
        "this.running = this.sharedTaskRunning;",
        "AppState.latestMetrics()",
    ):
        assert token in farm, f"FarmTab.ets 缺少共享状态绑定 {token}"
    connect = _text(ETS / "view" / "ConnectTab.ets")
    assert "AppState.publishMetrics(m);" in connect
    index = _text(ETS / "pages" / "Index.ets")
    assert "private async pollSharedState(): Promise<void>" in index
    assert "AppState.publishMetrics(metrics);" in index


# ================================================================ 3) Web 邮件通知订阅
def test_user_settings_notify_defaults_and_validation(client, helpers):
    token = _register(client, helpers, "g12b-notify@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    body = client.get("/api/v1/settings/user", headers=headers).json()
    assert body["ok"] is True
    settings = body["settings"]
    for key in ("notify_task_report", "notify_tunnel_offline",
                "notify_tunnel_online", "notify_task_error"):
        assert settings[key] is False, f"通知开关 {key} 默认必须关闭"
    assert "smtp_ready" in body
    # PATCH 保存四个开关
    patched = client.patch("/api/v1/settings/user", headers=headers,
                           json={"notify_task_report": True, "notify_task_error": True}).json()
    assert patched["ok"] is True
    assert patched["settings"]["notify_task_report"] is True
    assert patched["settings"]["notify_task_error"] is True
    assert patched["settings"]["notify_tunnel_offline"] is False
    # 落库校验
    uid = helpers.user_id("g12b-notify@example.com")
    stored = user_settings.get(uid)["settings"]
    assert stored["notify_task_report"] is True
    assert stored["notify_task_error"] is True
    assert stored["notify_tunnel_offline"] is False
    assert stored["notify_tunnel_online"] is False


def test_notifier_async_delivery_and_cooldown(env, monkeypatch):
    from sfa_web import config

    config.configure()
    db.init()
    # 建一个用户
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g12b-async@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g12b-async@example.com",))["id"])
    user_settings.patch(uid, {"notify_task_report": True, "notify_tunnel_offline": True,
                              "notify_tunnel_online": True, "notify_task_error": True})
    notifier.reset()
    sent: list[dict] = []

    def fake_send(email, subject, body, html=""):
        sent.append({"email": email, "subject": subject, "body": body, "html": html})

    monkeypatch.setattr(notifier.mailer, "send", fake_send)
    monkeypatch.setattr(notifier, "smtp_ready", lambda: True)
    # 任务完成报告：异步派发 + 含作物/收获/播种/订单/耗时/下次唤醒
    assert notifier.notify_task_report(uid, crop="白色初心蕊", harvested=12, planted=12,
                                       orders_submitted=3, duration_seconds=185,
                                       next_wake_at=int(time.time()) + 900) is True
    for _ in range(50):
        if sent:
            break
        time.sleep(0.02)
    assert len(sent) == 1, "异步发送未触发"
    mail = sent[0]
    assert mail["email"] == "g12b-async@example.com"
    assert "本轮种植执行报告" in mail["subject"]
    for token in ("白色初心蕊", "12", "3", "3 分钟", "下次唤醒"):
        assert token in mail["body"], f"任务报告缺少 {token}"
    assert "<!DOCTYPE html>" in mail["html"] and "本轮种植执行报告" in mail["html"]
    # 冷却防刷屏：同一类型立即再发必须被拦
    assert notifier.notify_task_report(uid, crop="白色初心蕊", harvested=1, planted=1) is False
    # 不同用户/不同 kind 不受影响
    assert notifier.notify_task_error(uid, error="boom", backoff_seconds=180,
                                      consecutive_failures=3) is True
    for _ in range(50):
        if len(sent) >= 2:
            break
        time.sleep(0.02)
    assert len(sent) == 2 and "种植任务异常告警" in sent[1]["subject"]


def test_notifier_tunnel_offline_threshold_and_recovery_edge(env, monkeypatch):
    from sfa_web import config

    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g12b-tunnel@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g12b-tunnel@example.com",))["id"])
    user_settings.patch(uid, {"notify_tunnel_offline": True, "notify_tunnel_online": True})
    notifier.reset()
    calls: list[tuple[str, int]] = []

    monkeypatch.setattr(notifier, "notify_tunnel_offline",
                        lambda user_id, offline_seconds=0: calls.append(("offline", offline_seconds)) or True)
    monkeypatch.setattr(notifier, "notify_tunnel_online",
                        lambda user_id, offline_seconds=0: calls.append(("online", offline_seconds)) or True)
    # 首次离线：未达 120 秒阈值不告警
    notifier.observe_tunnel_state(uid, False, now=1000.0)
    notifier.observe_tunnel_state(uid, False, now=1060.0)
    assert calls == [], "离线未满 2 分钟不应告警"
    # 持续离线 ≥ 120 秒 → 告警
    notifier.observe_tunnel_state(uid, False, now=1130.0)
    assert calls and calls[0][0] == "offline" and calls[0][1] >= 120
    # 恢复上线 → 边沿通知
    notifier.observe_tunnel_state(uid, True, now=1200.0)
    assert calls[-1][0] == "online" and calls[-1][1] >= 200
    # 在线态持续不重复发恢复通知
    before = len(calls)
    notifier.observe_tunnel_state(uid, True, now=1300.0)
    assert len(calls) == before


def test_notify_card_in_settings_and_smtp_hint(client, helpers):
    _register(client, helpers, "g12b-card@example.com")
    html = client.get("/app/settings").text
    assert 'id="notifyCard"' in html
    for control in ('id="u-notify-task-report"', 'id="u-notify-tunnel-offline"',
                    'id="u-notify-tunnel-online"', 'id="u-notify-task-error"'):
        assert control in html, f"设置页缺少邮件通知开关 {control}"
    assert "邮件通知" in html and "任务完成报告" in html and "隧道离线告警" in html
    assert "隧道恢复上线" in html and "任务异常告警" in html
    assert 'id="notifySmtpHint"' in html and "管理员未配置 SMTP" in html
    # 默认全部关闭（未勾选）
    for control in ('id="u-notify-task-report"', 'id="u-notify-tunnel-offline"',
                    'id="u-notify-tunnel-online"', 'id="u-notify-task-error"'):
        idx = html.index(control)
        seg = html[idx:idx + 120]
        assert "checked" not in seg, f"通知开关 {control} 不应默认勾选"
    js = _static("settings.js")
    for token in ("u-notify-task-report", "u-notify-tunnel-offline", "u-notify-tunnel-online",
                  "u-notify-task-error", "notify_task_report", "notify_tunnel_offline",
                  "notify_tunnel_online", "notify_task_error", "notifySmtpHint", "d.smtp_ready"):
        assert token in js, f"settings.js 缺少邮件通知逻辑 {token}"


# ================================================================ 4) Web 状态/种植页对齐
def test_status_bottom_buttons_equal_height_and_aligned(client, helpers):
    _register(client, helpers, "g12b-status@example.com", bind=True)
    html = client.get("/app/status").text
    assert 'id="btnPushUpgrade"' in html and 'id="btnUnbind"' in html
    assert 'class="release-row"' in html and 'class="reconnect-form"' in html
    css = _static("app.css")
    block = css[css.index(".status-bottom > .panel > .panel-body {"):]
    block = block[:block.index("}")]
    assert "display: flex;" in block and "flex-direction: column;" in block
    assert "justify-content: space-between;" in block
    # 两个按钮统一 40px 高度并齐底
    btn = css[css.index(".status-bottom .release-btn,"):]
    btn = btn[:btn.index("}")]
    assert ".status-bottom .reconnect-form .btn" in btn
    assert "height: 40px;" in btn and "min-height: 40px;" in btn
    assert "width: 100%;" in btn
    # margin-top:auto 把两组按钮推到同一底边
    auto = css[css.index(".status-bottom > .panel > .panel-body > .release-row,"):]
    auto = auto[:auto.index("}")]
    assert "margin-top: auto;" in auto


def test_farm_status_bar_external_and_no_count_orders(client, helpers):
    _register(client, helpers, "g12b-farm@example.com", bind=True)
    html = client.get("/app/farm").text
    bar = html[html.index('id="farmActionBar"'):]
    bar = bar[:bar.index("</section>")]
    # 主控卡只留单行：自动种植 + 状态徽标 + 开始/停止按钮
    assert 'class="action-heading">自动种植' in bar
    assert 'id="task-badge"' in bar and 'id="btn-toggle"' in bar
    assert 'id="live"' not in bar, "倒计时状态条必须在主控卡外部"
    # 状态条位于主控卡正下方，独立通栏轻提示条
    after = html[html.index("</section>", html.index('id="farmActionBar"')):]
    assert 'class="farm-status-bar"' in after and 'id="live"' in after
    # 删除「清点订单」按钮与占位胶囊
    assert 'id="btn-count-orders"' not in html and "清点订单" not in html
    assert "订单数量尚未清点" not in html
    # Gate 21I：顶栏冗余订单计数徽章已移除，摘要改由订单槽位卡片单行展示
    assert 'id="order-state"' not in html and 'id="orderTwinBadge"' not in html
    js = _static("farm.js")
    assert "countOrders" not in js and "btn-count-orders" not in js
    assert "function paintOrderState(metrics)" in js and "订单总数" in js
    css = _static("app.css")
    assert ".farm-status-bar {" in css and ".farm-status-bar.warn" in css
