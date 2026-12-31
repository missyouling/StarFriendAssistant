"""Gate 5：鸿蒙 App 连接页与隧道层源码静态校验（在 VM 上随全量 pytest 一起跑）。

覆盖：三项指标直读 @State、右上角电源图标+确认弹窗、监测面板 6 项真实来源、
ic_power.svg 纯 fill、无「停止隧道」大按钮。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
MEDIA = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "resources" / "base" / "media"
GO = ROOT / "sfa_harmony" / "native" / "frpcbridge" / "bridge.go"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_connect_tab_metrics_read_state_directly():
    src = _text(ETS / "view" / "ConnectTab.ets")
    # 三项指标不再经按值传参的 @Builder 渲染（那是永远 0 的根因）
    assert "MetricCell(" not in src
    assert "this.metrics.online_devices" in src
    # Gate 10D：活动任务改读三色负载字段 active_tasks / max_parallel_tasks（与 Web 1:1）
    assert "this.metrics.active_tasks + ' / ' + this.metrics.max_parallel_tasks" in src
    assert "businessOn()" in src
    assert "business_active || this.metrics.farm_enabled" in src


def test_connect_tab_power_icon_binds_plant_toggle_after_gate24b():
    src = _text(ETS / "view" / "ConnectTab.ets")
    assert "kind: 'power'" in src
    # Gate 24B：⏻ 改绑自动种植启停总开关（见 onPlantPowerTap）；隧道随 App 启动自动建立，
    # 页面不再保留手动断开/连接隧道按钮与确认弹窗
    assert "this.onPlantPowerTap()" in src
    assert "private async onPlantPowerTap(): Promise<void>" in src
    assert "将会断开隧道与服务端的连接，确认断开吗？" not in src
    assert "onCtrlDisconnect" not in src and "attemptConnect" not in src
    assert "stopTunnel" not in src
    # 取消页面底部「停止隧道 / 启动隧道」大按钮
    assert "'停止隧道'" not in src
    assert "'启动隧道'" not in src


def test_connect_tab_monitor_panel_real_sources():
    """Gate 6B 起：监测面板改为服务端 CPU/内存曲线 + 隧道下行字节 + 服务端累计统计。"""
    src = _text(ETS / "view" / "ConnectTab.ets")
    for marker in ("Canvas(this.chartCtx)", "snap.downBytes", "sessionDurationText()",
                   "totalDurationText()", "server_cpu_pct", "server_mem_used_mb",
                   "server_metrics_history", "reportDelta()", "linkPing("):
        assert marker in src, f"监测面板缺少 {marker}"
    # 本机 hidebug 采样与上下行网速展示已移除
    assert "hidebug" not in src
    assert "rateText(" not in src
    # 采样只在连接页存在期间运行，切后台/切 Tab 必须停止
    assert "this.stopMonitor()" in src
    assert "aboutToDisappear(): void" in src
    # 严禁随机/模拟数据
    assert "Math.random" not in src


def test_power_icon_is_pure_fill():
    svg = _text(MEDIA / "ic_power.svg")
    assert "fill=" in svg
    assert "stroke=" not in svg


def test_tunnel_bridge_and_go_relay_expose_byte_counters():
    bridge = _text(ETS / "service" / "TunnelBridge.ets")
    assert "parsed.up_bytes" in bridge and "parsed.down_bytes" in bridge
    models = _text(ETS / "model" / "Models.ets")
    assert "up_bytes: number" in models and "down_bytes: number" in models
    go = _text(GO)
    assert "up_bytes" in go and "down_bytes" in go
    assert "startRelay" in go
