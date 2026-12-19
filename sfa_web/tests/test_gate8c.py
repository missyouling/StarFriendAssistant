"""Gate 8C：E000004 自动种植早退修复 + 4 处 Web/App 界面精修 + v0.2.4。

覆盖：
  1. device.py：connect() 后 shell echo ok 通道探针（E000004 退避至多 12 秒）；
     screenshot() 遇 E000004 按 1.5/2.5/3.5/4.5 退避最多 5 次尝试；
     command() 把 E000004 判为失败；frpc 连接池 poolCount = 4 且保留看门狗；
  2. Web 心跳延迟条：.hb-bar 显式高度 + 绿/黄/红分档高度 + hover 提示含 RTT 与时间；
  3. Web 左侧栏与右侧主内容基准线对齐（--topbar-h 常量共用）；
  4. 自动种植顶部控制卡：无 gateHint 冗余绿字、单行动态条实时绑定 metrics；
  5. App：三栏字号统一 Type.caption；浅色主题彻底通透（themeKey 条件重建 +
     窗口底色同步 + 根容器/任务条语义色）；版本 0.2.4 / 1000005。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from sfa_web.adapter import device as device_module
from sfa_web.adapter.device import Device, DeviceNotReady

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ================================================================ 1) E000004 退避
class _ConnDevice(Device):
    """只替换 command 的假设备：验证 connect() 的 tconn + 通道探针顺序。"""

    def __init__(self, script):
        self.address = "127.0.0.1:10002"
        self.target = None
        self.screen_size = None
        self._page_positions = {}
        self.script = list(script)
        self.calls: list[tuple] = []
        self.notes: list[str] = []

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def _note(self, message: str) -> None:
        self.notes.append(message)

    def _interrupted(self) -> bool:
        return False


def test_connect_probes_channel_ready_after_tconn(monkeypatch):
    monkeypatch.setattr(device_module, "CHANNEL_PROBE_BACKOFF", (0.0, 0.0, 0.0))
    device = _ConnDevice([
        "", "ok", "127.0.0.1:10002",   # tconn → echo 探针 → list targets
    ])
    assert device.connect(verify_screenshot=False) == "127.0.0.1:10002"
    assert device.calls[0] == ("tconn", "127.0.0.1:10002")
    assert device.calls[1][:3] == ("shell", "echo", "ok")
    assert device.calls[2][:2] == ("list", "targets")


def test_connect_waits_through_e000004_until_channel_ready(monkeypatch):
    monkeypatch.setattr(device_module, "CHANNEL_PROBE_BACKOFF", (0.0, 0.0, 0.0, 0.0))
    err = RuntimeError("E000004: The communication channel is being established")
    device = _ConnDevice([
        "", err, err, "ok", "127.0.0.1:10002",
    ])
    assert device.connect(verify_screenshot=False) == "127.0.0.1:10002"
    probe_calls = [c for c in device.calls if c[:3] == ("shell", "echo", "ok")]
    assert len(probe_calls) == 3
    assert any("通信通道" in note for note in device.notes)


def test_connect_probe_times_out_with_device_not_ready(monkeypatch):
    monkeypatch.setattr(device_module, "CHANNEL_PROBE_BACKOFF", (0.0,))
    err = RuntimeError("E000004: The communication channel is being established")
    device = _ConnDevice(["", err, err])
    with pytest.raises(DeviceNotReady, match="通信通道未就绪"):
        device._wait_channel_ready(timeout=0.0)


def test_connect_probe_reraises_non_channel_error(monkeypatch):
    monkeypatch.setattr(device_module, "CHANNEL_PROBE_BACKOFF", (0.0,))
    device = _ConnDevice(["", RuntimeError("unauthorized device")])
    with pytest.raises(RuntimeError, match="unauthorized"):
        device._wait_channel_ready(timeout=5.0)


def test_command_treats_e000004_as_failure():
    assert device_module._channel_pending("E000004: The communication channel is being established")
    assert device_module._channel_pending("[Fail]E000004 something")
    assert not device_module._channel_pending("ok")
    assert "E000004" in device_module.CHANNEL_PENDING_CODE


class _ShotDevice(Device):
    """假截图设备：验证 E000004 退避次数与成功恢复。"""

    def __init__(self, data_dir: Path, script):
        self.data = Path(data_dir)
        self.data.mkdir(parents=True, exist_ok=True)
        self.screen_size = None
        self.last_screenshot_timing = None
        self.script = list(script)
        self.calls: list[tuple] = []
        self.notes: list[str] = []

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        action = self.script.pop(0)
        if isinstance(action, BaseException):
            raise action
        if action == "snapshot":
            return "success"
        if isinstance(action, str):
            return action
        if isinstance(action, bytes):
            Path(args[3]).write_bytes(action)
            return "done"
        raise AssertionError(f"未预期脚本动作: {action!r}")

    def _interrupted(self) -> bool:
        return False

    def _note(self, message: str) -> None:
        self.notes.append(message)


def _jpeg(size=(64, 128)) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def test_screenshot_retries_e000004_up_to_five_attempts(monkeypatch, tmp_path):
    monkeypatch.setattr(device_module, "E000004_BACKOFF", (0.0, 0.0, 0.0, 0.0))
    err = RuntimeError("E000004: The communication channel is being established")
    # 前 4 次 snapshot 都报 E000004，第 5 次成功（初始 1 + 4 次重试 = 最多 5 次尝试）
    device = _ShotDevice(tmp_path, [err, err, err, err, "snapshot", _jpeg()])
    shot = device.screenshot("e000004_recover")
    assert shot.size == (64, 128)
    assert device.screen_size == (64, 128)
    assert len(device.calls) == 6  # 4×snapshot 失败 + 1×snapshot + 1×file recv
    assert any("E000004" in note for note in device.notes)


def test_screenshot_e000004_exhausted_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(device_module, "E000004_BACKOFF", (0.0, 0.0, 0.0, 0.0))
    err = RuntimeError("E000004: The communication channel is being established")
    device = _ShotDevice(tmp_path, [err, err, err, err, err])
    with pytest.raises(RuntimeError, match="E000004"):
        device.screenshot("e000004_fail")
    assert len(device.calls) == 5


def test_screenshot_snapshot_output_with_e000004_is_retried(monkeypatch, tmp_path):
    """hdc 返回码为 0 但输出里带 E000004 时，也要按通道未就绪退避重试。"""
    monkeypatch.setattr(device_module, "E000004_BACKOFF", (0.0, 0.0, 0.0, 0.0))
    device = _ShotDevice(tmp_path, [
        "[Info]E000004: The communication channel is being established",
        "snapshot", _jpeg(),
    ])
    shot = device.screenshot("e000004_output")
    assert shot.size == (64, 128)


def test_e000004_backoff_sequence_matches_spec():
    assert device_module.E000004_BACKOFF == (1.5, 2.5, 3.5, 4.5)
    assert len(device_module.E000004_BACKOFF) + 1 == 5
    assert device_module.CHANNEL_READY_TIMEOUT == 12.0


def test_frpc_pool_count_is_four_and_keeps_watchdog():
    go = _text(ROOT / "sfa_harmony" / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in go
    assert "transport.poolCount = 1" not in go
    assert "watchPool" in go and "work connection pool is full" in go
    test_go = _text(ROOT / "sfa_harmony" / "native" / "frpcbridge" / "bridge_test.go")
    assert "transport.poolCount = 4" in test_go


# ================================================================ 2) Web 心跳条
def test_web_hb_chart_has_area_plot_and_time_labels():
    # Gate 10G：竖条栅栏已废弃，延迟心跳改为平滑渐变面积折线（双图并排 128px）
    css = _text(ROOT / "sfa_web" / "static" / "app.css")
    assert ".monitor-plots {" in css and "grid-template-columns: repeat(2, minmax(0, 1fr))" in css
    assert ".plot-card {" in css and ".plot-pill" in css
    assert ".plot-card .canvas-wrap canvas { height: 128px; }" in css
    assert ".hb-bars" not in css, "粗大竖条栅栏样式必须彻底移除"
    js = _text(ROOT / "sfa_web" / "static" / "monitor.js")
    for token in ("fmtHbTime", "toLocaleTimeString", "drawAreaChart", "drawHeartbeat",
                  "createLinearGradient", "RTT ", "ms"):
        assert token in js, f"monitor.js 缺少 {token}"
    assert "fmtHbTime(list[list.length - 1].at)" in js


# ================================================================ 3) 侧栏与主内容对齐
def test_sidebar_top_aligned_with_main_content_baseline():
    css = _text(ROOT / "sfa_web" / "static" / "app.css")
    assert "--topbar-h: 44px" in css
    topbar = css[css.index(".topbar {"):]
    topbar = topbar[:topbar.index("}")]
    assert "height: var(--topbar-h)" in topbar
    rail = css[css.index(".rail {"):]
    rail = rail[:rail.index("}")]
    # Gate 8D：顶栏去大标题后，左侧栏与右上角顶栏按钮顶部共用同一基准线
    assert "margin-top: 0;" in rail
    # 移动端横向布局时不需要偏移
    assert "margin-top: 0" in css


# ================================================================ 4) 自动种植控制卡
def test_farm_action_card_is_compact_and_metrics_bound(client, helpers):
    helpers.register(client, "g8c@example.com")
    body = client.get("/app/farm").text
    assert 'id="farmActionBar"' in body
    assert 'class="action-controls"' in body
    assert 'id="gateHint"' not in body
    assert "自动种植运行中：点击按钮即停止任务" not in body
    assert "正在确认隧道状态" not in body
    for control in ('id="btn-redetect"', 'id="btn-resume"', 'id="btn-toggle"', 'id="live"'):
        assert control in body
    js = _text(ROOT / "sfa_web" / "static" / "farm.js")
    for token in ("pollStatus", "paintLive", "current_action", "task.status", "task.running",
                  "/api/v1/metrics", "toastUntil"):
        assert token in js, f"farm.js 缺少 {token}"
    assert "gateHint" not in js
    assert "正在读取服务端状态…" in body  # 初始占位，由 pollStatus 立即刷新
    css = _text(ROOT / "sfa_web" / "static" / "app.css")
    assert ".action-bar-body" in css and ".action-controls" in css


# ================================================================ 5) App 视觉精修与版本
def test_harmony_task_metrics_font_matches_binding_card():
    src = _text(ETS / "view" / "ConnectTab.ets")
    start = src.rindex("任务状态三栏卡片")
    card = src[start:src.index("// 实时监测面板", start)]
    assert "Type.title" not in card, "三栏数值字号必须与 绑定/本地/服务端 一致（Type.caption）"
    assert card.count(".fontSize(Type.caption).fontWeight(FontWeight.Medium)") >= 3


def test_harmony_light_theme_rebuild_and_window_background():
    index = _text(ETS / "pages" / "Index.ets")
    # 条件分支强制整棵子树重建，避免 ArkUI 局部更新不重算 Color2 getter
    assert "if (this.themeKey === 'daylight')" in index
    assert "this.ShellContent()" in index
    assert "@Builder\n  ShellContent()" in index
    assert "backgroundColor(Color2.canvas)" in index
    # 系统窗口底色跟随主题（状态栏/安全区/重建瞬间不再残留深色）
    assert "window.getLastWindow(ctx)" in index
    assert "setWindowBackgroundColor(Color2.canvas)" in index
    assert "await this.syncWindowChrome();" in index
    connect = _text(ETS / "view" / "ConnectTab.ets")
    assert ".backgroundColor(Color2.canvas)" in connect
    # 顶部实时任务状态条（Gate 10D 上移）：浅色语义底 + hairline 描边
    strip_start = connect.index("顶部任务状态条（与 Web 状态页 task-strip 对齐）")
    strip = connect[strip_start:connect.index("// 状态卡：surface + hairline", strip_start)]
    assert "Color2.accentSoft" in strip and "Color2.hairline" in strip
    settings = _text(ETS / "view" / "SettingsPage.ets")
    assert "backgroundColor(Color2.canvas)" in settings


def test_harmony_version_bumped_to_0_2_4():
    app_text = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    code = int(re.search(r'"versionCode":\s*(\d+)', app_text).group(1))
    assert code >= 1000005
    assert '"versionName"' in app_text


def test_no_inline_scripts_introduced_on_web():
    for name in ("status.html", "farm.html", "base.html"):
        html = _text(ROOT / "sfa_web" / "templates" / name)
        assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
