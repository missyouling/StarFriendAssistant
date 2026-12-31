"""Gate 8E：真双独立长任务保活 + 设置页精修 + 异常退出自动熄屏与自愈（v0.2.7）。

覆盖：
  1. App KeepAlive：音频 / 定位两个独立开关（keep_alive_audio / keep_alive_location）、
     多模式 bgModes 的动态组装与 startBackgroundRunning(context, bgModes, agent)、
     真实定位权限申请 + geoLocationManager 回调心跳计数（不读取/不上报坐标）、
     失败时 toast 真实原因（含错误码）并持久化回弹对应开关；
  2. 设置页：去掉「设置」大标题、42×42 柔和浅底圆角图标返回按钮（ic_back.svg 纯 fill）、
     分组顺序（调试地址 → 后台保活 → 外观主题）；Index 旧配置平滑迁移与即时应用；
  3. 后端：ProbeLandingUnconfirmed 纳入 3 次有限自愈（自愈前通道探针/重连）；
     异常退出 any-failure best-effort 关闭星空（配置允许时）+ suspend 熄屏，
     清理失败不掩盖原始错误；
  4. 版本 0.2.7 / 1000008 与手册 01/02 同步。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
MEDIA = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ================================================================ 后端测试基座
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
        self.connect_calls: list[dict] = []
        RecordingDevice.instances.append(self)

    def connect(self, **kwargs):
        self.connect_calls.append(dict(kwargs))
        self.target = "127.0.0.1:10002"
        return self.target

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed:
            raise InterruptedError("设备已关闭")
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("任务已停止")
        return ""

    def start_star_service(self):
        self.calls.append(("start_star_service",))
        return "ok"

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None

    def swipe(self, _box):
        return ""

    def screenshot(self, *args, **kwargs):
        raise AssertionError("本用例不应截图")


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
        self.settings_provider = kwargs.get("settings_provider")

    def set_phase_hook(self, _hook):
        pass


def _install(monkeypatch, *, cycle, next_check, options=None, device_cls=None):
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

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            return True

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return real_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_Orders)
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=device_cls or RecordingDevice))
    opts = {"crop_name": "粉色初心蕊", "minutes": 15}
    if options is not None:
        opts = options
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: dict(opts))
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)
    RecordingDevice.instances.clear()


def _logs(session: TaskSession) -> str:
    return "\n".join(line["text"] for line in session.tail(0)["lines"])


# ================================================================ 1) ProbeLandingUnconfirmed 自愈
def test_probe_unconfirmed_recovers_with_channel_probe_then_succeeds(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import ProbeLandingUnconfirmed

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise ProbeLandingUnconfirmed(("witness-a", "witness-b"))
        runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": True})
    session = TaskSession(user_id=41, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert attempts["n"] == 3, "两次抽查落点自愈后应成功恢复"
    assert session.status == "stopped"
    device = RecordingDevice.instances[-1]
    probes = [c for c in device.calls if c == ("shell", "echo", "ok")]
    stops = [c for c in device.calls if "force-stop" in c]
    assert len(probes) == 2, f"每次自愈前都应先做通道探针，实际 {device.calls}"
    assert len(stops) == 2, f"每次自愈都应重启星空，实际 {stops}"
    # 先探针后 force-stop
    assert device.calls.index(probes[0]) < device.calls.index(stops[0])
    logs = _logs(session)
    assert "抽查落点未确认" in logs
    assert "自愈前通道检查：通信通道就绪" in logs
    assert "执行安全恢复：重启鸿蒙星空并冷却" in logs


def test_probe_unconfirmed_retries_capped_then_abnormal_exit_suspends(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import ProbeLandingUnconfirmed

    attempts = {"n": 0}

    class DeadChannelDevice(RecordingDevice):
        def command(self, *args, **kwargs):
            if args == ("shell", "echo", "ok"):
                self.calls.append(tuple(args))
                raise RuntimeError("tunnel down")
            return super().command(*args, **kwargs)

    def cycle(runner):
        attempts["n"] += 1
        raise ProbeLandingUnconfirmed(("witness-a", "witness-b"))

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": True})
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=DeadChannelDevice))
    session = TaskSession(user_id=42, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert attempts["n"] == runner_module.RECOVERY_MAX_ATTEMPTS + 1
    assert session.status == "failed"
    assert "ProbeLandingUnconfirmed" in session.error
    device = RecordingDevice.instances[-1]
    stops = [c for c in device.calls if "force-stop" in c]
    suspends = [c for c in device.calls if "suspend" in c]
    assert len(stops) == runner_module.RECOVERY_MAX_ATTEMPTS
    assert len(suspends) == 1, "超限异常退出必须兜底熄屏"
    assert "异常退出清理：已执行熄屏" in _logs(session)


def test_probe_unconfirmed_respects_auto_recover_off(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import ProbeLandingUnconfirmed

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        raise ProbeLandingUnconfirmed(("witness-a", "witness-b"))

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": False})
    session = TaskSession(user_id=43, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert attempts["n"] == 1
    assert session.status == "failed"
    device = RecordingDevice.instances[-1]
    assert [c for c in device.calls if "force-stop" in c] == []
    assert [c for c in device.calls if "suspend" in c], "关闭自愈也必须在异常退出时熄屏"


def test_probe_channel_probe_failure_triggers_reconnect(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import ProbeLandingUnconfirmed

    class FlakyDevice(RecordingDevice):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.probe_failed = False

        def command(self, *args, **kwargs):
            if args == ("shell", "echo", "ok") and not self.probe_failed:
                self.probe_failed = True
                self.calls.append(tuple(args))
                raise RuntimeError("E000004: channel establishing")
            return super().command(*args, **kwargs)

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ProbeLandingUnconfirmed(("witness-a", "witness-b"))
        runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": True}, device_cls=FlakyDevice)
    session = TaskSession(user_id=44, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert session.status == "stopped"
    device = RecordingDevice.instances[-1]
    assert device.connect_calls and device.connect_calls[-1].get("verify_screenshot") is False
    logs = _logs(session)
    assert "自愈前通道检查失败" in logs
    assert "自愈前通道重连成功" in logs


# ================================================================ 2) 异常退出兜底熄屏
def test_abnormal_exit_closes_star_when_allowed_and_suspends(tmp_path, monkeypatch):
    def cycle(runner):
        raise RuntimeError("截图失败")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": False, "close_star_after_planting": True})
    session = TaskSession(user_id=45, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert session.status == "failed"
    assert session.error == "RuntimeError: 截图失败"
    device = RecordingDevice.instances[-1]
    stops = [c for c in device.calls if "force-stop" in c]
    suspends = [c for c in device.calls if "suspend" in c]
    assert len(stops) == 1 and len(suspends) == 1
    assert device.calls.index(stops[0]) < device.calls.index(suspends[0])
    logs = _logs(session)
    assert "异常退出清理：已关闭鸿蒙星空" in logs
    assert "异常退出清理：已执行熄屏" in logs


def test_abnormal_exit_without_close_star_still_suspends(tmp_path, monkeypatch):
    def cycle(runner):
        raise RuntimeError("隧道中断")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": False, "close_star_after_planting": False})
    session = TaskSession(user_id=46, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert session.status == "failed"
    device = RecordingDevice.instances[-1]
    assert [c for c in device.calls if "force-stop" in c] == [], "开关关闭时不得关闭星空"
    assert [c for c in device.calls if "suspend" in c], "异常退出仍应 best-effort 熄屏"


def test_abnormal_cleanup_failure_does_not_mask_original_error(tmp_path, monkeypatch):
    class BrokenDevice(RecordingDevice):
        def command(self, *args, **kwargs):
            if "suspend" in args or "force-stop" in args:
                self.calls.append(tuple(args))
                raise RuntimeError("隧道已彻底断连")
            return super().command(*args, **kwargs)

    def cycle(runner):
        raise ValueError("截图失败")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"auto_recover": False, "close_star_after_planting": True},
             device_cls=BrokenDevice)
    session = TaskSession(user_id=47, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {})

    assert session.status == "failed"
    assert session.error == "ValueError: 截图失败", "清理失败不得覆盖原始异常"
    logs = _logs(session)
    assert "异常退出清理：关闭鸿蒙星空失败" in logs
    assert "异常退出清理：熄屏失败" in logs
    assert "隧道已彻底断连" in logs


def test_device_not_ready_skips_cleanup_to_avoid_zombie_reconnect(tmp_path, monkeypatch):
    # Gate 22A-fix：建连阶段失败时设备不可达，绝不能再发 may-suspend/force-stop
    # 等 hdc 命令触发底层自动重连风暴。
    from sfa_web import reconciler

    reconciler.reset_state()

    class Unconnected(RecordingDevice):
        def connect(self, **kwargs):
            raise RuntimeError("tconn 连接隧道失败")

        def command(self, *args, **kwargs):
            self.calls.append(tuple(args))
            raise AssertionError("建连失败后不得再执行任何设备命令")

    _install(monkeypatch, cycle=lambda runner: (0, 0), next_check=lambda runner, planted: 1,
             options={"auto_recover": False}, device_cls=Unconnected)
    session = TaskSession(user_id=48, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert session.status == "failed"
    assert session.error == "RuntimeError: tconn 连接隧道失败"
    device = RecordingDevice.instances[-1]
    assert device.calls == [], f"建连失败后不应再执行任何命令，实际 {device.calls}"
    assert "连接未建立，跳过关星与熄屏收尾" in _logs(session)
    assert reconciler.backoff_remaining(48) > 0, "异步建连失败必须回写对账器退避"
    reconciler.reset_state()


# ================================================================ 3) App 双独立保活静态校验
def test_harmony_keepalive_dual_independent_switches_and_multimode():
    src = _text(ETS / "service" / "KeepAlive.ets")
    # Gate 8G：GAME 流 + AudioSession 并发混音（不抢焦点），严禁静音模式开关
    assert "STREAM_USAGE_GAME" in src
    assert "CONCURRENCY_MIX_WITH_OTHERS" in src
    assert "activateAudioSession" in src
    assert "deactivateAudioSession" in src
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith(("//", "*", "/*")))
    assert "setSilentModeAndMixWithOthers" not in code
    # 双独立持久化键 + 多模式 bgModes
    for token in ("keep_alive_audio", "keep_alive_location",
                  "const BG_MODE_AUDIO: string = 'audioPlayback';",
                  "const BG_MODE_LOCATION: string = 'location';",
                  "const bgModes: string[] = [];",
                  "bgModes.push(BG_MODE_AUDIO);", "bgModes.push(BG_MODE_LOCATION);",
                  "startBackgroundRunning(context, bgModes, agent)",
                  "static async apply(context: common.UIAbilityContext",
                  "audioActive: boolean = false;", "locationActive: boolean = false;",
                  "failedModes: string = '';", "errorCode: number = 0;"):
        assert token in src, f"KeepAlive.ets 缺少 {token}"
    # 音频稳定路径
    for token in ("SAMPLE_RATE: number = 8000", "DITHER_AMPLITUDE: number = 1",
                  "renderer.setVolume(VOLUME);", "await renderer.start();",
                  "renderer.on('audioInterrupt'", "SAMPLE_RATE_8000"):
        assert token in src, f"KeepAlive.ets 音频路径缺少 {token}"
    # 定位：权限 + 系统开关 + 真实回调 + 状态栏图标依赖的低功耗监听
    for token in ("geoLocationManager.isLocationEnabled()",
                  "abilityAccessCtrl.createAtManager()",
                  "requestPermissionsFromUser(",
                  "APPROXIMATELY_LOCATION", "LOCATION_IN_BACKGROUND",
                  "geoLocationManager.on('locationChange'",
                  "PowerConsumptionScenario.LOW_POWER_CONSUMPTION",
                  "geoLocationManager.off('locationChange')",
                  "locationTicks += 1"):
        assert token in src, f"KeepAlive.ets 定位路径缺少 {token}"
    # 隐私红线：回调不得读取坐标字段
    assert "latitude" not in src and "longitude" not in src
    # 零静默吞错：toast + 自动回弹持久化 + 错误码
    for token in ("promptAction.showToast", "errorCode(error",
                  "SettingsStore.put('keep_alive_audio', false)",
                  "SettingsStore.put('keep_alive_location', false)",
                  "失败（错误码 ' + code + '）"):
        assert token in src, f"KeepAlive.ets 缺少失败回弹/提示 {token}"


def test_harmony_settings_page_refined_and_dual_switches():
    settings = _text(ETS / "view" / "SettingsPage.ets")
    assert "Text('设置')" not in settings, "顶部大标题「设置」必须移除"
    assert "Text('返回')" not in settings, "返回按钮应为纯图标按钮"
    for token in ("@Link keepAliveAudio: boolean;", "@Link keepAliveLocation: boolean;",
                  "onKeepAliveChange: (audio: boolean, location: boolean)",
                  "音频长任务保活", "定位长任务保活", "自动重连隧道",
                  "AppIcon({ kind: 'arrowLeft', iconSize: 22, color: Color2.label })",
                  ".width(40)", ".height(40)",
                  "this.onKeepAliveChange(value, this.keepAliveLocation);",
                  "this.onKeepAliveChange(this.keepAliveAudio, value);"):
        assert token in settings, f"SettingsPage.ets 缺少 {token}"
    assert "keepAliveMode" not in settings, "旧二选一模式控件必须移除"
    # 分组顺序：调试地址 → 音频/定位保活（Gate 10E 外观主题已迁至连接页右上角）
    assert settings.index("调试地址与端口") < settings.index("音频长任务保活")
    assert "外观主题" not in settings
    # 新增/全部 ic_*.svg 纯 fill，无 stroke
    back = _text(MEDIA / "ic_back.svg")
    assert "fill=" in back and "stroke=" not in back
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 13
    for path in svgs:
        content = _text(path)
        assert "stroke=" not in content, f"{path.name} 包含 stroke"
        assert "fill=" in content, f"{path.name} 缺少 fill"


def test_harmony_index_migrates_legacy_and_applies_immediately():
    index = _text(ETS / "pages" / "Index.ets")
    for token in ("keep_alive_schema", "!== 'dual'", "SettingsStore.getBool('keep_alive', true)",
                  "SettingsStore.getString('keep_alive_mode', 'audio')",
                  "SettingsStore.put('keep_alive_audio', this.keepAliveAudio)",
                  "SettingsStore.put('keep_alive_location', this.keepAliveLocation)",
                  "KeepAlive.apply(ctx, audioOn, locationOn)",
                  "onKeepAliveChange: (audioOn: boolean, locationOn: boolean)",
                  "this.applyKeepAlive(audioOn, locationOn);",
                  "KeepAliveStatus"):
        assert token in index, f"Index.ets 缺少 {token}"
    assert "KeepAlive.setMode" not in index
    assert "KeepAlive.start(ctx" not in index
    connect = _text(ETS / "view" / "ConnectTab.ets")
    for token in ("@Prop keepAliveAudio: boolean;", "@Prop keepAliveLocation: boolean;",
                  "KeepAlive.apply(", "this.keepAliveAudio, this.keepAliveLocation",
                  "onKeepAliveState: (audio: boolean, location: boolean)",
                  "promptAction.showToast"):
        assert token in connect, f"ConnectTab.ets 缺少 {token}"
    assert "@Prop keepAlive: boolean;" not in connect


def test_version_0_2_7_and_manuals_synced():
    app = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    assert '"versionCode": 1000032' in app
    assert '"versionName": "0.2.31"' in app
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 8E", "keep_alive_audio", "keep_alive_location",
                  "音频 + 定位", "状态栏定位图标", "不上报", "错误码", "回弹",
                  "keep_alive_mode"):
        assert token in doc1, f"手册 01 缺少 {token}"
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 8E", "ProbeLandingUnconfirmed", "suspend", "异常退出",
                  "熄屏", "通道"):
        assert token in doc2, f"手册 02 缺少 {token}"
