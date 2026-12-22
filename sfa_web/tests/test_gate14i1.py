"""Gate 14I.1（热修）：修复手机避让误判。

真机实测（Mate 80 / API 26）：
  - 熄屏时 `uitest dumpLayout` 仍返回 com.ohos.sceneboard（focused=true），
    旧逻辑据此判为「用户正在使用手机」→ 自动任务被错误避让 180 秒；
  - 同一时刻 `hidumper -s PowerManagerService -a -s` 的 Current State 为 SLEEP，
    `-s 3301` 是其数字别名，且该只读查询不会点亮屏幕；
  - 亮屏且星空助手在前台时前台为 com.mozuiapp.sfa。

修复后双条件判定：仅「真实亮屏（AWAKE）+ 前台含非白名单应用」才避让 180 秒。
本文件覆盖 5 组用例：
  1. 电源状态解析（AWAKE / INACTIVE / SLEEP / DOZE / AOD、解析失败、命令异常、注入式夹具）；
  2. 前台白名单（桌面 / 系统 UI / 锁屏 / 桌面别名 / 星空助手 / 星空元服务 → 不避让；
     非白名单应用或白名单+非白名单混合 → 避让）；
  3. 熄屏回归（复现 14I 误判场景：熄屏布局 + sceneboard → 不避让；同布局亮屏 → 仍不避让）；
  4. 检测失败不卡死（电源/前台探测异常均 fail-open，wait_for_turn 立即放行不等待）；
  5. HDC 白名单放行 PowerManagerService / 3301 只读查询，其它 hidumper 目标仍拦截。
"""
from __future__ import annotations

import pytest
from sfa_web import device_guard
from sfa_web.farm_core.hdc_guard import HdcCommandBlockedError, validate_hdc_args

STAR = "com.atomicservice.6917586830203553346"
WEB_APP = "com.mozuiapp.sfa"


@pytest.fixture(autouse=True)
def _reset_guard_state():
    device_guard.reset_leases()
    yield
    device_guard.reset_leases()


# 真机原始输出（节选，保持行结构与真实 hidumper 一致）
REAL_POWER_DUMP = """
-------------------------------[ability]-------------------------------


----------------------------------PowerManagerService----------------------------------
POWER STATE DUMP:
Current State: {state}  Reason: 12  Time: 157363441
ScreenOffTime: Timeout=30000ms
DUMP DETAILS:
Last Screen On: 157355962
Last Screen Off: 157363440
Last SuspendDevice: 157363440
Last WakeupDevice: 157355960
"""


class _PowerFakeDevice:
    """带 command() 的假设备：返回真实格式的电源状态输出，并可记录调用参数。"""

    def __init__(self, bundles=None, power="AWAKE", *, command_error=None, output=None):
        self.bundles = set(bundles or set())
        self.power = power
        self.command_error = command_error
        self.output = output
        self.command_args = []
        self.command_timeouts = []
        self.foreground_calls = 0

    def command(self, *args, timeout=None, check_output=True):
        self.command_args.append(tuple(str(a) for a in args))
        self.command_timeouts.append(timeout)
        self.command_check_output = check_output
        if self.command_error is not None:
            raise self.command_error
        if self.output is not None:
            return self.output
        return REAL_POWER_DUMP.format(state=self.power)

    def foreground_bundles(self):
        self.foreground_calls += 1
        return set(self.bundles)


class _InjectedFakeDevice:
    """只提供注入式 screen_power_state() 的假设备（不实现 command）。"""

    def __init__(self, bundles=None, power="AWAKE"):
        self.bundles = set(bundles or set())
        self.power = power

    def screen_power_state(self):
        return self.power

    def foreground_bundles(self):
        return set(self.bundles)


class _SeqDevice:
    """按顺序返回电源状态，用来验证 wait_for_turn 的复查流程。"""

    def __init__(self, powers, bundles):
        self._powers = list(powers)
        self._bundles = list(bundles)
        self._index = 0

    def screen_power_state(self):
        return self._powers[min(self._index, len(self._powers) - 1)]

    def foreground_bundles(self):
        value = self._bundles[min(self._index, len(self._bundles) - 1)]
        self._index += 1
        return set(value)


# ================================================================ 1) 电源状态解析
def test_screen_power_state_parses_real_dump_and_uses_readonly_query():
    dev = _PowerFakeDevice(bundles={"com.tencent.mm"}, power="AWAKE")
    assert device_guard.screen_power_state(dev) == "AWAKE"
    # 参数必须是只读的 PowerManagerService 查询（会被 hdc_guard 校验）
    assert dev.command_args == [("shell", "hidumper", "-s", "PowerManagerService", "-a", "-s")]
    assert dev.command_timeouts == [device_guard.POWER_DUMP_TIMEOUT]
    assert dev.command_check_output is False  # 只看硬失败，不被 dump 里的 Failure: 误导

    for state in ("INACTIVE", "SLEEP", "DOZE", "AOD", "FREEZE"):
        fake = _PowerFakeDevice(bundles={"com.tencent.mm"}, power=state)
        assert device_guard.screen_power_state(fake) == state
        # 非 AWAKE：即使前台曾是微信也绝不判成 user
        got = device_guard.probe_device(fake, STAR)
        assert got[0] == "locked"
        assert state in got[1]

    # 大小写 / 脏输出容错
    assert device_guard.screen_power_state(
        _PowerFakeDevice(output="\n Current State:   awake \n")) == "AWAKE"
    # 解析失败 / 命令异常 → 空串
    assert device_guard.screen_power_state(_PowerFakeDevice(output="no such field")) == ""
    assert device_guard.screen_power_state(
        _PowerFakeDevice(command_error=TimeoutError("hdc 命令超时"))) == ""
    assert device_guard.screen_power_state(None) == ""
    # 注入式夹具优先（测试用），不被 command 覆盖
    injected = _InjectedFakeDevice(bundles={"com.tencent.mm"}, power="SLEEP")
    assert device_guard.screen_power_state(injected) == "SLEEP"
    # AWAKE 才继续看前台，且必须真的读了前台布局
    awake = _PowerFakeDevice(bundles={"com.tencent.mm"}, power="AWAKE")
    state, detail = device_guard.probe_device(awake, STAR)
    assert state == "user" and "com.tencent.mm" in detail
    assert awake.foreground_calls == 1


# ================================================================ 2) 前台白名单
@pytest.mark.parametrize("bundle", [
    "com.ohos.sceneboard",
    "com.ohos.sceneboard.desktop",
    "com.ohos.systemui",
    "com.huawei.hmos.screenlock",
    "com.ohos.launcher",
    WEB_APP,
    STAR,
])
def test_whitelisted_foreground_does_not_defer(bundle):
    dev = _PowerFakeDevice(bundles={bundle}, power="AWAKE")
    state, detail = device_guard.probe_device(dev, STAR)
    if bundle == STAR:
        assert state == "star" and detail == STAR
    else:
        assert state == "idle" and bundle in detail
    assert device_guard.wake_defer(dev, 1, STAR) is None


def test_non_whitelist_or_mixed_foreground_defers(monkeypatch):
    monkeypatch.setattr(device_guard, "defer_seconds", lambda: 180)
    # 纯粹的非白名单应用
    dev = _PowerFakeDevice(bundles={"com.tencent.mm"}, power="AWAKE")
    info = device_guard.wake_defer(dev, 1, STAR)
    assert info is not None
    assert info[0] == 180
    assert "检测到手机正在使用中（当前前台：com.tencent.mm）" in info[1]
    assert "延后 180 秒后复查" in info[1] and "避让" in info[2]

    # 白名单 + 非白名单混合：仍算用户正在使用（把非白名单部分写进日志）
    mixed = _PowerFakeDevice(bundles={"com.tencent.mm", "com.ohos.sceneboard"}, power="AWAKE")
    state, detail = device_guard.probe_device(mixed, STAR)
    assert state == "user"
    assert "com.tencent.mm" in detail and "com.ohos.sceneboard" in detail
    info = device_guard.wake_defer(mixed, 1, STAR)
    assert info is not None and "com.tencent.mm" in info[1]

    # 白名单常量完整性：6 个硬件/系统包名 + 桌面别名 + 星空元服务都必须在内
    for required in ("com.ohos.sceneboard", "com.ohos.systemui", "com.huawei.hmos.screenlock",
                     "com.ohos.launcher", WEB_APP, STAR):
        assert required in device_guard.FOREGROUND_WHITELIST
    assert "com.tencent.mm" not in device_guard.FOREGROUND_WHITELIST


# ================================================================ 3) 熄屏回归（14I 误判场景）
def test_screen_off_sceneboard_no_longer_misjudged_as_user():
    """复现 Gate 14I 线上误判：熄屏时 dumpLayout 返回 sceneboard（focused=true）。

    真机取样（Mate 80）：熄屏 → Current State: SLEEP + 前台 com.ohos.sceneboard。
    修复前会被判成 user → 避让 180 秒；修复后必须放行。
    """
    off = _PowerFakeDevice(bundles={"com.ohos.sceneboard"}, power="SLEEP")
    assert device_guard.probe_device(off, STAR)[0] == "locked"
    assert device_guard.wake_defer(off, 3, STAR) is None

    # 熄屏 + 仍是桌面别名 / 系统 UI：同样不避让
    for power in ("INACTIVE", "SLEEP", "DOZE", "AOD"):
        for bundle in ("com.ohos.sceneboard", "com.ohos.sceneboard.desktop", "com.ohos.systemui"):
            dev = _PowerFakeDevice(bundles={bundle}, power=power)
            assert device_guard.wake_defer(dev, 3, STAR) is None

    # 亮屏 + 桌面（用户按 Home 回到桌面）：白名单 → 不避让
    home = _PowerFakeDevice(bundles={"com.ohos.sceneboard"}, power="AWAKE")
    assert device_guard.probe_device(home, STAR)[0] == "idle"
    assert device_guard.wake_defer(home, 3, STAR) is None

    # 亮屏 + 星空助手（用户打开 App）→ 不避让
    app = _PowerFakeDevice(bundles={WEB_APP}, power="AWAKE")
    assert device_guard.wake_defer(app, 3, STAR) is None

    # 对照：亮屏 + 微信 → 必须避让（用户确实在别的应用里）
    chat = _PowerFakeDevice(bundles={"com.tencent.mm"}, power="AWAKE")
    assert device_guard.wake_defer(chat, 3, STAR) is not None


# ================================================================ 4) 检测失败不卡死
def test_probe_failures_fail_open_and_never_stall():
    # 电源查询抛错 / 输出无法解析 / 无 command 能力 → unknown，不避让
    for dev in (
        _PowerFakeDevice(bundles={"com.tencent.mm"}, command_error=RuntimeError("hdc timeout")),
        _PowerFakeDevice(bundles={"com.tencent.mm"}, output="garbage"),
        _InjectedFakeDevice(bundles={"com.tencent.mm"}, power=""),
        object(),
        None,
    ):
        state, _detail = device_guard.probe_device(dev, STAR)
        assert state == "unknown"
        assert device_guard.wake_defer(dev, 1, STAR) is None

    # 电源正常但前台探测异常 → 锁屏错误归 locked / 其它归 unknown，均不避让
    class _BoomDevice(_PowerFakeDevice):
        def foreground_bundles(self):
            raise RuntimeError("hdc 命令超时 25s：uitest dumpLayout")

    class _LockDevice(_PowerFakeDevice):
        def foreground_bundles(self):
            raise RuntimeError("设备处于锁屏状态")

    assert device_guard.wake_defer(_BoomDevice(power="AWAKE"), 1, STAR) is None
    assert device_guard.probe_device(_LockDevice(power="AWAKE"), STAR)[0] == "locked"
    assert device_guard.wake_defer(_LockDevice(power="AWAKE"), 1, STAR) is None

    # 前台空集合 → unknown（不避让）
    empty = _InjectedFakeDevice(bundles=set(), power="AWAKE")
    assert device_guard.probe_device(empty, STAR)[0] == "unknown"
    assert device_guard.wake_defer(empty, 1, STAR) is None

    # wait_for_turn：探测失败时立即放行，不进入任何等待
    class _Stop:
        def __init__(self):
            self.calls = []

        def is_set(self):
            return False

        def wait(self, seconds):
            self.calls.append(seconds)
            return False

    class _Session:
        def __init__(self):
            self.stop = _Stop()
            self.phase = "running"
            self.message = ""
            self.wake_at = 0

    session = _Session()
    ok = device_guard.wait_for_turn(
        _PowerFakeDevice(bundles={"com.tencent.mm"}, command_error=RuntimeError("hdc 挂了")),
        9, STAR, session)
    assert ok is True
    assert session.stop.calls == []
    assert session.phase == "running"


def test_wait_for_turn_resumes_once_screen_turns_off(monkeypatch):
    """真实误判场景闭环：首次亮屏+微信→避让；复查时屏幕已熄（SLEEP）→ 立即恢复任务。"""
    stop_calls = []

    class _Stop:
        def is_set(self):
            return False

        def wait(self, seconds):
            stop_calls.append(seconds)
            return False

    class _Session:
        def __init__(self):
            self.stop = _Stop()
            self.logs = []
            self.phase = ""
            self.message = ""
            self.wake_at = 0

        def log(self, text):
            self.logs.append(text)

    monkeypatch.setattr(device_guard, "defer_seconds", lambda: 180)
    dev = _SeqDevice(powers=["AWAKE", "SLEEP"],
                     bundles=[{"com.tencent.mm"}, {"com.ohos.sceneboard"}])
    session = _Session()
    assert device_guard.wait_for_turn(dev, 5, STAR, session, logger=session.log) is True
    assert stop_calls == [180]
    assert any("com.tencent.mm" in line and "避让" in line for line in session.logs)
    assert session.wake_at == 0


# ================================================================ 5) HDC 白名单
@pytest.mark.parametrize("args", [
    ("shell", "hidumper", "-s", "PowerManagerService", "-a", "-s"),
    ("shell", "hidumper", "-s", "3301", "-a", "-s"),
    ("shell", "hidumper", "-s", "WindowManagerService", "-a", "-a"),
])
def test_hdc_whitelist_allows_power_and_window_dump(args):
    assert validate_hdc_args(args, user_id=1) == args


@pytest.mark.parametrize("args", [
    ("shell", "hidumper", "-s", "DisplayManagerService", "-a", "-a"),
    ("shell", "hidumper", "-s", "AccountManagerService", "-a", "-s"),
    ("shell", "hidumper", "-s", "PowerManagerService", "-a", "-a"),
    ("shell", "hidumper", "-ls"),
    ("shell", "hidumper", "-s", "PowerManagerService", "-a", "-s; rm -rf /"),
])
def test_hdc_whitelist_still_blocks_other_hidumper(args):
    with pytest.raises(HdcCommandBlockedError):
        validate_hdc_args(args, user_id=1)


def test_device_guard_power_probe_passes_hdc_guard():
    """device_guard 实际使用的查询参数必须能通过 Deny-by-Default 白名单。"""
    assert validate_hdc_args(device_guard.POWER_DUMP_ARGS, user_id=1) == device_guard.POWER_DUMP_ARGS
    dev = _PowerFakeDevice(bundles={"com.tencent.mm"})
    device_guard.probe_device(dev, STAR)
    assert validate_hdc_args(dev.command_args[0], user_id=1) == dev.command_args[0]
