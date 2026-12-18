"""Gate 6B：鸿蒙 App 音频混音保活 + 4 Tab 导航 + 连接/种植页对齐截图标注的静态校验。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
MEDIA = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 音频混音防抢焦点
def test_keepalive_mix_with_others_apis():
    src = _text(ETS / "service" / "KeepAlive.ets")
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
    # 混音失败必须安全降级（try/catch），不能阻断保活
    assert "catch (error)" in src


# ---------------------------------------------------------------- 4 Tab 导航
def test_index_has_four_tabs_with_collect():
    src = _text(ETS / "pages" / "Index.ets")
    assert "this.TabItem(0, 'link', '连接')" in src
    assert "this.TabItem(1, 'play', '种植')" in src
    assert "this.TabItem(2, 'collect', '采集')" in src
    assert "this.TabItem(3, 'logs', '日志')" in src
    assert "'功能'" not in src
    assert "CollectTab()" in src
    assert "import { CollectTab } from '../view/CollectTab';" in src


def test_collect_tab_exists_and_has_no_big_title():
    src = _text(ETS / "view" / "CollectTab.ets")
    assert "好友采集" in src
    assert "P2 启用" in src
    assert "Type.display" not in src, "采集页不应有顶部大标题"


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


def test_connect_three_metric_labels_and_business_dot():
    src = _text(ETS / "view" / "ConnectTab.ets")
    assert "Text('在线人数')" in src
    assert "Text('活动任务')" in src
    assert "Text('业务')" in src
    assert "this.businessOn() ? Color2.ok : Color2.labelTertiary" in src
    # 旧文案已移除
    assert "Text('在线')" not in src
    assert "Text('并行')" not in src


def test_connect_monitor_after_metrics_and_task_status_below_monitor():
    src = _text(ETS / "view" / "ConnectTab.ets")
    i_metrics = src.index("Text('在线人数')")
    i_monitor = src.index("Text('实时监测')")
    i_action = src.index("this.metrics.current_action")
    assert i_metrics < i_monitor < i_action, "实时任务状态卡片必须位于监测面板下方"


def test_connect_monitor_has_server_curves_and_kpis():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for label in ("CPU 占用", "内存占用", "本次下行", "累计下行流量", "累计在线时长", "本次在线"):
        assert label in src, f"监测面板缺少 {label}"
    assert "server_metrics_history" in src
    assert "server_cpu_pct" in src
    assert "server_mem_pct" in src
    assert "total_down_bytes" in src
    assert "total_online_seconds" in src
    assert "linkPing(" in src


# ---------------------------------------------------------------- 种植页
def test_farm_tab_no_big_title_no_friend_add():
    src = _text(ETS / "view" / "FarmTab.ets")
    assert "Type.display" not in src, "种植页不应有顶部大标题"
    assert "'功能'" not in src
    assert "好友添加" not in src
    assert "好友采集" not in src


def test_farm_tab_crop_minutes_autoload_and_toast_errors():
    src = _text(ETS / "view" / "FarmTab.ets")
    assert "DEFAULT_CROP_MINUTES" in src
    assert "moduleConfigFull('farm')" in src
    assert "defaultMinutesFor(" in src
    assert "friendlyError(" in src
    assert "obj.msg" in src
    # 不再堆叠底部报错文本
    assert "Text(this.note)" not in src
