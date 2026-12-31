"""Gate 6B：鸿蒙 App 音频混音保活 + Tab 导航 + 连接/种植页对齐截图标注的静态校验。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
MEDIA = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 音频 + 定位双模式保活
def test_keepalive_audio_and_location_modes():
    src = _text(ETS / "service" / "KeepAlive.ets")
    # Gate 8G：STREAM_USAGE_GAME + AudioSession 并发混音（不抢焦点、不打断视频/音乐）
    assert "STREAM_USAGE_GAME" in src
    assert "CONCURRENCY_MIX_WITH_OTHERS" in src
    assert "activateAudioSession" in src
    assert "deactivateAudioSession" in src
    # Gate 8A P0：绝不能再调用 setSilentModeAndMixWithOthers(true)（注释里的说明不算）
    # 会被 RMS 判成静音流，锁屏几分钟后冻结进程导致隧道断联
    code_lines = [line for line in src.splitlines()
                  if not line.strip().startswith(("//", "*", "/*"))]
    code = "\n".join(code_lines)
    assert "setSilentModeAndMixWithOthers" not in code
    # 零回归：8kHz 底噪流与缓冲写入保留
    assert "SAMPLE_RATE_8000" in src
    assert "SAMPLE_RATE: number = 8000" in src
    assert "setInterval" in src
    assert "catch (error)" in src
    # Gate 8E：双独立开关 + 多模式 bgModes 长时任务
    assert "BG_MODE_LOCATION" in src
    assert "startBackgroundRunning(context, bgModes, agent)" in src
    assert "geoLocationManager.on('locationChange'" in src
    assert "geoLocationManager.off('locationChange')" in src
    assert "LOCATION_IN_BACKGROUND" in src
    assert "APPROXIMATELY_LOCATION" in src


# ---------------------------------------------------------------- Tab 导航
def test_index_has_four_tabs_connect_farm_chat_logs():
    # Gate 24 / v0.2.31：底部导航固定 4 Tab 连接 / 种植 / 聊天 / 日志（采集等重型模块移交 Web）
    src = _text(ETS / "pages" / "Index.ets")
    assert "this.TabItem(this.TAB_CONNECT, 'link', '连接')" in src
    # Gate 24B：种植 Tab 换为 SF Symbols 线性嫩芽图标（sprout）
    assert "this.TabItem(this.TAB_FARM, 'sprout', '种植')" in src
    assert "this.TabItem(this.TAB_FARM, 'play', '种植')" not in src
    icons = _text(ETS / "view" / "Icons.ets")
    assert "if (this.kind === 'sprout')" in icons
    sprout = _text(MEDIA / "ic_sprout.svg")
    assert "fill=" in sprout and "stroke=" not in sprout
    assert "this.TabItem(this.TAB_CHAT, 'chat', '聊天')" in src
    assert "this.TabItem(this.TAB_LOGS, 'logs', '日志')" in src
    assert "'功能'" not in src
    assert "'collect'" not in src
    assert "CollectTab" not in src
    assert "ChatTab()" in src
    assert "import { ChatTab, KEY_CHAT_ACTIVE_ROOM } from '../view/ChatTab';" in src
    assert "if (index === this.TAB_CHAT && this.chatUnread > 0)" in src, "聊天 Tab 需展示总未读红点角标"


def test_collect_tab_removed_from_app_after_gate24():
    # Gate 24：App 端彻底移除原生采集工作台（由 Web /app/collect 承载）
    assert not (ETS / "view" / "CollectTab.ets").exists()
    api = _text(ETS / "service" / "ApiClient.ets")
    for gone in ("/api/v1/collect/status", "/api/v1/collect/start",
                 "/api/v1/collect/stop", "/api/v1/collect/logs"):
        assert gone not in api, f"ApiClient 不应保留采集工作台接口 {gone}"
    # Gate 24B：仅保留自动好友采集开关（与 Web /app/collect 同接口）与策略/订单配置保存
    assert "/api/v1/collect/config" in api
    assert "/api/v1/twin/policy" in api
    models = _text(ETS / "model" / "Models.ets")
    assert "export class CollectStatusResponse" not in models
    assert "export class CollectLogsResponse" not in models


def test_collect_icon_is_pure_fill():
    svg = _text(MEDIA / "ic_collect.svg")
    assert "fill=" in svg
    assert "stroke=" not in svg
    icons = _text(ETS / "view" / "Icons.ets")
    assert "app.media.ic_collect" in icons


# ---------------------------------------------------------------- 连接页
def test_connect_topbar_order_scan_settings_power():
    src = _text(ETS / "view" / "ConnectTab.ets")
    i_scan = src.index("kind: 'scan'")
    i_settings = src.index("kind: 'settings'")
    i_power = src.index("kind: 'power'")
    assert i_scan < i_settings < i_power, "右上角顺序必须为 扫码 → 设置 → 电源"


def test_connect_three_metric_labels_and_business_status():
    src = _text(ETS / "view" / "ConnectTab.ets")
    assert "Text('在线人数')" in src
    assert "Text('活动任务')" in src
    assert "Text('业务状态')" in src
    assert "Text('绑定状态')" in src and "Text('隧道状态')" in src
    # Gate 8D：业务状态纯文字、无圆点指示灯；正常绿 / 异常红
    assert "Text('业务')" not in src
    assert "Text(this.businessOn() ? '运行中' : '已停止')" in src
    assert "this.businessOn() ? Color2.ok : Color2.danger" in src
    # Gate 10D：活动任务颜色随 queue_state 三色联动（ok 绿 / busy 橙 / congested 红）
    assert "this.queueColor()" in src
    assert "this.metrics.queueLevel()" in src
    assert "this.metrics.online_devices > 0 ? Color2.ok : Color2.danger" in src
    assert "this.paired ? Color2.ok : Color2.danger" in src
    assert "this.phase === TunnelPhase.RUNNING ? Color2.ok : Color2.danger" in src
    assert "this.serverOnline ? Color2.ok : Color2.danger" in src
    # 旧文案已移除
    assert "Text('在线')" not in src
    assert "Text('并行')" not in src


def test_connect_monitor_after_status_card_without_task_strip():
    src = _text(ETS / "view" / "ConnectTab.ets")
    # Gate 24B：移除顶部主控大卡片与任务状态横幅，页面直接从「连接正常（保活）」状态卡起
    assert "taskStrip" not in src and "ctrlState" not in src
    assert "立即连接" not in src and "断开连接" not in src
    i_status = src.index("this.headline()")
    i_metrics = src.index("Text('在线人数')")
    i_monitor = src.index("Text('实时监测')")
    assert i_status < i_metrics < i_monitor


def test_connect_monitor_has_server_curves_and_kpis():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for label in ("CPU 占用", "内存占用", "下行流量", "累计流量", "累计时长", "本次时长"):
        assert label in src, f"监测面板缺少 {label}"
    for gone in ("本次下行", "累计下行流量", "累计在线时长", "本次在线时长"):
        assert gone not in src, f"监测面板仍含旧文案 {gone}"
    assert "server_metrics_history" in src
    assert "server_cpu_pct" in src
    assert "server_mem_used_mb" in src
    assert "total_down_bytes" in src
    assert "total_online_seconds" in src
    assert "linkPing(" in src


# ---------------------------------------------------------------- 种植页
def test_farm_tab_slim_no_heavy_modules_after_gate24():
    # Gate 24：App 种植 Tab 轻量化——重型参数表单/长轮询/作物明细全部移交 Web 端
    src = _text(ETS / "view" / "FarmTab.ets")
    assert "'功能'" not in src
    assert "好友添加" not in src
    for gone in ("click_interval_ms", "order_scroll_speed", "seedbar_scroll_speed",
                 "moduleConfigFull(", "pollEvents(", "DEFAULT_CROP_MINUTES",
                 "订单滑动速度", "作物栏滑动速度"):
        assert gone not in src, f"FarmTab 不应再包含重型模块/参数 {gone}"
    for token in ("核心状态概览", "开始种植", "停止种植", "生效策略", "下次唤醒",
                  "/app/farm · /app/collect"):
        assert token in src, f"FarmTab 缺少轻量概览要素 {token}"


def test_farm_tab_toast_errors_parse_json_msg():
    src = _text(ETS / "view" / "FarmTab.ets")
    assert "friendlyError(" in src
    assert "obj.msg" in src
    # 不再堆叠底部报错文本
    assert "Text(this.note)" not in src
