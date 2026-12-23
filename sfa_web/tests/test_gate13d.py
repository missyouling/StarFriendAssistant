"""Gate 13D：鸿蒙端 v0.2.19 (1000020) 同步 + 仓库 Apple 设计规范落盘。

覆盖：
  1. 设计规范文档 docs/DESIGN_SYSTEM.md 固化 Gate 14F Token / 字体红线 / 980px 胶囊按钮 /
     输入框 / 分段控件 / 侧栏 / 图表变量 / 强制复用声明；
  2. 版本号 0.2.19 / 1000020（包名、签名与权限配置不变）；
  3. 鸿蒙端 Apple 调色板（浅 #F5F5F7/#FFFFFF/#1D1D1F/#424245/#6E6E73/#0071E3；深 #0B0B0D/#1D1D1F/
     #2C2C2E/#F5F5F7/#2997FF），启动窗底色同步 #0B0B0D；
  4. 服务状态页：5 卡片（在线时长 / 隧道流量 / CPU / 节点网络 / 系统负载）+ 系统负载与四网趋势
     交互图表（时间窗分段 / 触摸浮层 / 骨架占位 / 未启用 CF 降级）；
  5. 维护态与封禁态适配：503 maintenance / 403 BANNED 识别（ApiGuard）、门禁卡片、停止轮询防风暴；
  6. 设置页同步 Web 最新偏好：notify_maintenance（系统维护通知）+ show_onboarding_nav
     （Web 侧边栏显示连接向导），后端接口字段 100% 对齐（含设备 Bearer 读写）；
  7. 保活与隧道核心文件（KeepAlive / TunnelWatchdog / TunnelBridge）与冻结目录结构守卫。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from sfa_web import maintenance, user_settings

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


# ================================================================ 1) 设计规范文档落盘
def test_design_system_doc_is_authoritative():
    doc = _text(ROOT / "docs" / "DESIGN_SYSTEM.md")
    for token in (
        "#F5F5F7", "#FFFFFF", "#1D1D1F", "#424245", "#6E6E73", "#0071E3", "#0077ED", "#0066CC",
        "#0B0B0D", "#1D1D1F", "#2C2C2E", "#F5F5F7", "#2997FF",
        "--font-sans", "--font-mono", "ClearType", "-webkit-font-smoothing",
        "tabular-nums", "980px", "10px", "focus-visible",
        "theme.css", "app.css", "auth.css",
        "--chart-grid", "--chart-axis",
        "禁止硬编码", "必须复用",
    ):
        assert token in doc, f"DESIGN_SYSTEM.md 缺少关键规范 {token}"
    # 声明强制指引：后续页面必须复用既有 Token / 组件类
    assert "后续所有 Web 端新增或改造页面" in doc
    assert "禁止" in doc and "灰蓝" in doc


# ================================================================ 2) 版本号
def test_harmony_version_0_2_18():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    assert app["bundleName"] == "com.mozuiapp.sfa"
    # Gate 14I：升版 v0.2.21 (1000022)
    assert app["versionName"] == "0.2.23"
    assert app["versionCode"] == 1000024
    assert app["icon"] == "$media:app_icon"
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest


# ================================================================ 3) Apple 调色板与启动窗
def test_harmony_theme_aligned_to_apple_tokens():
    theme = _text(ETS / "common" / "Theme.ets")
    # 深色 orbital
    orbital = theme[theme.index("const ORBITAL: Palette"):theme.index("const DAYLIGHT: Palette")]
    for token in ("canvas: '#0B0B0D'", "surface: '#1D1D1F'", "raised: '#2C2C2E'",
                  "label: '#F5F5F7'", "labelSecondary: '#D2D2D7'", "labelTertiary: '#98989D'",
                  "accent: '#2997FF'", "accentFill: '#0071E3'", "ok: '#30D158'",
                  "warn: '#FF9F0A'", "danger: '#FF453A'"):
        assert token in orbital, f"ORBITAL 缺少 {token}"
    # 浅色 daylight
    daylight = theme[theme.index("const DAYLIGHT: Palette"):]
    for token in ("canvas: '#F5F5F7'", "surface: '#FFFFFF'", "label: '#1D1D1F'",
                  "labelSecondary: '#424245'", "labelTertiary: '#6E6E73'",
                  "accent: '#0071E3'", "accentPressed: '#0066CC'", "accentFill: '#0071E3'",
                  "ok: '#248A3D'", "warn: '#B25000'", "danger: '#D70015'",
                  "okSoft: '#EAF7EE'", "dangerSoft: '#FFF0F0'"):
        assert token in daylight, f"DAYLIGHT 缺少 {token}"
    # 旧灰蓝调色板清零
    for legacy in ("#070B18", "#F2F5FA", "#5B8DEF", "#2563EB", "#101828", "#0F172A",
                   "#EEF2F9", "#8E9BB5", "#5C6880"):
        assert legacy not in theme, f"Theme.ets 残留旧色 {legacy}"
    # 启动窗底色与深色画布同色
    colors = json.loads(_text(HARMONY / "entry" / "src" / "main" / "resources" / "base" / "element" / "color.json"))
    start_bg = next(c["value"] for c in colors["color"] if c["name"] == "start_window_background")
    assert start_bg.upper() == "#0B0B0D"
    ability = _text(ETS / "entryability" / "EntryAbility.ets")
    assert "const START_WINDOW_BG: string = '#0B0B0D';" in ability


# ================================================================ 4) 服务状态页：5 卡片 + 交互图表
def test_status_page_five_cards_and_interactive_charts():
    src = _text(ETS / "view" / "ConnectTab.ets")
    # 5 张对齐 Web 的核心卡片
    for label in ("Text('在线时长')", "Text('隧道流量')", "Text('CPU 占用')", "Text('节点网络')",
                  "Text('系统负载')"):
        assert label in src, f"ConnectTab 缺少 5 卡片 {label}"
    # Gate 15B：卡片副文精简（累计 时长 / 流量、内存 GB|MB、5分·15分负载、累计 ↓·↑）
    for sub in ("Text('累计 ' + this.totalDurationText())",
                "Text('累计 ' + this.bytesText(this.totalDownBytes))",
                "Text('内存 ' + this.memUsedText())",
                "'5分 ' + this.cfLoadText5() + ' · 15分 ' + this.cfLoadText15()",
                "return '累计 ↓ ' + this.bytesText(rx) + ' · ↑ ' + this.bytesText(tx);",
                "电信 / 联通 / 移动 / BGP"):
        assert sub in src, f"ConnectTab 缺少卡片副文 {sub}"
    # Bento 布局：2×2 等高（88vp）+ 节点网络通栏宽卡（84vp）+ 单行省略护栏
    assert src.count(".height(88)") == 4 and ".height(84)" in src
    assert ".maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)" in src
    # 交互图表：两条 Canvas + 时间窗分段 + 触摸浮层
    assert "Canvas(this.chartCtx)" in src and "Canvas(this.pingCtx)" in src
    assert "private drawLoadChart(): void" in src and "private drawPingChart(): void" in src
    for chip in ("10分", "30分", "1小时", "6小时", "24小时"):
        assert chip in src, f"时间窗缺少 {chip}"
    assert "new CfHourChip('0.167'" in src and "selectCfHours(item.value)" in src
    assert ".onTouch((event: TouchEvent) => { this.onLoadTouch(event); })" in src
    assert ".onTouch((event: TouchEvent) => { this.onPingTouch(event); })" in src
    assert "private onLoadTouch(event: TouchEvent): void" in src
    assert "private pickIndex(x: number, totalWidth: number): number" in src
    assert "this.cfLoadActive >= 0" in src and "this.cfPingActive >= 0" in src
    # 骨架占位（等高 156）+ 未启用 CF 降级提示
    assert "if (!this.cfLoaded) {" in src and ".height(156)" in src
    assert "未启用 CF 监控" in src
    # 每 30 秒拉取 CF 监控（不制造请求风暴），切后台停止
    assert "private startCf(): void" in src and "}, 30000);" in src
    assert "this.refreshCf()" in src and "private stopCf(): void" in src
    assert "this.startCf();" in src and "this.stopCf();" in src
    assert "await this.api.cfMonitor(this.cfHours)" in src
    # 旧 CPU 图表绘制已由负载/四网图表取代，但保留既有回归必检标记
    for token in ("Canvas(this.chartCtx)", "snap.downBytes", "sessionDurationText()",
                  "totalDurationText()", "server_cpu_pct", "server_mem_used_mb",
                  "server_metrics_history", "reportDelta()", "linkPing("):
        assert token in src, f"监测面板回归缺少 {token}"
    assert "Math.random" not in src and "hidebug" not in src and "rateText(" not in src


# ================================================================ 5) 维护态 / 封禁态适配
def test_app_maintenance_and_banned_guard():
    api = _text(ETS / "service" / "ApiClient.ets")
    for token in ("export const ERR_MAINTENANCE: string = 'MAINTENANCE|';",
                  "export const ERR_BANNED: string = 'BANNED|';",
                  "export class ApiGuard {",
                  "static isMaintenance(message: string): boolean",
                  "static isBanned(message: string): boolean",
                  "static isGate(message: string): boolean",
                  "static maintenanceResumeTs(message: string): number",
                  "static maintenanceMessage(message: string): string",
                  "if (response.responseCode === 503) {",
                  "if (response.responseCode === 403 && text.indexOf('BANNED') >= 0) {",
                  "private static parseMaintenance(text: string): string | null"):
        assert token in api, f"ApiClient 缺少维护/封禁识别 {token}"

    state = _text(ETS / "service" / "AppState.ets")
    for token in ("export const KEY_GATE_KIND: string = 'sfa_gate_kind';",
                  "export const GATE_MAINTENANCE: string = 'maintenance';",
                  "export const GATE_BANNED: string = 'banned';",
                  "static setGate(kind: string, message: string, resumeTs: number): boolean",
                  "static clearGate(): boolean"):
        assert token in state, f"AppState 缺少门禁态 {token}"

    index = _text(ETS / "pages" / "Index.ets")
    for token in ("ApiGuard.isMaintenance(text)", "ApiGuard.isBanned(text)",
                  "AppState.setGate(GATE_MAINTENANCE", "AppState.clearGate()",
                  "if (this.gateKind === GATE_MAINTENANCE) {",
                  "this.GateCard('maintenance')",
                  "GateCard(kind: string)",
                  "'系统维护中'", "'预计恢复时间'", "'重新检查'",
                  "private async retryGate(): Promise<void>",
                  "private gateResumeText(): string"):
        assert token in index, f"Index.ets 缺少维护/封禁门禁卡片 {token}"

    connect = _text(ETS / "view" / "ConnectTab.ets")
    for token in ("private onGateHit(): void", "ApiGuard.isGate(text)", "this.stopCf();"):
        assert token in connect, f"ConnectTab 缺少门禁适配 {token}"
    # 维护态不得再弹错误 Toast / 触发熔断
    gate_fn = connect[connect.index("private onGateHit(): void"):][:220]
    assert "showToast" not in gate_fn and "onDetectedRevoke" not in gate_fn
    assert "this.stopPolling();" in gate_fn and "this.stopCf();" in gate_fn

    # 后端 503 响应体字段契约（供 App 解析 resume_ts / message）
    server = _text(ROOT / "sfa_web" / "app.py")
    for token in ('"error": "maintenance"', '"message": snapshot["message"]',
                  '"resume_at": snapshot["resume_at"]', '"resume_ts": snapshot["resume_ts"]',
                  "status_code=503"):
        assert token in server, f"app.py 维护 503 响应体缺少 {token}"


# ================================================================ 6) 设置页同步 Web 最新偏好 + 后端字段对齐
def test_settings_page_syncs_web_prefs():
    page = _text(ETS / "view" / "SettingsPage.ets")
    for token in (
        "@State private notifyMaintenance: boolean = true;",
        "label: '系统维护通知'", "this.saveFlag('notify_maintenance', value)",
        "label: '任务完成报告'", "notify_task_report",
        "label: '隧道离线告警'", "notify_tunnel_offline",
        "label: '隧道恢复上线'", "notify_tunnel_online",
        "label: '任务异常告警'", "notify_task_error",
        "this.GroupLabel('邮件通知')",
        "await this.settingsApi.userSettings()",
        "this.settingsApi.patchNotifyMaintenance(value)",
        "private async loadRemoteSettings(): Promise<void>",
        "private async saveFlag(field: string, value: boolean): Promise<void>",
        "aboutToAppear(): void {",
        "if (!this.smtpReady) {",
    ):
        assert token in page, f"SettingsPage 缺少 {token}"
    # 既有保活 / 调试 / 解绑功能原封不动
    for keep in ("调试地址与端口", "音频长任务保活", "定位长任务保活", "自动重连隧道",
                 "onKeepAliveChange: (audio: boolean, location: boolean)",
                 "Text('解除隧道绑定')", "private confirmUnbind(): void",
                 "AlertDialog.show({", "this.onKeepAliveChange(value, this.keepAliveLocation);",
                 "this.onKeepAliveChange(this.keepAliveAudio, value);"):
        assert keep in page, f"SettingsPage 既有能力被破坏 {keep}"
    assert page.index("调试地址与端口") < page.index("音频长任务保活")
    assert page.index("label: '自动重连隧道'") < page.index("Text('解除隧道绑定')")
    assert "外观主题" not in page
    # Gate 14I：App 设置页移除「界面偏好」分组，且不再提交 Web 侧边栏偏好（不覆盖服务端值）
    assert "界面偏好" not in page
    assert "show_onboarding_nav" not in page and "show_manual_nav" not in page

    api = _text(ETS / "service" / "ApiClient.ets")
    for token in ("async userSettings(): Promise<UserSettingsView>",
                  "async patchNotifyMaintenance(value: boolean): Promise<void>",
                  "async patchNotifyTaskReport(value: boolean): Promise<void>",
                  "async patchNotifyTunnelOffline(value: boolean): Promise<void>",
                  "async patchNotifyTunnelOnline(value: boolean): Promise<void>",
                  "async patchNotifyTaskError(value: boolean): Promise<void>",
                  "async cfMonitor(hours: string): Promise<CfPayload>",
                  "{ notify_maintenance: value, source: 'app' }"):
        assert token in api, f"ApiClient 缺少设置/监控接口 {token}"
    # Gate 14I：App 不再写入 show_onboarding_nav / show_manual_nav（只提交自身管理的字段）
    assert "patchShowOnboardingNav" not in api
    assert "show_onboarding_nav" not in api and "show_manual_nav" not in api

    models = _text(ETS / "model" / "Models.ets")
    for token in ("export class UserSettings {", "notify_maintenance: boolean = true;",
                  "show_onboarding_nav: boolean = true;", "export class CfPayload {",
                  "export class CfSample {", "export function cfSamplesOf("):
        assert token in models, f"Models 缺少 {token}"


def test_backend_settings_and_cf_contract_with_device_bearer(client, helpers):
    """App 专用路径（设备 Bearer）与 Web 端字段 100% 对齐：读写 + CF 监控 + 维护 503 结构。"""
    _register(client, helpers, "g13d-app@example.com")
    token = _register(client, helpers, "g13d-app2@example.com", bind=True)
    uid = helpers.user_id("g13d-app2@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # GET 用户设置：默认仅 notify_maintenance 开启，show_onboarding_nav 默认 true
    body = client.get("/api/v1/settings/user", headers=headers).json()
    assert body["ok"] is True
    settings = body["settings"]
    assert settings["notify_maintenance"] is True
    assert settings["show_onboarding_nav"] is True
    for key in ("notify_task_report", "notify_tunnel_offline", "notify_tunnel_online",
                "notify_task_error"):
        assert settings[key] is False

    # PATCH（App 写法：显式字段 + source=app）与 Web 同一套字段
    for patch, expect in (
        ({"notify_maintenance": False, "source": "app"}, ("notify_maintenance", False)),
        ({"notify_task_report": True, "source": "app"}, ("notify_task_report", True)),
        ({"notify_tunnel_offline": True, "source": "app"}, ("notify_tunnel_offline", True)),
        ({"notify_tunnel_online": True, "source": "app"}, ("notify_tunnel_online", True)),
        ({"notify_task_error": True, "source": "app"}, ("notify_task_error", True)),
        ({"show_onboarding_nav": False, "source": "app"}, ("show_onboarding_nav", False)),
    ):
        res = client.patch("/api/v1/settings/user", headers=headers, json=patch)
        assert res.status_code == 200, res.text
        assert res.json()["settings"][expect[0]] is expect[1]
        assert user_settings.get(uid)["settings"][expect[0]] is expect[1]
    # Web 端读取同一份（双向同步）
    web_view = client.get("/api/v1/settings/user", headers=headers).json()["settings"]
    assert web_view["show_onboarding_nav"] is False and web_view["notify_task_error"] is True

    # CF 监控只读代理：设备 Bearer 可访问；未启用返回 enabled=false
    cf = client.get("/api/monitor/cf?hours=0.167", headers=headers)
    assert cf.status_code == 200
    assert cf.json().get("enabled") in (True, False)
    # 维护状态下：设备 API 返回 503 维护体（App 据此展示维护卡片）
    maintenance.enable(0, resume_at="", message="系统维护测试", notify=False)
    try:
        blocked = client.get("/api/v1/settings/user", headers=headers)
        assert blocked.status_code == 503
        payload = blocked.json()
        assert payload["error"] == "maintenance" and payload["message"] == "系统维护测试"
        assert "resume_ts" in payload and "resume_at" in payload
        cf_blocked = client.get("/api/monitor/cf", headers=headers)
        assert cf_blocked.status_code == 503 and cf_blocked.json()["error"] == "maintenance"
    finally:
        maintenance.disable(0, notify=False)


# ================================================================ 7) 冻结红线：核心文件未被触碰
def test_frozen_core_files_untouched():
    keep = _text(ETS / "service" / "KeepAlive.ets")
    for token in ("static async ensure(", "private static async rebuildAudio(reason: string",
                  "static rebuildAllowed(): boolean", "WRITE_STALL_MS", "REBUILD_COOLDOWN_MS"):
        assert token in keep, f"KeepAlive 核心逻辑缺失 {token}"
    watchdog = _text(ETS / "service" / "TunnelWatchdog.ets")
    for token in ("static async ensureKeepAlive", "KeepAlive.current()", "static authRevokeCode("):
        assert token in watchdog, f"TunnelWatchdog 核心逻辑缺失 {token}"
    bridge = _text(ETS / "service" / "TunnelBridge.ets")
    for token in ("static start(", "static stop(", "parsed.down_bytes"):
        assert token in bridge, f"TunnelBridge 核心逻辑缺失 {token}"
    # Gate 13D 未在冻结文件里新增维护相关分支（维护适配全部在 UI/状态层完成）
    for frozen in ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets"):
        src = _text(ETS / "service" / frozen)
        assert "maintenance" not in src.lower(), f"{frozen} 不应承载维护逻辑"
    # 冻结目录仍存在且未被改动结构
    assert (ROOT / "sfa_web" / "adapter").is_dir()
    assert (ROOT / "sfa_web" / "farm_core").is_dir()
    # 手册记录了 v0.2.19 变更
    manual = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    assert "v0.2.19" in manual or "0.2.19" in manual


# ================================================================ 8) 样式与静态守卫
def test_design_static_guards():
    # 认证页 / 维护页主按钮仍为 Apple 蓝胶囊（Gate 14F 红线不回退）
    auth = _static("auth.css")
    assert "background: #0071E3" in auth and "border-radius: 980px" in auth
    # 鸿蒙端不引入任何外部 CDN / 远程字体
    for rel in ("view/ConnectTab.ets", "view/SettingsPage.ets", "pages/Index.ets",
                "common/Theme.ets"):
        src = _text(ETS / rel)
        assert not re.search(r"https?://(?!127\.0\.0\.1)", src), f"{rel} 不应包含外链资源"
    # ApiClient 仅保留既有的默认服务地址常量，不引入任何第三方外链
    api = _text(ETS / "service" / "ApiClient.ets")
    assert api.count("https://") == 1 and "DEFAULT_BASE" in api
