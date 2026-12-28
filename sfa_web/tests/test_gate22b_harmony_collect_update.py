"""Gate 22A-fix / App v0.2.27：鸿蒙端好友采集原生工作台 + 5 Tab 导航 + 版本文档同步。

覆盖：
  1. AppScope/app.json5 递增为 0.2.27 / 1000028；
  2. Index.ets 底部 5 Tab（连接 / 种植 / 采集 / 聊天 / 日志），CollectTab 挂载且聊天索引顺延为 3；
  3. CollectTab 从 P2 占位升级为真实好友采集工作台（状态/配额/策略参数/流水/分页/自动保存）；
  4. ApiClient / Models 对齐 /api/v1/collect/* 字段；
  5. 文档同步（README / 07-好友采集 / 01-连接与保活）。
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


def test_gate22b_harmony_version_and_manifest():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    assert app["bundleName"] == "com.mozuiapp.sfa"
    assert app["versionName"] == "0.2.27"
    assert app["versionCode"] == 1000028
    # 7 个冻结保活文件未被本次改动（不包含新增采集页引用）
    for name in ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets",
                 "NetworkWatcher.ets", "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets"):
        src = _text(ETS / "service" / name)
        assert "CollectTab" not in src and "/api/v1/collect" not in src, f"{name} 不应耦合采集页"


def test_gate22b_five_tabs_and_chat_indices_shifted():
    src = _text(ETS / "pages" / "Index.ets")
    assert "import { CollectTab } from '../view/CollectTab';" in src
    for line in ("this.TabItem(0, 'link', '连接')", "this.TabItem(1, 'play', '种植')",
                 "this.TabItem(2, 'collect', '采集')", "this.TabItem(3, 'chat', '聊天')",
                 "this.TabItem(4, 'logs', '日志')"):
        assert line in src, f"底部导航缺少 {line}"
    assert "CollectTab()" in src
    # 聊天相关索引从 2 顺延到 3（返回键 / 通知跳转 / 沉浸式 / 未读角标）
    assert "if (this.tab === 3) {\n      const active: string" in src
    assert "this.tab = 3;" in src
    assert "return this.tab === 3 && this.chatActiveRoom.length > 0;" in src
    assert "if (index === 3 && this.chatUnread > 0)" in src
    assert "tab === 2 && this.chatActiveRoom" not in src


def test_gate22b_collect_tab_native_workbench_contract():
    src = _text(ETS / "view" / "CollectTab.ets")
    assert "Type.display" not in src, "采集页不应有顶部大标题"
    # 旧占位文案彻底移除
    for gone in ("P2 启用", "暂未开放", "将在这里提供", "空状态卡片"):
        assert gone not in src, f"采集页仍有旧占位内容 {gone}"
    # 核心工作台元素
    for token in ("好友采集", "今日采集配额", "开始采集", "停止采集",
                  "低库存优先目标", "采集策略与运行参数", "巡采策略",
                  "常规巡采", "高星优先", "仅采低库存",
                  "启用好友采集", "允许在自动种植等待窗自动穿插",
                  "每日采集上限", "单次最多拜访", "列表滑动速度", "点击间隔",
                  "今日采集流水", "上一页", "下一页", "暂无采集流水",
                  "今日已采 ", "已拜访 ", "已自动保存"):
        assert token in src, f"CollectTab 缺少 {token}"
    # 调用与 Web 同一套接口 + 防抖自动保存 + 前后台停启轮询
    for token in ("collectStatus(", "patchCollectConfig(", "collectStart(", "collectStop(",
                  "collectLogs(", "setTimeout", "configDirty", "AppLifecycle.on(",
                  "AppLifecycle.off(", "clearInterval", "alive", "CollectStatusResponse",
                  "CollectActionResult", "CollectLogsResponse"):
        assert token in src, f"CollectTab 缺少能力 {token}"
    assert "JSON.stringify(" not in src
    assert "WebView" not in src


def test_gate22b_api_and_models_collect_contract():
    api = _text(ETS / "service" / "ApiClient.ets")
    for path in ("/api/v1/collect/status", "/api/v1/collect/config",
                 "/api/v1/collect/start", "/api/v1/collect/stop", "/api/v1/collect/logs"):
        assert path in api, f"ApiClient 缺少 {path}"
    for method in ("async collectStatus(", "async patchCollectConfig(",
                   "async collectStart(", "async collectStop(", "async collectLogs("):
        assert method in api, f"ApiClient 缺少 {method}"
    models = _text(ETS / "model" / "Models.ets")
    for cls in ("export class CollectConfig", "export class CollectQuota",
                "export class CollectRuntime", "export class CollectTarget",
                "export class CollectStatusResponse", "export class CollectActionResult",
                "export class CollectLogItem", "export class CollectLogsResponse"):
        assert cls in models, f"Models 缺少 {cls}"
    for field in ("harvested_count", "daily_cap", "remaining", "visits_count",
                  "allow_waiting_window", "priority_mode", "max_visits_per_run",
                  "scroll_speed", "click_interval_ms", "low_stock_targets"):
        assert field in models, f"Models 缺少采集字段 {field}"


def test_gate22b_docs_synced_for_harmony_collect():
    readme = _text(DOCS / "README.md")
    assert "五大 Tab" in readme and "连接 / 种植 / 采集 / 聊天 / 日志" in readme
    assert "P2 占位" not in readme.split("### 4.3 采集")[1].split("### 4.4")[0]
    collect_doc = _text(DOCS / "07-好友采集.md")
    assert "鸿蒙 App 端（v0.2.27+）" in collect_doc
    assert "原生好友采集工作台" in collect_doc and "v0.2.27（1000028）" in collect_doc
    conn_doc = _text(DOCS / "01-连接与保活.md")
    assert "v0.2.27 起接入原生「采集」Tab" in conn_doc
