"""Gate 12D：唤醒断连即时重连 + 仅订单快路径自动拉起鸿蒙星空。

覆盖 4 个场景：
  1. HDC 命令返回 `Device not founded or connected`（含无 `[Fail]` 前缀）时，
     自动执行 `tconn` 并重试成功；
  2. 唤醒阶段首条命令遇到 `Device not founded or connected` 时，自动 `tconn` 后重跑
     `wakeup` / `swipe` / `aa start`，且 `aa start` 失败时不再假报「唤醒完成」；
  3. 「仅订单到期」快路径下，鸿蒙星空不在前台（或触发 OrderViewUnavailable）时，
     自动复用常规进园方法拉起元服务并恢复订单巡检，不再 10 秒死循环；
  4. 「仅订单到期」快路径下，鸿蒙星空已在前台时，保持跳过地块全盘巡检，不增加多余操作。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from sfa_web.adapter import device as device_module
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.device import Device
from sfa_web.adapter.runner import TaskManager, TaskSession

STAR = "com.atomicservice.6917586830203553346"


# ================================================================ 1) HDC 断连即时重连
def _listening_address():
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    port = sock.getsockname()[1]
    return sock, f"127.0.0.1:{port}"


def _fake_hdc(tmp_path: Path, failure_text: str):
    """第一次 click 返回断连文本（rc=0），tconn 后重试成功。"""
    script = tmp_path / "fake_hdc.sh"
    state = tmp_path / "hdc_state.txt"
    calls = tmp_path / "hdc_calls.txt"
    script.write_text(
        "#!/bin/sh\n"
        "echo \"$@\" >> \"$CALLS\"\n"
        "case \"$*\" in\n"
        "  *tconn*)\n"
        "    touch \"$STATE\"\n"
        "    echo \"[Info]Target is connected, repeat operation\"\n"
        "    exit 0 ;;\n"
        "  *'echo ok'*|*'shell'*'echo'*'ok'*)\n"
        "    echo \"ok\"\n"
        "    exit 0 ;;\n"
        "  *'list targets'*)\n"
        "    echo \"$ADDR\"\n"
        "    exit 0 ;;\n"
        "  *'uitest uiInput click'*)\n"
        "    if [ ! -f \"$STATE\" ]; then\n"
        f"      printf '%s\\n' '{failure_text}'\n"
        "      echo \"ExecuteCommand need connect-key? please confirm a device by help info\" >&2\n"
        "      exit 0\n"
        "    fi\n"
        "    echo \"clicked\"\n"
        "    exit 0 ;;\n"
        "  *)\n"
        "    echo \"ok\"\n"
        "    exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    env = {"CALLS": str(calls), "STATE": str(state), "ADDR": ""}
    return script, calls, env


def _device_with_fake_hdc(tmp_path, script, env, address):
    full_env = dict(env)
    full_env["ADDR"] = address
    device = Device(str(script), "/bin/sh", address, tmp_path, env=full_env)
    device.log = None
    return device


def test_device_reconnects_on_device_not_founded_without_fail_prefix(tmp_path):
    """无 `[Fail]` 前缀的 `Device not founded or connected` 也必须立即 tconn 重试。"""
    sock, address = _listening_address()
    try:
        script, calls, env = _fake_hdc(tmp_path, "Device not founded or connected")
        device = _device_with_fake_hdc(tmp_path, script, env, address)
        device.target = address
        device.screen_size = (1280, 2832)
        notes: list[str] = []
        device.log = notes.append

        result = device.command("shell", "uitest", "uiInput", "click", "1", "2")
        assert result == "clicked"
        text = calls.read_text(encoding="utf-8")
        assert text.count("tconn") == 1
        assert text.count("uitest uiInput click") == 2
        assert any("检测到连接失效，自动重连" in note for note in notes)
    finally:
        sock.close()


def test_device_reconnects_on_device_not_founded_with_fail_prefix(tmp_path):
    sock, address = _listening_address()
    try:
        script, calls, env = _fake_hdc(tmp_path, "[Fail]Device not founded or connected")
        device = _device_with_fake_hdc(tmp_path, script, env, address)
        device.target = address
        result = device.command("shell", "uitest", "uiInput", "click", "3", "4")
        assert result == "clicked"
        text = calls.read_text(encoding="utf-8")
        assert text.count("tconn") == 1
        assert text.count("uitest uiInput click") == 2
    finally:
        sock.close()


def test_connection_loss_hints_cover_variants_case_insensitive():
    for phrase in ("Device not founded or connected",
                   "[Fail]Device not founded or connected",
                   "device not found",
                   "NOT CONNECTED",
                   "ExecuteCommand need connect-key?"):
        assert Device._is_connection_loss(phrase) is True, phrase
    assert Device._is_connection_loss("ok") is False
    assert Device._is_connection_loss("snapshot success") is False


# ================================================================ 2) 唤醒阶段断连重试
class _WakeDevice:
    """假设备：记录命令序列，可让首条 wakeup 失败，并统计 tconn 确认次数。"""

    def __init__(self, *, fail_wakeup: int = 0, aa_output: str = "start ability successfully"):
        self.calls: list[tuple] = []
        self.ensure_calls = 0
        self.fail_wakeup = fail_wakeup
        self.aa_output = aa_output

    def ensure_connected(self) -> bool:
        self.ensure_calls += 1
        self.calls.append(("ensure_connected",))
        return True

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if args[:2] == ("shell", "power-shell") and len(args) > 2 and args[2] == "wakeup":
            if self.fail_wakeup > 0:
                self.fail_wakeup -= 1
                raise RuntimeError(
                    "hdc 命令失败（rc=0，cmd=shell power-shell wakeup，"
                    "stdout=[Fail]Device not founded or connected，"
                    "stderr=[Fail]ExecuteCommand need connect-key?）")
            return ""
        if args[:2] == ("shell", "uitest") and len(args) > 2 and args[2] == "dumpLayout":
            return ""
        if args[:2] == ("shell", "aa") and len(args) > 2 and args[2] == "start":
            return self.aa_output
        return ""

    def swipe(self, box):
        self.calls.append(("swipe",))
        return ""


def _power(device, logs):
    from sfa_web.adapter import power as power_module

    return power_module.PowerManager(device, logs.append)


def test_wake_stage_reconnects_and_reruns_wakeup_swipe_and_star(monkeypatch):
    from sfa_web.adapter import power as power_module

    monkeypatch.setattr(power_module.time, "sleep", lambda *_: None)
    device = _WakeDevice(fail_wakeup=1)
    logs: list[str] = []
    power = _power(device, logs)

    ok = power.wake_and_unlock(star_bundle=STAR)

    assert ok is True
    wakeups = [c for c in device.calls if c[:3] == ("shell", "power-shell", "wakeup")]
    assert len(wakeups) == 2, device.calls
    # 唤醒前 + 首条命令失败后各确认一次 tconn
    assert device.ensure_calls >= 2
    assert any(c == ("swipe",) for c in device.calls)
    aa_calls = [c for c in device.calls if c[:3] == ("shell", "aa", "start")]
    assert len(aa_calls) == 1
    assert any("亮屏命令失败" in line for line in logs)
    assert power.star_launch_ok is True


def test_wake_stage_logs_failure_instead_of_false_complete(monkeypatch):
    from sfa_web.adapter import power as power_module

    monkeypatch.setattr(power_module.time, "sleep", lambda *_: None)
    # 场景 A：aa start 输出含 [Fail] → 不得静默打「唤醒完成」
    device = _WakeDevice(aa_output="[Fail]start ability failed")
    logs: list[str] = []
    power = _power(device, logs)
    power.leave_wait(star_bundle=STAR)
    assert power.star_launch_ok is False
    assert any("未确认拉起" in line for line in logs), logs
    assert not any(line.strip() == "唤醒完成" for line in logs), logs

    # 场景 B：wakeup 持续失败 → 不得报「唤醒完成」
    device2 = _WakeDevice(fail_wakeup=99)
    logs2: list[str] = []
    power2 = _power(device2, logs2)
    power2.leave_wait(star_bundle=STAR)
    assert any("唤醒未完成" in line for line in logs2), logs2
    assert not any(line.strip() == "唤醒完成" for line in logs2), logs2


def test_wake_stage_success_logs_complete(monkeypatch):
    from sfa_web.adapter import power as power_module

    monkeypatch.setattr(power_module.time, "sleep", lambda *_: None)
    device = _WakeDevice()
    logs: list[str] = []
    power = _power(device, logs)
    power.leave_wait(star_bundle=STAR)
    assert any(line.strip() == "唤醒完成" for line in logs), logs
    assert power.star_launch_ok is True


# ================================================================ 3/4) 仅订单快路径
class _Device:
    instances: list = []

    def __init__(self, *args, **kwargs):
        self.stop = kwargs.get("stop")
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        self.foreground: set[str] = {STAR}
        _Device.instances.append(self)

    def connect(self):
        return "127.0.0.1:10002"

    def foreground_bundles(self):
        return set(self.foreground)

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed or (self.stop is not None and self.stop.is_set()):
            raise InterruptedError("停止")
        return "ok"

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None


class _Runner:
    """假 FarmRunner：记录 prepare_order_garden 调用次数。"""

    prepare_calls: list = []

    def __init__(self, *args, **kwargs):
        self.data = Path(args[2])
        self.stop = args[6]
        self.log = args[7]
        self.vision = SimpleNamespace(seedbar_positions=None)
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.pending_phase = None
        self.last_image = None
        self.last_capture_started = None

    def prepare_order_garden(self):
        _Runner.prepare_calls.append("prepare")
        self.last_capture_started = time.monotonic()
        return "PREPARED_FRAME"


def _install_orders(monkeypatch, *, cycle, orders_cls, next_check=None):
    class _Awake:
        def configure(self, enabled, interval):
            pass

        def stop(self):
            pass

    fake_awake = SimpleNamespace(acquire=lambda *a, **k: _Awake(), release=lambda *a: None)
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE=STAR,
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=next_check or (lambda runner, planted: 3600),
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=orders_cls)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_Device))
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: {"auto_recover": True})
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)
    _Device.instances.clear()
    _Runner.prepare_calls.clear()


def _make_orders_cls(*, raise_after_prepare: bool = False):
    try:
        from sfa_web.adapter import core

        orders_mod = core.load("garden_orders")
        unavailable = orders_mod.OrderViewUnavailable
    except Exception:  # noqa: BLE001
        unavailable = RuntimeError

    state = {"steps": 0, "raised": False, "images": []}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.runner = runner
            self.due = 0.0
            self.order_deadlines = []
            self.state = state

        def next_deadline_in(self):
            if self.order_deadlines:
                return self.order_deadlines[0] - time.monotonic()
            return None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            state["steps"] += 1
            state["images"].append(image)
            if (raise_after_prepare and _Runner.prepare_calls and not state["raised"]):
                state["raised"] = True
                raise unavailable("未确认自己的花园。请回到自己的花园并关闭遮挡。")
            if state["steps"] == 1:
                # 首次巡检发现订单很快到期，触发订单唤醒
                self.order_deadlines = [time.monotonic() + 0.05]
            else:
                self.order_deadlines = [time.monotonic() + 3600]
            return True

    return _Orders, state


def _run_with_orders(tmp_path, monkeypatch, *, star_in_foreground: bool,
                     raise_after_prepare: bool = False):
    events: list[str] = []

    def cycle(runner):
        events.append("crop")
        runner.observed_maturity_at = time.time() + 3600
        runner.last_image = "LAST_FRAME"
        runner.last_capture_started = 123.0
        return 0, 0

    orders_cls, state = _make_orders_cls(raise_after_prepare=raise_after_prepare)
    _install_orders(monkeypatch, cycle=cycle, orders_cls=orders_cls)
    # 覆写设备前台集合
    original_init = _Device.__init__

    def patched_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.foreground = {STAR} if star_in_foreground else set()

    monkeypatch.setattr(_Device, "__init__", patched_init)

    from sfa_web.adapter import power as power_module

    holder: dict = {}

    def fake_enter_wait(self, seconds, **kwargs):
        holder["session"].stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=412, data_dir=tmp_path)
    holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    return events, logs, state


def test_order_only_fast_path_launches_star_when_not_foreground(tmp_path, monkeypatch):
    events, logs, state = _run_with_orders(tmp_path, monkeypatch, star_in_foreground=False)

    assert "本次仅订单到期" in logs
    assert "仅订单快路径：鸿蒙星空不在前台" in logs
    # 复用常规进园方法拉起元服务（prepare_order_garden）
    assert len(_Runner.prepare_calls) >= 1
    assert any(image == "PREPARED_FRAME" for image in state["images"]), state["images"]
    # 仍然只跑一轮种地巡检（快路径不触发地块全盘巡检）
    assert events.count("crop") == 1
    # 拉起后订单巡检成功恢复，没有进入 10 秒死循环
    assert "订单到期但本轮未读出新倒计时" not in logs
    assert "本轮订单检查异常" not in logs


def test_order_only_fast_path_recovers_on_order_view_unavailable(tmp_path, monkeypatch):
    events, logs, state = _run_with_orders(tmp_path, monkeypatch, star_in_foreground=False,
                                           raise_after_prepare=True)

    assert "本次仅订单到期" in logs
    # 首次遇到 OrderViewUnavailable → 复用常规进园方法拉起 → 重试成功
    assert state["raised"] is True
    assert len(_Runner.prepare_calls) >= 2, _Runner.prepare_calls
    assert "拉起元服务后重试一次" in logs
    assert "订单到期但本轮未读出新倒计时" not in logs
    assert events.count("crop") == 1


def test_order_only_fast_path_keeps_skip_when_star_already_foreground(tmp_path, monkeypatch):
    events, logs, state = _run_with_orders(tmp_path, monkeypatch, star_in_foreground=True)

    assert "本次仅订单到期" in logs
    assert "跳过地块检测/抽查/倒计时全盘巡检" in logs
    # 已在前台：不调用常规进园/拉起元服务，保持快路径零额外开销
    assert _Runner.prepare_calls == [], _Runner.prepare_calls
    assert "鸿蒙星空不在前台" not in logs
    assert "拉起元服务" not in logs
    # 仍然只跑一轮种地巡检
    assert events.count("crop") == 1
    assert "订单到期但本轮未读出新倒计时" not in logs


# ================================================================ 源码守卫（最小改动边界）
def test_gate12d_source_tokens():
    root = Path(__file__).resolve().parents[1]
    device_src = (root / "adapter" / "device.py").read_text(encoding="utf-8")
    power_src = (root / "adapter" / "power.py").read_text(encoding="utf-8")
    runner_src = (root / "adapter" / "runner.py").read_text(encoding="utf-8")
    for token in ("_is_connection_loss", "ensure_connected", "not connected"):
        assert token in device_src, token
    for token in ("_ensure_connection", "star_launch_ok", "未确认拉起"):
        assert token in power_src, token
    for token in ("ensure_star_foreground_for_orders", "recover_foreground",
                  "仅订单快路径：鸿蒙星空不在前台", "prepare_order_garden"):
        assert token in runner_src, token
    assert device_module is not None and threading is not None
