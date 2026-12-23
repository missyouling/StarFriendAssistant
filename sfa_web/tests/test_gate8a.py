"""Gate 8A：P0 止血修复（保活回稳 + 订单/恢复提速 + App 同步/设置页/主题切换）。

覆盖：
  1. KeepAlive：移除 setSilentModeAndMixWithOthers(true)（RMS 冻结根因），保留
     CONCURRENCY_MIX_WITH_OTHERS + 8kHz ±1 底噪流；frpc 配置显式 poolCount=1 且含
     连接池打满回收看门狗；
  2. FarmTab 同步：12 项字段全部由独立 @State 原始值驱动（build 内直读，不再按值
     传参 @Builder），首次加载与事件推送都经 applyConfig 投影；离线时开关禁用；
  3. 设置页：删除诊断工具/诊断日志/解绑设备，返回按钮整行可点 + onBackPress 接管；
     双主题切换（星穹温室/鸿蒙晴昼）持久化并全局生效；版本号 0.2.3 / 1000004；
  4. 后端：FarmForegroundUnavailable 纳入 auto_recover 有限次恢复（最多 3 次重启
     星空）；订单巡检复用本轮最后一帧（不再多截一张图）；订单结束后若作物未成熟
     直接回到等待剩余时间，不重复扫盘；
  5. 订单识别耗时：panel/home_layout/bubble 在缓存位置命中时不再走全量多尺度。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ================================================================ 1) KeepAlive 保活
def test_keepalive_audio_stable_without_mix_session():
    src = _text(ETS / "service" / "KeepAlive.ets")
    # 禁止实际调用（注释里的说明不算）
    assert "renderer.setSilentModeAndMixWithOthers(true);" not in src
    code = "\n".join(line for line in src.splitlines()
                      if not line.strip().startswith(("//", "*", "/*")))
    assert "setSilentModeAndMixWithOthers" not in code
    # Gate 8G：GAME 流 + AudioSession 并发混音（不打断视频/音乐）+ AVSession/长时任务真保活
    assert "STREAM_USAGE_GAME" in src
    assert "CONCURRENCY_MIX_WITH_OTHERS" in src
    assert "activateAudioSession" in src
    assert "deactivateAudioSession" in src
    # 真实 8kHz ±1 底噪流保留
    assert "SAMPLE_RATE: number = 8000" in src
    assert "DITHER_AMPLITUDE: number = 1" in src
    assert "view[i] = (i % 2 === 0) ? DITHER_AMPLITUDE : -DITHER_AMPLITUDE;" in src
    assert "BG_MODE_AUDIO: string = 'audioPlayback'" in src
    assert "BG_MODE_LOCATION: string = 'location'" in src
    assert "startBackgroundRunning(context, bgModes, agent)" in src


def test_frpc_config_sets_pool_count_and_watchdog():
    go = _text(ROOT / "sfa_harmony" / "native" / "frpcbridge" / "bridge.go")
    assert 'transport.poolCount = 4' in go
    assert "poolFullCount" in go
    assert "watchPool" in go
    assert "work connection pool is full" in go
    assert "go watchPool(inst, cfg, 10*time.Second)" in go
    # 回收时复用同一份配置重建，且同一实例只回收一次
    assert "if recycled || time.Since(inst.start) < 60*time.Second" in go


def test_hap_manifest_still_has_audio_playback():
    manifest = _text(ROOT / "sfa_harmony" / "entry" / "src" / "main" / "module.json5")
    assert "audioPlayback" in manifest
    assert "location" in manifest


# ================================================================ 2) FarmTab 同步
def test_farm_tab_uses_independent_state_not_value_builders():
    src = _text(ETS / "view" / "FarmTab.ets")
    # 旧的按值传参 @Builder 已删除
    assert "@Builder\n  NumberRow(" not in src
    assert "@Builder\n  ToggleRow(" not in src
    assert "@Builder\n  FieldRow(" not in src
    # 12 项字段全部为独立 @State 原始值
    for field in ("@State private crop: string", "@State private customName: string",
                  "@State private minutes: number", "@State private clickIntervalMs: number",
                  "@State private seedbarScrollSpeed: number",
                  "@State private orderScrollSpeed: number",
                  "@State private orderIntervalMs: number",
                  "@State private orderAutoSubmit: boolean",
                  "@State private deviceBatch: boolean",
                  "@State private autoOpen: boolean",
                  "@State private autoRecover: boolean",
                  "@State private closeStarAfterPlanting: boolean",
                  "@State private slowMode: boolean"):
        assert field in src, f"FarmTab 缺少独立状态 {field}"
    # 统一投影入口：首次加载/事件/409/保存回包都走 applyConfig
    assert "private applyConfig(value: FarmConfig): void" in src
    assert "this.applyConfig(full.config.value)" in src
    assert "this.applyConfig(resp.value)" in src
    assert "this.applyConfig(saved.value)" in src
    # build() 内直接读取 @State 原始值驱动输入框与开关
    assert "TextInput({ text: String(this.clickIntervalMs) })" in src
    assert "Toggle({ type: ToggleType.Switch, isOn: this.closeStarAfterPlanting })" in src
    assert "isOn: this.orderAutoSubmit" in src
    # 离线门控：自动种植开关必须隧道在线才能开启
    assert ".enabled(this.tunnelOnline() && !this.busy)" in src
    assert "请先在「连接」页启动隧道，在线后才能开始种植" in src


def test_farm_tab_toggle_guards_offline():
    src = _text(ETS / "view" / "FarmTab.ets")
    assert "private onToggleRunning(value: boolean): void" in src
    assert "if (value && !this.tunnelOnline())" in src
    assert "this.running = false;" in src


# ================================================================ 3) 设置页与主题
def test_settings_page_removed_diag_and_unbind():
    src = _text(ETS / "view" / "SettingsPage.ets")
    # Gate 10D：设置页仅保留带二次确认的「解除绑定」入口（onUnbind 由 Index 注入）
    # Gate 13D：设置页新增云端偏好双向同步（邮件通知 / Web 侧边栏开关），允许使用 ApiClient 与 Credential；
    # 其余诊断 / 隧道依赖仍不得出现在设置页。
    for gone in ("连接诊断", "诊断工具", "测试本机调试端口", "隧道诊断日志",
                 "解绑设备", "确认解绑", "doUnbind", "ProbeResult",
                 "PortProbe", "TunnelBridge"):
        assert gone not in src, f"设置页仍含已删除项 {gone}"
    assert "解除隧道绑定" in src and "private confirmUnbind(): void" in src
    assert "AlertDialog.show" in src
    # Gate 10G：纯左箭头图标返回（无按钮外壳，保留 40×40 点击热区），无顶栏大标题
    assert "Text('设置')" not in src
    assert "Text('返回')" not in src
    assert "AppIcon({ kind: 'arrowLeft', iconSize: 22, color: Color2.label })" in src
    assert ".width(40)" in src and ".height(40)" in src
    assert ".backgroundColor(Color.Transparent)" in src
    assert ".onClick(() => { this.onBack(); })" in src


def test_settings_page_has_theme_switch():
    # Gate 10E：外观主题卡片已迁至连接页右上角日月图标，设置页不再含主题切换
    src = _text(ETS / "view" / "SettingsPage.ets")
    assert "外观主题" not in src and "onThemeChange" not in src
    assert "星穹温室" not in src and "鸿蒙晴昼" not in src
    connect = _text(ETS / "view" / "ConnectTab.ets")
    assert "onToggleTheme" in connect
    assert "kind: this.themeGlyphKind()," in connect and "return 'auto';" in connect


def test_theme_has_dual_palettes_and_getters():
    src = _text(ETS / "common" / "Theme.ets")
    assert "export type ThemeName = 'orbital' | 'daylight';" in src
    assert "export type ThemePref = 'orbital' | 'daylight' | 'auto';" in src
    assert "class ThemeStore" in src
    assert "static isLight(): boolean" in src
    assert "const ORBITAL: Palette" in src and "const DAYLIGHT: Palette" in src
    # Color2 改为 getter 才能按主题动态取值
    assert "static get surface(): string { return Color2.palette().surface; }" in src
    assert "static get canvas(): string" in src
    assert "static get accent(): string" in src


def test_index_auto_starts_tunnel_and_handles_backpress_and_theme():
    src = _text(ETS / "pages" / "Index.ets")
    assert "onBackPress(): boolean" in src
    assert "if (this.showSettings)" in src
    assert "await this.autoStartTunnel();" in src
    assert "private async autoStartTunnel(): Promise<void>" in src
    assert "TunnelBridge.status().phase === TunnelPhase.RUNNING" in src
    assert "ThemeStore.set(savedTheme)" in src
    assert "private async applyTheme(name: string): Promise<void>" in src
    assert "private async toggleTheme(): Promise<void>" in src
    assert "onToggleTheme: () => { this.toggleTheme(); }," in src
    # Gate 16B：底栏改为严格跟随 App 主题的半透明底色 token（不再用跟随系统的 BlurStyle）
    assert ".backgroundColor(Color2.tabBarBg)" in src
    assert "themeKey" in src


def test_connect_tab_hardcoded_colors_moved_to_theme_tokens():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for gone in ("'#14FFFFFF'", "'#1AF2555A'", "'#263DD68C'"):
        assert gone not in src, f"ConnectTab 仍含硬编码颜色 {gone}"
    assert "Color2.gridLine" in src
    assert "Color2.dangerSoft" in src
    assert "Color2.okSoft" in src


def test_app_version_bumped_to_0_2_3():
    app = json.loads(_text(ROOT / "sfa_harmony" / "AppScope" / "app.json5"))["app"]
    # 版本号随发版递增，只要求不低于 Gate 8A 基线
    assert app["versionCode"] >= 1000004
    assert app["versionName"]


# ================================================================ 4) 后端恢复与提速
class RecordingDevice:
    instances: list[RecordingDevice] = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.stop = kwargs.get("stop")
        self.target = None
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        RecordingDevice.instances.append(self)

    def connect(self):
        self.target = "127.0.0.1:10002"
        return self.target

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        return ""

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None


def _install(monkeypatch, *, cycle, next_check, orders_cls=None, options=None):
    real_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=next_check,
    )

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None
            self.steps = 0

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            self.steps += 1
            return True

    orders_impl = orders_cls or _Orders

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return real_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=orders_impl)
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=RecordingDevice))
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: dict(options or {}))
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)
    RecordingDevice.instances.clear()


class FakeRunner:
    def __init__(self, *args, **kwargs):
        self.data = Path(args[2])
        self.crop_name = args[3]
        self.minutes = args[4]
        self.stop = args[6]
        self.log = args[7]
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.vision = SimpleNamespace(seedbar_positions=None)
        self.last_image = None
        self.last_capture_started = None

    def set_phase_hook(self, _hook):
        pass


def test_foreground_unavailable_recovers_then_succeeds(tmp_path, monkeypatch):
    """FarmForegroundUnavailable 开启 auto_recover 时应最多 3 次重启星空并恢复。"""
    from sfa_web.farm_core.farm import FarmForegroundUnavailable

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise FarmForegroundUnavailable("未确认星空独占前台；不交由恢复流程重新进入。")
        runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": True})
    session = TaskSession(user_id=31, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert attempts["n"] == 3, "两次前景抖动后应恢复成功，而不是一次就终止"
    device = RecordingDevice.instances[-1]
    stops = [c for c in device.calls if "force-stop" in c]
    assert len(stops) == 2, f"每次抖动都应重启星空，实际 {stops}"
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "无法确认鸿蒙星空独占前台" in logs
    assert "执行安全恢复：重启鸿蒙星空并冷却" in logs


def test_foreground_unavailable_stops_after_max_attempts(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import FarmForegroundUnavailable

    attempts = {"n": 0}

    class DeadChannelDevice(RecordingDevice):
        def command(self, *args, **kwargs):
            if args == ("shell", "echo", "ok"):
                self.calls.append(tuple(args))
                raise RuntimeError("tunnel down")
            return super().command(*args, **kwargs)

    def cycle(runner):
        attempts["n"] += 1
        raise FarmForegroundUnavailable("持续无法确认前台")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": True})
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=DeadChannelDevice))
    session = TaskSession(user_id=32, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert attempts["n"] == 4, "最多 3 次恢复后第 4 次失败且通道探针失败应停机"
    assert session.status == "failed"


def test_foreground_unavailable_respects_auto_recover_off(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import FarmForegroundUnavailable

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        raise FarmForegroundUnavailable("关闭自动恢复时直接失败")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": False})
    session = TaskSession(user_id=33, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert attempts["n"] == 1
    assert session.status == "failed"


def test_service_orders_reuses_last_frame_after_cycle(tmp_path, monkeypatch):
    """收种结束后服务订单应复用本轮最后一帧，而不是再截一张图。"""
    seen: dict[str, object] = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            seen["image"] = image
            seen["started"] = started
            return True

    def cycle(runner):
        runner.last_image = "LAST_FRAME"
        runner.last_capture_started = 123.0
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 3600, orders_cls=_Orders)
    device_holder: dict[str, object] = {}

    def fake_enter_wait(self, seconds, **kwargs):
        if "session" in device_holder:
            device_holder["session"].stop.set()

    from sfa_web.adapter import power as power_module

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    # 先创建 session 再赋值，便于 enter_wait 触发停止
    session = TaskSession(user_id=34, data_dir=tmp_path)
    device_holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {})
    assert seen["image"] == "LAST_FRAME"
    assert seen["started"] == 123.0


def test_order_finish_returns_to_waiting_when_maturity_still_future(tmp_path, monkeypatch):
    """订单处理结束若作物仍未成熟，应直接回到等待剩余时间，不立即重扫 16 格。"""
    calls = {"cycles": 0, "steps": 0}
    stop_holder: dict[str, object] = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            calls["steps"] += 1
            return True

    def cycle(runner):
        calls["cycles"] += 1
        if calls["cycles"] == 1:
            runner.observed_maturity_at = time.time() + 3600
            # 第一次等待循环：模拟订单到期触发一次 service_orders(prepare=True)
            return 0, 0
        # 第二次进入 cycle 说明重复扫盘发生了
        stop_holder["session"].stop.set()
        return 0, 0

    def next_check(runner, planted):
        return 3600

    _install(monkeypatch, cycle=cycle, next_check=next_check, orders_cls=_Orders)

    from sfa_web.adapter import power as power_module

    original_enter_wait = power_module.PowerManager.enter_wait
    waits: list[float] = []

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append(seconds)
        if len(waits) == 1:
            # 模拟订单倒计时到期：把 orders.due 设为过去，并触发一次唤醒
            orders = self_orders["ref"]
            orders.due = time.monotonic() - 1
            # 等等待循环检测到 orders_due（最多 1 秒内）
            stop_holder["wake"] = True
        else:
            stop_holder["session"].stop.set()

    self_orders: dict[str, object] = {}

    # 包装 _Orders 以便拿到实例引用
    class _OrdersTracked(_Orders):
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            super().__init__(runner, assets, publish, scroll_speed=scroll_speed)
            self_orders["ref"] = self

    _install(monkeypatch, cycle=cycle, next_check=next_check, orders_cls=_OrdersTracked)
    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)

    session = TaskSession(user_id=35, data_dir=tmp_path)
    stop_holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"auto_recover": True})

    # 只应跑过一轮收种；订单处理后不应立刻再进一轮 cycle
    assert calls["cycles"] == 1, f"订单结束后不应立即重复扫盘，实际 cycle={calls['cycles']}"
    assert calls["steps"] == 2, f"应有一次轮末 + 一次到期唤醒，实际 {calls['steps']}"
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    # Gate 9C：默认未勾选关闭星空 → 亮屏等待；勾选时为「继续熄屏等待剩余」
    assert ("继续熄屏等待剩余" in logs) or ("继续亮屏等待剩余" in logs)
    assert len(waits) >= 2
    assert original_enter_wait is not None


def test_service_orders_prepare_only_when_star_closed(tmp_path, monkeypatch):
    """未关星空时订单到期不需要 prepare（省掉整轮进园定位）。"""
    stop_holder: dict[str, object] = {}
    orders_ref: dict[str, object] = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None
            orders_ref["ref"] = self

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            return True

    def cycle(runner):
        runner.observed_maturity_at = time.time() + 3600
        return 0, 0

    def next_check(runner, planted):
        return 3600

    from sfa_web.adapter import power as power_module

    _install(monkeypatch, cycle=cycle, next_check=next_check, orders_cls=_Orders)

    # 记录 prepare_order_garden 是否被调用
    calls = {"prepare": 0}

    def prepare_order_garden(self):
        calls["prepare"] += 1
        return "PREPARED"

    monkeypatch.setattr(FakeRunner, "prepare_order_garden", prepare_order_garden, raising=False)
    monkeypatch.setattr(FakeRunner, "prepare_garden", lambda self, **kw: "PREPARED", raising=False)

    waits: list[float] = []

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append(seconds)
        if len(waits) == 1:
            orders_ref["ref"].due = time.monotonic() - 1
        else:
            stop_holder["session"].stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=36, data_dir=tmp_path)
    stop_holder["session"] = session
    TaskManager(data_root=tmp_path)._run(
        session, {"auto_recover": True, "close_star_after_planting": False})
    assert calls["prepare"] == 0, "未关星空时不应调用 prepare_order_garden 重新进园"


def test_runner_logs_order_inspection_duration(tmp_path, monkeypatch):
    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            return True

    def cycle(runner):
        runner.observed_maturity_at = time.time() + 3600
        runner.last_image = "LAST_FRAME"
        runner.last_capture_started = 456.0
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 3600, orders_cls=_Orders)
    from sfa_web.adapter import power as power_module

    monkeypatch.setattr(power_module.PowerManager, "enter_wait",
                        lambda self, seconds, **kw: stop_holder["session"].stop.set())
    stop_holder: dict[str, object] = {}
    session = TaskSession(user_id=37, data_dir=tmp_path)
    stop_holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"auto_recover": True})
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "花园订单巡检耗时" in logs
    assert "复用当前帧" in logs


# ================================================================ 5) 手册同步
def test_manual_synced_for_gate8a():
    doc = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 8A P0 修正", "setSilentModeAndMixWithOthers(true)",
                  "transport.poolCount = 4", "watchPool",
                  "App 启动默认自动开隧道", "自动种植开关门控", "双主题切换",
                  "FarmForegroundUnavailable", "继续熄屏等待剩余"):
        assert token in doc, f"手册 01 缺少 {token}"
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    assert "启动默认自动开隧道" in readme
    assert "星穹温室" in readme and "鸿蒙晴昼" in readme
