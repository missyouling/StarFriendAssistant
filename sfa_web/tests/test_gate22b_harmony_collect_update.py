"""Gate 24 → 24B 演进回归：App 4 Tab + 自动建连 + ⏻ 控种植 + 种植 Tab 简化控制区。

历史：Gate 22A-fix / v0.2.27 曾将底栏扩为 5 Tab 并挂载原生好友采集工作台 CollectTab；
Gate 24 / v0.2.30 起精简为 4 Tab（连接/种植/聊天/日志），采集工作台统一移交 Web 端；
Gate 24B / v0.2.31 起进一步体验精修：
  1. 连接 Tab 瘦身：移除「已连接/断开连接」主控大卡片与任务横幅；隧道随 App 启动自动建立；
     右上角 ⏻ 改绑自动种植启停总开关（4 态色联动 + 防连点 + 轻提示），与 Web/种植 Tab 实时同步；
  2. 底栏「种植」图标替换为 SF Symbols 线性嫩芽（ic_sprout.svg）；
  3. 种植 Tab 下放 Web 简化控制：策略 4 模式切换 + 单作物已解锁花种选择 + 订单自动提交开关
     + 自动好友采集开关与只读摘要；动态文案全部内联直写（严禁按值 @Builder）。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
MEDIA = HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media"
DOCS = ROOT / "docs" / "manual"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_gate24b_harmony_version_manifest_and_auto_connect():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    assert app["bundleName"] == "com.mozuiapp.sfa"
    assert app["versionName"] == "0.2.31"
    assert app["versionCode"] == 1000032
    for name in ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets",
                 "NetworkWatcher.ets", "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets"):
        src = _text(ETS / "service" / name)
        assert "CollectTab" not in src and "collect/status" not in src, f"{name} 不应耦合采集页"
    wd = _text(ETS / "service" / "TunnelWatchdog.ets")
    # Gate 24B：隧道随 App 启动自动建立（已绑定即恒开），不再依赖用户手动开启
    block = wd[wd.index("static async ensureStarted(): Promise<void>"):wd.index("static async startDesired")]
    assert "TunnelWatchdog.desiredOn = true;" in block
    assert "SettingsStore.put(DESIRED_TUNNEL_KEY, true)" in block
    assert "await Credential.paired()" in block
    assert "await TunnelWatchdog.startTunnelCore();" in block
    assert "export const BACKOFF_STEPS: number[] = [3, 6, 12, 30, 60];" in wd


def test_gate24b_four_tabs_and_sprout_icon():
    src = _text(ETS / "pages" / "Index.ets")
    for line in ("this.TabItem(this.TAB_CONNECT, 'link', '连接')",
                 "this.TabItem(this.TAB_FARM, 'sprout', '种植')",
                 "this.TabItem(this.TAB_CHAT, 'chat', '聊天')",
                 "this.TabItem(this.TAB_LOGS, 'logs', '日志')"):
        assert line in src, f"底部导航缺少 {line}"
    assert "this.TabItem(this.TAB_FARM, 'play', '种植')" not in src
    assert "private readonly TAB_CONNECT: number = 0;" in src
    assert "private readonly TAB_FARM: number = 1;" in src
    assert "private readonly TAB_CHAT: number = 2;" in src
    assert "private readonly TAB_LOGS: number = 3;" in src
    assert "'collect'" not in src and "CollectTab" not in src
    assert "if (index === this.TAB_CHAT && this.chatUnread > 0)" in src
    # 底栏嫩芽图标：SF 线性填充路径（无 stroke，fillColor 可着色）
    icons = _text(ETS / "view" / "Icons.ets")
    assert "if (this.kind === 'sprout')" in icons
    sprout = _text(MEDIA / "ic_sprout.svg")
    assert "fill=" in sprout and "stroke=" not in sprout
    assert "viewBox=\"0 0 24 24\"" in sprout
    # 采集工作台仍保持移除（Gate 24B 仅恢复「自动好友采集」开关接口）
    assert not (ETS / "view" / "CollectTab.ets").exists()
    api = _text(ETS / "service" / "ApiClient.ets")
    for gone in ("/api/v1/collect/status", "/api/v1/collect/start",
                 "/api/v1/collect/stop", "/api/v1/collect/logs"):
        assert gone not in api
    assert "/api/v1/collect/config" in api
    models = _text(ETS / "model" / "Models.ets")
    for gone in ("export class CollectConfig", "export class CollectQuota",
                 "export class CollectStatusResponse", "export class CollectLogsResponse"):
        assert gone not in models, f"Models 仍保留采集工作台模型 {gone}"


def test_gate24b_connect_tab_slim_auto_connect_and_power_plant_switch():
    conn = _text(ETS / "view" / "ConnectTab.ets")
    # 1) 移除四态主控卡、任务状态横幅、手动隧道启停入口
    for gone in ("CTRL_IDLE", "CTRL_CONNECTING", "CTRL_CONNECTED", "CTRL_ERROR",
                 "立即连接", "断开连接", "立即重试", "连接中…",
                 "onCtrlDisconnect", "attemptConnect", "stopTunnel", "onPowerTap",
                 "taskStrip", "将会断开隧道与服务端的连接，确认断开吗？"):
        assert gone not in conn, f"ConnectTab 仍残留旧主控/横幅/手动隧道入口 {gone}"
    # 2) 状态卡直接从「连接正常（保活）」起
    assert "if (this.healthy()) {" in conn and "连接正常" in conn
    # 3) ⏻ 改绑自动种植启停总开关：4 态色联动 + 防连点 + 共享状态 + 轻提示
    for token in ("kind: 'power'", "onPlantPowerTap", "private async onPlantPowerTap(): Promise<void>",
                  "@StorageProp(KEY_TASK_RUNNING) @Watch('onSharedRunningChanged')",
                  "private plantBusy: boolean = false;", "private plantError: string = '';",
                  "this.plantBusy = true;", "AppState.optimisticRunning(wantRun);",
                  "await this.api.startTask();", "await this.api.stopTask();",
                  "promptAction.showToast", "已启动自动种植", "已停止自动种植",
                  "Color2.ok", "Color2.accent", "Color2.danger", "Color2.labelSecondary",
                  "plantIconColor()", "plantIconBg()", "plantIconTip()"):
        assert token in conn, f"ConnectTab 缺少 Gate 24B ⏻ 种植开关要素 {token}"
    assert "enabled(!this.plantBusy)" in conn or ".enabled(!this.plantBusy)" in conn
    # 自动建连链路仍完整：绑定成功后自动 startTunnel；启动前自愈隧道参数
    assert "await this.startTunnel();" in conn
    assert "if (await TunnelWatchdog.healTunnelParams()) {" in conn
    assert "TunnelWatchdog.onDetectedRevoke(code);" in conn
    # 任务状态倒计时已从连接页移除，节电定时器仅保留监测与轮询
    assert "startCountdown" not in conn
    assert "startMonitor()" in conn and "startCf()" in conn


def test_gate24b_farm_tab_controls_and_inline_reactive_rows():
    farm = _text(ETS / "view" / "FarmTab.ets")
    # 轻量概览与引导（保留）
    for token in ("核心状态概览", "开始种植", "停止种植", "生效策略", "循环作物", "下次唤醒",
                  "今日收获 / 播种", "花园订单", "/app/farm · /app/collect",
                  "请先在「连接」页启动隧道，在线后才能开始种植"):
        assert token in farm, f"FarmTab 缺少 {token}"
    # 1) 简化控制区：策略 4 模式 + 单作物已解锁花种 + 订单自动提交 + 好友采集开关/摘要
    for token in ("STRATEGY_OPTIONS", "new StrategyOption('fast_leveling', '极速冲级')",
                  "new StrategyOption('day_night', '昼夜分时')",
                  "new StrategyOption('long_cycle', '长效省电')",
                  "new StrategyOption('single_crop', '单作物循环')",
                  "this.api.updatePolicyMode(mode)", "this.selectStrategy(opt.mode)",
                  "this.api.patchFarmFields(patch)", "patch.order_auto_submit = next",
                  "patch.crop = choice.name", "patch.minutes = Math.max(1, Math.round(choice.minutes))",
                  "this.api.patchCollectEnabled(next)",
                  "ForEach(this.cropChoices, (item: CropChoice) =>",
                  "if (item.unlocked) {", "loadCropChoices",
                  "private collectSummaryText(): string", "今日配额",
                  "collect_quota_used", "collect_window", "order_auto_submit",
                  "'自动提交花园订单'", "'自动好友采集'"):
        assert token in farm, f"FarmTab 缺少 Gate 24B 简化控制要素 {token}"
    # 2) 动态内容全部内联直写（禁止按值参数 @Builder）
    assert "@Builder" not in farm
    assert "InfoRow(" not in farm
    for inline in ("Text(this.strategyText())", "Text(this.cropText())",
                   "Text(this.orderSummaryText())", "Text(this.collectSummaryText())",
                   "Number(this.metrics.today_harvested || 0) + ' 朵 · '",
                   "Text(this.running ? '运行中' : '已停止')",
                   "Text(this.metrics.resume_waiting"):
        assert inline in farm, f"FarmTab 状态未内联直写 {inline}"
    # 3) 边界清晰：不把重型模块塞回手机端
    for gone in ("click_interval_ms", "order_scroll_speed", "seedbar_scroll_speed",
                 "pollEvents(", "events/poll", "moduleConfigFull(", "slow_mode",
                 "TextInput(", "DEFAULT_CROP_MINUTES"):
        assert gone not in farm, f"FarmTab 不应再包含重型模块 {gone}"
    # 4) 共享快照 + 乐观更新防抖锁（切页/双端不闪跳）
    for token in ("@StorageProp(KEY_METRICS_REV) @Watch('onMetricsChanged') private metricsRev: number = 0;",
                  "@StorageProp(KEY_TUNNEL_ONLINE) private sharedTunnelOnline: boolean = false;",
                  "@StorageProp(KEY_TASK_RUNNING) @Watch('onSharedRunningChanged') private sharedTaskRunning: boolean = false;",
                  "AppState.optimisticRunning(wantRun);", "AppState.publishMetrics(m);",
                  "AppState.latestMetrics()", ".enabled(!this.busy && (this.running || this.tunnelOnline()))"):
        assert token in farm, f"FarmTab 缺少共享状态/防抖要素 {token}"
    # 5) 双端接口一致：全部走 Web 同源接口，局部字段合并（不覆盖其他种植参数）
    api = _text(ETS / "service" / "ApiClient.ets")
    for token in ("'/api/v1/twin/policy', http.RequestMethod.PUT", "updatePolicyMode",
                  "'/api/v1/config/farm', http.RequestMethod.PUT", "patchFarmFields",
                  "source: 'app'", "'/api/v1/collect/config', http.RequestMethod.PATCH",
                  "patchCollectEnabled", "choice.unlocked = item.unlocked === true;"):
        assert token in api, f"ApiClient 缺少 Gate 24B 接口 {token}"
    models = _text(ETS / "model" / "Models.ets")
    for token in ("farm_policy_mode: string = '';", "order_auto_submit: boolean = false;",
                  "collect_enabled: boolean = false;", "collect_window: string = '';",
                  "collect_quota_used: number = 0;", "collect_quota_cap: number = 0;",
                  "export class FarmPatchOptions", "crop_code: string = '';",
                  "unlocked: boolean = false;"):
        assert token in models, f"Models 缺少 Gate 24B 字段 {token}"


def test_gate24b_docs_synced():
    readme = _text(DOCS / "README.md")
    assert "Gate 24B" in readme and "v0.2.31" in readme and "1000032" in readme
    assert "连接 / 种植 / 聊天 / 日志" in readme
    conn_doc = _text(DOCS / "01-连接与保活.md")
    assert "Gate 24B" in conn_doc and "v0.2.31 (1000032)" in conn_doc
    assert "自动建连" in conn_doc and "自动种植启停" in conn_doc
    collect_doc = _text(DOCS / "07-好友采集.md")
    assert "Gate 24B" in collect_doc and "自动好友采集" in collect_doc
    assert "v0.2.28（1000029）" in collect_doc and "v0.2.27 已撤回" in collect_doc
