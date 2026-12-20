"""Gate 9D：不死鸟三层兜底自愈 + 作物/订单双倒计时引擎（60 秒免熄屏）+ 订单识别 CPU 热点优化。

覆盖：
  1. 第一层：批量后覆盖页（is_garden_frame=False）最多 2 次 Back 回园，零重启继续本轮；
     回园失败返回 None 交给上层自愈；
  2. 第二层：PostBatchGardenUnavailable 等页面/识别/批次异常统一纳入 auto_recover，
     自愈前清理 farm_pending.json 并重启星空（不重放旧批次）；
  3. 第三层：成功一轮清零连续自愈计数；连续 3 次失败后通道探针在线 → 180 秒退避续跑，
     通道探针失败（隧道彻底断联）才退出任务；
  4. 多订单各自 deadline 升序去重、自动剔除过期；仅订单到期唤醒且作物 > 60 秒时
     完全跳过种地巡检；剩余 ≤ 60 秒免关星空免熄屏原地连做，> 60 秒才按开关熄屏；
  5. 订单识别热点：home_layout 先查主页控件跳过面板全搜；尺度缓存持久化到用户目录
     （容器重启不丢冷启动）；气泡快路径命中即返回且不降低阈值；
  6. 手册 02 / 03 / 05 同步。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _farm():
    from sfa_web.adapter import core

    return core.load("farm")


def _orders_module():
    from sfa_web.adapter import core

    return core.load("garden_orders")


# ================================================================ 1) Back 回园（第一层）
class _FakeVision:
    def __init__(self, *, garden_frames, basket=0.0, bar=0.0, clock=0.0):
        self.garden_frames = list(garden_frames)
        self.basket = basket
        self.bar = bar
        self.clock = clock
        self.calls = 0

    def bgr(self, _image):
        return np.zeros((1920, 852, 3), dtype=np.uint8)

    def is_garden_frame(self, _frame):
        self.calls += 1
        if not self.garden_frames:
            return False
        return bool(self.garden_frames.pop(0))

    def overlay_scores(self, _image, normalized_frame=None):
        return self.basket, self.bar

    def seedbar_visible(self, _image, normalized_frame=None):
        return self.bar >= .72

    def countdown_popup_score(self, _image, normalized_frame=None):
        return self.clock


class _FakeDevice:
    def __init__(self, *, foreground=None):
        self.foreground = set(foreground or {_farm().STAR_BUNDLE})
        self.calls: list[tuple] = []

    def foreground_bundles(self):
        return set(self.foreground)


def _back_runner(*, garden_frames, foreground=None, screens=None):
    farm = _farm()
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = Path("/tmp")
    runner.stop = threading.Event()
    logs: list[str] = []
    runner.log = logs.append
    # 让 isinstance(runner.vision, FarmVision) 成立：用真实 FarmVision 的轻量替身类
    class _V(_FakeVision, farm.FarmVision):
        def __init__(self, **kwargs):
            _FakeVision.__init__(self, **kwargs)
    runner.vision = _V(garden_frames=garden_frames)
    runner.device = _FakeDevice(foreground=foreground)
    images = list(screens or [Image.new("RGB", (852, 1920), (1, 2, 3)) for _ in range(4)])
    runner.transition_screenshot = lambda **kwargs: images.pop(0)
    runner.garden_input = lambda points, *args, **kwargs: runner.device.calls.append(("garden_input",) + args)
    runner.wait = lambda _seconds: None
    return runner, logs


def test_back_layer_recovers_overlay_page_within_two_attempts():
    """覆盖页（探索日志等）→ 第 2 次 Back 回到花园 → 返回新截图并记录日志。"""
    runner, logs = _back_runner(garden_frames=[False, False, True])
    image = Image.new("RGB", (852, 1920), (1, 2, 3))
    recovered = runner.recover_garden_with_back(image, "收获")
    assert recovered is not None
    backs = [c for c in runner.device.calls if "Back" in c]
    assert len(backs) == 2
    assert any("第 1/2 次系统返回键" in line for line in logs)
    assert any("第 2/2 次系统返回键" in line for line in logs)
    assert any("已用 Back 返回自己的花园" in line for line in logs)


def test_back_layer_bounded_and_returns_none_when_still_not_garden():
    runner, logs = _back_runner(garden_frames=[False, False, False, False])
    image = Image.new("RGB", (852, 1920), (1, 2, 3))
    assert runner.recover_garden_with_back(image, "播种") is None
    backs = [c for c in runner.device.calls if "Back" in c]
    assert len(backs) == 2, "最多 2 次 Back，绝不无限连点"


def test_back_layer_requires_star_foreground_and_skips_known_panels():
    runner, logs = _back_runner(garden_frames=[False, True], foreground={"com.example.other"})
    image = Image.new("RGB", (852, 1920), (1, 2, 3))
    assert runner.recover_garden_with_back(image, "收获") is None
    assert runner.device.calls == [], "非星空前台不得发送 Back"
    # 看到收获篮/作物栏/倒计时面板时不是覆盖页，不发送 Back
    runner2, _ = _back_runner(garden_frames=[False, True])
    runner2.vision.basket = 0.95
    assert runner2.recover_garden_with_back(image, "收获") is None
    assert runner2.device.calls == []


def test_inspect_batch_uses_back_recovery_before_post_batch_error(tmp_path):
    farm = _farm()

    class _V(_FakeVision, farm.FarmVision):
        def __init__(self, **kwargs):
            _FakeVision.__init__(self, **kwargs)

    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.stop = threading.Event()
    logs: list[str] = []
    runner.log = logs.append
    runner.vision = _V(garden_frames=[False, True])
    runner.device = _FakeDevice()
    runner.pending_phase = "收获"
    runner.transition_screenshot = lambda **kwargs: Image.new("RGB", (852, 1920), (5, 5, 5))
    runner.garden_input = lambda points, *args, **kwargs: runner.device.calls.append(("garden_input",) + args)
    runner.wait = lambda _seconds: None
    calls = {"n": 0}

    def first_fails(image, batch, *, receipt_confirmed=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise farm.PostBatchGardenUnavailable(batch, "覆盖页")
        return "recovered-frame"

    sample_calls = {"n": 0}

    def samples(image, batch, **kwargs):
        sample_calls["n"] += 1
        if sample_calls["n"] == 1:
            raise farm.PostBatchGardenUnavailable(batch, "覆盖页")
        return "empty", image, None

    runner.inspect_batch_samples = samples
    recovered = runner.inspect_batch(Image.new("RGB", (852, 1920), (1, 1, 1)), "收获")
    assert recovered is not None
    assert any("Back" in line for line in logs)


# ================================================================ 2) runner 恢复测试基座
class _Device:
    instances: list = []

    def __init__(self, *args, **kwargs):
        self.stop = kwargs.get("stop")
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        _Device.instances.append(self)

    def connect(self):
        return "127.0.0.1:10002"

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
    def __init__(self, *args, **kwargs):
        self.data = Path(args[2])
        self.stop = args[6]
        self.log = args[7]
        self.vision = SimpleNamespace(seedbar_positions=None)
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.pending_phase = None


def _install(monkeypatch, *, cycle, next_check, options=None, orders_cls=None,
             device_cls=None, awake_cfg=None):
    awake_cfg = awake_cfg if awake_cfg is not None else []

    class _Awake:
        def configure(self, enabled, interval):
            awake_cfg.append((enabled, interval))

        def stop(self):
            pass

    fake_awake = SimpleNamespace(acquire=lambda *a, **k: _Awake(), release=lambda *a: None)

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = 0.0
            self.steps = []

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            self.steps.append((manual, can_submit()))
            return True

    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=next_check,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=orders_cls or _Orders)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=device_cls or _Device))
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: dict(options or {}))
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)
    _Device.instances.clear()
    return awake_cfg


def _logs(session):
    return "\n".join(line["text"] for line in session.tail(0)["lines"])


# ================================================================ 3) 第二层：统一自愈 + 清 pending
def test_post_batch_error_recovers_clears_pending_and_restarts_star(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import PostBatchGardenUnavailable

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PostBatchGardenUnavailable("收获", "覆盖页")
        runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 1, options={"auto_recover": True})
    session = TaskSession(user_id=401, data_dir=tmp_path)
    pending = tmp_path / "farm_pending.json"
    pending.write_text(json.dumps({"phase": "收获", "crop": "粉色初心蕊",
                                   "started_at": time.time(),
                                   "fingerprint": "a" * 64, "size": [1280, 2832],
                                   "grid": [[0, 0]]}), encoding="utf-8")
    monkeypatch.setattr(TaskManager, "_farm_options",
                        lambda self, _uid: {"crop_name": "粉色初心蕊", "minutes": 15,
                                            "auto_recover": True})
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert attempts["n"] == 2 and session.status == "stopped"
    assert not pending.exists(), "自愈重启前必须清理卡死的 farm_pending.json"
    device = _Device.instances[-1]
    stops = [c for c in device.calls if "force-stop" in c]
    assert len(stops) == 1
    logs = _logs(session)
    assert "批量后花园不可用" in logs
    assert "已清理卡死的待确认批次记录" in logs
    assert "执行安全恢复：重启鸿蒙星空并冷却" in logs


def test_farm_batch_conflict_and_needs_review_are_recoverable(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import FarmBatchConflict, FarmNeedsReview

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise FarmBatchConflict("抽查不一致")
        if attempts["n"] == 2:
            raise FarmNeedsReview("需要复查")
        runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 1, options={"auto_recover": True})
    session = TaskSession(user_id=402, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    assert attempts["n"] == 3 and session.status == "stopped"
    device = _Device.instances[-1]
    assert len([c for c in device.calls if "force-stop" in c]) == 2


def test_manual_stop_and_fatal_config_never_recover(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import FarmStopped, SeedBarUnavailable

    attempts = {"n": 0}

    def stop_cycle(runner):
        attempts["n"] += 1
        raise FarmStopped("已暂停。")

    _install(monkeypatch, cycle=stop_cycle, next_check=lambda r, p: 1, options={"auto_recover": True})
    session = TaskSession(user_id=403, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    assert attempts["n"] == 1 and session.status == "failed"
    assert _Device.instances[-1].calls == [] or not any(
        "force-stop" in c for c in _Device.instances[-1].calls)

    attempts["n"] = 0

    def fatal_cycle(runner):
        attempts["n"] += 1
        raise SeedBarUnavailable("缺少种子模板")

    _install(monkeypatch, cycle=fatal_cycle, next_check=lambda r, p: 1, options={"auto_recover": True})
    session2 = TaskSession(user_id=404, data_dir=tmp_path / "s2")
    TaskManager(data_root=tmp_path)._run(session2, {"address": "127.0.0.1:10002"})
    assert attempts["n"] == 1 and session2.status == "failed"


# ================================================================ 4) 第三层：计数清零 / 退避续跑
def test_success_resets_consecutive_recovery_counter(tmp_path, monkeypatch):
    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        # 失败、失败、成功、失败、失败、成功：每次成功都清零，永不触发退避
        if attempts["n"] in (1, 2, 4, 5):
            raise RuntimeError("页面异常")
        if attempts["n"] == 6:
            runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 1, options={"auto_recover": True})
    session = TaskSession(user_id=405, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    assert attempts["n"] == 6 and session.status == "stopped"
    assert "退避等待" not in _logs(session)


def test_three_failures_with_tunnel_online_backoff_then_continue(tmp_path, monkeypatch):
    attempts = {"n": 0}
    clock = {"t": 0.0}

    class _FakeEvent(threading.Event):
        def wait(self, timeout=None):
            clock["t"] += float(timeout or 0)
            return self.is_set()

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] == 5:
            # 3 次失败 → 退避 → 第 4 次再失败（计数已重置）→ 第 5 次成功
            runner.stop.set()
            return 0, 0
        raise RuntimeError("持续页面异常")

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 1,
             options={"auto_recover": True, "close_star_after_planting": True})
    session = TaskSession(user_id=406, data_dir=tmp_path)
    session.stop = _FakeEvent()
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert attempts["n"] == 5 and session.status == "stopped"
    logs = _logs(session)
    assert "通道探针正常（隧道在线）" in logs
    assert "180 秒退避等待" in logs
    assert "退避结束，重置连续自愈计数，继续检查" in logs
    device = _Device.instances[-1]
    # 退避前按开关关闭星空并熄屏
    assert any("force-stop" in c for c in device.calls)
    assert any("suspend" in c for c in device.calls)
    # 退避时长达到 180 秒（加上三次冷却与等待）
    assert clock["t"] >= 180.0


def test_three_failures_with_tunnel_offline_exits(tmp_path, monkeypatch):
    attempts = {"n": 0}

    class _DeadChannel(_Device):
        def command(self, *args, **kwargs):
            if args == ("shell", "echo", "ok"):
                self.calls.append(tuple(args))
                raise RuntimeError("tunnel down")
            return super().command(*args, **kwargs)

    def cycle(runner):
        attempts["n"] += 1
        raise RuntimeError("页面异常")

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 1,
             options={"auto_recover": True}, device_cls=_DeadChannel)
    session = TaskSession(user_id=407, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    assert attempts["n"] == runner_module.RECOVERY_MAX_ATTEMPTS + 1
    assert session.status == "failed"
    assert "隧道已彻底断联" in _logs(session)


# ================================================================ 5) 多订单 deadlines 与双倒计时
def test_garden_orders_deadlines_sorted_dedup_and_prunes_expired(tmp_path):
    mod = _orders_module()
    orders = mod.GardenOrders.__new__(mod.GardenOrders)
    orders.order_deadlines = []
    orders.due = 0.0
    now = time.monotonic()
    orders._set_deadlines([now + 120, now + 30, now + 30, now - 5, now + 60])
    assert orders.order_deadlines == [now + 30, now + 60, now + 120]
    assert orders.due == orders.order_deadlines[0]
    assert abs(orders.next_deadline_in() - (orders.order_deadlines[0] - time.monotonic())) < 0.5
    orders._merge_deadline(now + 45)
    assert orders.order_deadlines[1] == now + 45
    # 过期自动剔除
    orders._set_deadlines([now - 1, now - 0.5])
    assert orders.deadlines() == []
    assert orders.next_deadline_in() is None


def test_scan_rows_reads_per_order_deadlines(tmp_path):
    mod = _orders_module()
    orders = mod.GardenOrders.__new__(mod.GardenOrders)
    orders.order_deadlines = []
    orders.due = 0.0
    orders.scroll = lambda frame, direction: (frame, 0)
    orders.vision = SimpleNamespace(
        rows=lambda frame: [(800, "refreshing"), (1100, "refreshing"), (1400, "submit")],
    )
    orders.read_row_timer = lambda frame, y: 600 if y == 800 else 300
    count, _frame = orders.scan_rows("frame")
    assert (count.ready, count.refreshing) == (1, 2)
    assert len(orders._scan_deadlines) == 2
    assert orders._scan_deadlines[1] < orders._scan_deadlines[0]


def test_order_only_wake_skips_crop_inspection(tmp_path, monkeypatch):
    events: list[str] = []
    orders_ref: dict = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = 0.0
            self.order_deadlines = []
            orders_ref["ref"] = self
            self.steps = 0

        def next_deadline_in(self):
            if self.order_deadlines:
                return self.order_deadlines[0] - time.monotonic()
            return None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            self.steps += 1
            events.append("orders")
            if self.steps == 1:
                # 首次巡检发现订单很快到期（0.05 秒后），远早于作物 3600 秒
                self.order_deadlines = [time.monotonic() + 0.05]
            else:
                # 订单提交/刷新后读出新的倒计时
                self.order_deadlines = [time.monotonic() + 3600]
            return True

    def cycle(runner):
        events.append("crop")
        runner.observed_maturity_at = time.time() + 3600
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 3600,
             options={"auto_recover": True}, orders_cls=_Orders)
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)

    from sfa_web.adapter import power as power_module

    waits: list[float] = []

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append(seconds)
        holder["session"].stop.set()

    holder: dict = {}
    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=408, data_dir=tmp_path)
    holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    logs = _logs(session)
    assert "本次仅订单到期" in logs
    assert "跳过地块检测/抽查/倒计时全盘巡检" in logs
    # 订单到期只跑订单，不再跑第二次种地 cycle
    assert events.count("crop") == 1
    assert orders_ref["ref"].steps >= 2


def test_stay_awake_within_sixty_seconds_never_closes_star_or_suspends(tmp_path, monkeypatch):
    orders_ref: dict = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = 0.0
            self.order_deadlines = []
            orders_ref["ref"] = self

        def next_deadline_in(self):
            return None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            return True

    runs = {"n": 0}

    def cycle(runner):
        runs["n"] += 1
        runner.observed_maturity_at = time.time() + 40
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 40,
             options={"auto_recover": True, "close_star_after_planting": True},
             orders_cls=_Orders)
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)

    from sfa_web.adapter import power as power_module

    waits: list[float] = []

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append(seconds)

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=409, data_dir=tmp_path)
    threading.Timer(0.2, session.stop.set).start()
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = _Device.instances[-1]
    assert waits == [], "≤60 秒不得进入熄屏等待"
    assert [c for c in device.calls if "suspend" in c] == []
    assert [c for c in device.calls if "force-stop" in c] == []
    logs = _logs(session)
    assert "距离下次作物仅剩" in logs and "保持亮屏原地等待，不关星空不熄屏" in logs
    assert runs["n"] >= 1


def test_wait_over_sixty_seconds_respects_close_star_switch(tmp_path, monkeypatch):
    runs = {"n": 0}

    def cycle(runner):
        runs["n"] += 1
        runner.observed_maturity_at = time.time() + 300
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda r, p: 300,
             options={"auto_recover": True, "close_star_after_planting": True})

    from sfa_web.adapter import power as power_module

    original = power_module.PowerManager.enter_wait

    def fake_enter_wait(self, seconds, **kwargs):
        original(self, seconds, **kwargs)
        session.stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=410, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    device = _Device.instances[-1]
    assert [c for c in device.calls if "force-stop" in c], ">60 秒且勾选关星空 → 关星空"
    assert [c for c in device.calls if "suspend" in c], ">60 秒 → 熄屏等待"
    assert "保持亮屏原地等待" not in _logs(session)


# ================================================================ 6) 订单识别热点优化
def _vision(cache_path=None):
    mod = _orders_module()
    return mod.OrderVision(ROOT / "sfa_web" / "assets" / "orders", cache_path=cache_path)


def test_scale_cache_persists_across_instances(tmp_path):
    mod = _orders_module()
    cache = tmp_path / "order_scale_cache.json"
    image = Image.open(FIXTURES / "garden_caravan.jpg").convert("RGB")
    frame = mod.OrderVision.frame(image)
    vision = _vision(cache)
    assert vision.home_layout(frame) is not None
    state, _ = vision.bubble(frame)
    assert state == "timer"
    assert cache.is_file(), "尺度缓存必须持久化到用户目录"
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert any(key.endswith("|timer") for key in saved)
    # 新实例（模拟容器重启）加载持久化缓存后直接走快路径
    warm = _vision(cache)
    assert warm._scale_cache, "新实例应加载持久化尺度缓存"
    started = time.perf_counter()
    assert warm.home_layout(frame) is not None
    assert warm.bubble(frame)[0] == "timer"
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5, f"持久化缓存热路径应显著快于冷启动，实际 {elapsed:.2f}s"


def test_home_layout_skips_panel_full_search_when_home_controls_match():
    mod = _orders_module()
    vision = _vision()
    image = Image.open(FIXTURES / "garden_caravan.jpg").convert("RGB")
    frame = mod.OrderVision.frame(image)
    calls = {"panel": 0}
    original = vision.detect_panel

    def counting(fr):
        calls["panel"] += 1
        return original(fr)

    vision.detect_panel = counting
    anchors = vision.home_layout(frame)
    assert anchors is not None
    assert calls["panel"] == 0, "主页控件已强命中时不应再做订单面板全屏多尺度搜索"


def test_bubble_quick_conflict_detects_both_states_without_full_scan(monkeypatch):
    mod = _orders_module()
    vision = _vision()
    image = Image.open(FIXTURES / "garden_caravan.jpg").convert("RGB")
    with Image.open(FIXTURES / "garden_orders_ready_drone.jpg") as crop:
        image.paste(crop, (727, 950))
    frame = mod.OrderVision.frame(image)
    assert vision.bubble(frame)[0] == "ready"
    # 再贴上 timer 图标：两个气泡同时存在必须判冲突返回 (None, None)
    conflicted = image.copy()
    conflicted.paste(Image.fromarray(vision.templates["timer"]), (650, 939))
    state, _ = vision.bubble(mod.OrderVision.frame(conflicted))
    assert state is None, "两种气泡冲突时必须拒绝，不得误提交"
    # 热点：气泡识别不再每次全量 89 档
    assert vision._scale_cache.get(vision._scale_key("ready")) is not None
    assert vision._scale_cache.get(vision._scale_key("timer")) is not None


def test_order_timer_box_constant_matches_fixture():
    mod = _orders_module()
    image = Image.open(FIXTURES / "garden_orders_scaled_refreshing.jpg").convert("RGB")
    full = Image.new("RGB", mod.REFERENCE_SIZE)
    full.paste(image, (135, 451))
    frame = mod.OrderVision.frame(full)
    vision = _vision()
    layout = vision.panel_layout(frame)
    assert layout is not None
    rows = vision.rows(frame)
    assert rows and all(kind == "refreshing" for _, kind in rows)
    top = rows[0][0]
    box = mod.GardenOrders.ROW_TIMER_BOX
    assert 20 <= (top + box[1]) <= top and 0 < (top + box[3]) < top, box


# ================================================================ 7) 手册同步
def test_manuals_synced_for_gate9d():
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 9D", "不死鸟", "Back", "180 秒", "consecutive_recoveries",
                  "60 秒", "保持亮屏原地等待", "order_deadlines"):
        assert token in doc2, f"手册 02 缺少 {token}"
    doc3 = _text(ROOT / "docs" / "manual" / "03-花园订单.md")
    for token in ("Gate 9D", "order_deadlines", "order_scale_cache.json", "跳过种地",
                  "60 秒"):
        assert token in doc3, f"手册 03 缺少 {token}"
    doc5 = _text(ROOT / "docs" / "manual" / "05-运行日志与排障.md")
    for token in ("Gate 9D", "Back", "隧道在线", "退避", "仅订单到期", "保持亮屏原地等待"):
        assert token in doc5, f"手册 05 缺少 {token}"
