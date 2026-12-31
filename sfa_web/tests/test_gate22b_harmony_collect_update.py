"""Gate 22B → Gate 24 演进回归：App 4 Tab 瘦身（移除原生采集工作台）+ 版本与文档同步。

历史（v0.2.27 / 0.2.28）曾将底栏扩为 5 Tab 并挂载原生好友采集工作台 CollectTab；
Gate 24 / v0.2.30 起明确分工：App 只保留「连接 / 种植 / 聊天 / 日志」4 Tab，
采集工作台、数字孪生、花式种植与保底明细全部移交 Web 端（/app/farm · /app/collect）。

覆盖：
  1. AppScope/app.json5 递增为 0.2.30 / 1000031；
  2. Index.ets 底部 4 Tab（连接 / 种植 / 聊天 / 日志），CollectTab 及采集模型/客户端方法彻底移除；
  3. FarmTab 轻量概览 + 一键启停；ConnectTab 4 态主控（idle/connecting/connected/error）；
  4. 7 个冻结保活文件不耦合采集页；省电参数（日志 300 环形+防抖、监测 2s、退避 [3,6,12,30,60]）；
  5. 文档同步（manual README 4.7 / 01-连接与保活 Gate 24 / 07-好友采集 Gate 24）。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
DOCS = ROOT / "docs" / "manual"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_gate24_harmony_version_and_manifest():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    assert app["bundleName"] == "com.mozuiapp.sfa"
    assert app["versionName"] == "0.2.30"
    assert app["versionCode"] == 1000031
    for name in ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets",
                 "NetworkWatcher.ets", "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets"):
        src = _text(ETS / "service" / name)
        assert "CollectTab" not in src and "/api/v1/collect" not in src, f"{name} 不应耦合采集页"


def test_gate24_four_tabs_and_collect_removed():
    src = _text(ETS / "pages" / "Index.ets")
    assert "CollectTab" not in src
    for line in ("this.TabItem(this.TAB_CONNECT, 'link', '连接')",
                 "this.TabItem(this.TAB_FARM, 'play', '种植')",
                 "this.TabItem(this.TAB_CHAT, 'chat', '聊天')",
                 "this.TabItem(this.TAB_LOGS, 'logs', '日志')"):
        assert line in src, f"底部导航缺少 {line}"
    assert "'collect'" not in src
    assert "private readonly TAB_CONNECT: number = 0;" in src
    assert "private readonly TAB_FARM: number = 1;" in src
    assert "private readonly TAB_CHAT: number = 2;" in src
    assert "private readonly TAB_LOGS: number = 3;" in src
    assert "if (this.tab === this.TAB_CHAT) {" in src
    assert "return this.tab === this.TAB_CHAT && this.chatActiveRoom.length > 0;" in src
    assert "if (index === this.TAB_CHAT && this.chatUnread > 0)" in src
    assert not (ETS / "view" / "CollectTab.ets").exists(), "Gate 24 已彻底移除 App 原生采集工作台"
    api = _text(ETS / "service" / "ApiClient.ets")
    assert "/api/v1/collect/" not in api
    models = _text(ETS / "model" / "Models.ets")
    for gone in ("export class CollectConfig", "export class CollectQuota",
                 "export class CollectStatusResponse", "export class CollectLogsResponse"):
        assert gone not in models, f"Models 仍保留采集模型 {gone}"


def test_gate24_farm_tab_slim_and_connect_fsm():
    farm = _text(ETS / "view" / "FarmTab.ets")
    for token in ("核心状态概览", "一键启停主控", "开始种植", "停止种植", "生效策略", "循环作物",
                  "下次唤醒", "今日收获 / 播种", "花园订单", "/app/farm · /app/collect"):
        assert token in farm, f"FarmTab 缺少 {token}"
    for gone in ("click_interval_ms", "order_scroll_speed", "seedbar_scroll_speed",
                 "pollEvents(", "slow_mode", "auto_submit"):
        assert gone not in farm, f"FarmTab 仍残留重型参数/长轮询 {gone}"
    # v0.2.30 真机回归：状态卡 5 行必须内联直写，禁止按值传参 @Builder（不随状态刷新）
    assert "InfoRow(" not in farm, "禁止按值传参 @Builder 渲染状态行（ArkUI 不响应状态更新）"
    for token in ("Text(this.strategyText())", "Text(this.cropText())",
                  "Text(this.orderSummaryText())",
                  "Number(this.metrics.today_harvested || 0) + ' 朵 · '"):
        assert token in farm, f"FarmTab 状态卡缺内联直写 {token}"
    conn = _text(ETS / "view" / "ConnectTab.ets")
    for token in ("CTRL_IDLE", "CTRL_CONNECTING", "CTRL_CONNECTED", "CTRL_ERROR",
                  "CONNECT_TIMEOUT_MS: number = 15000",
                  "CTRL_BACKOFF_SECONDS: number[] = [3, 6, 12, 30, 60]",
                  "立即连接", "连接中…", "断开连接", "立即重试"):
        assert token in conn, f"ConnectTab 缺少 {token}"
    # 省电：日志环形上限 300 + 防抖；监测 2s；倒计时按需；退避 [3,6,12,30,60]
    logs = _text(ETS / "view" / "LogsTab.ets")
    assert "const MAX_LINES: number = 300;" in logs
    assert "FLUSH_DEBOUNCE_MS" in logs
    assert "}, 3000);" in logs
    assert "}, 2000);" in conn
    wd = _text(ETS / "service" / "TunnelWatchdog.ets")
    assert "export const BACKOFF_STEPS: number[] = [3, 6, 12, 30, 60];" in wd


def test_gate24_docs_synced():
    readme = _text(DOCS / "README.md")
    assert "Gate 24" in readme and "连接 / 种植 / 聊天 / 日志" in readme
    assert "v0.2.30" in readme
    conn_doc = _text(DOCS / "01-连接与保活.md")
    assert "Gate 24" in conn_doc and "v0.2.30 (1000031)" in conn_doc
    collect_doc = _text(DOCS / "07-好友采集.md")
    assert "Gate 24" in collect_doc and "移除原生采集工作台" in collect_doc
    assert "v0.2.28（1000029）" in collect_doc and "v0.2.27 已撤回" in collect_doc
