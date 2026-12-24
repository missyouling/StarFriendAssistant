"""Gate 3B：配置中心 → 执行器全保留选项穿透 + 弃用键清理 + 日志东八区。

覆盖：
  · farm_config 默认值/归一化/runner_kwargs 全部保留键；
  · TaskManager._farm_options 以配置中心为唯一真相源（旧 store.run_options 不再覆盖）；
  · _run 构造 FarmRunner 时 click_interval / settings_provider 非默认值 100% 穿透；
  · 花园订单服务：手动清点、自动提交开关、滑动速度与点击间隔；
  · 自动恢复开关真实生效；
  · 日志时间按 Asia/Shanghai（UTC+8）输出；
  · 弃用键（本地模型/诊断/防烧屏/悬浮窗/续跑/好友采集）已从 schema 清理。
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sfa_web import farm_config, features, store
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession


# ---------------------------------------------------------------- 配置归一化
def test_defaults_include_retained_keys_only():
    for key in ("crop", "minutes", "click_interval_ms", "seedbar_scroll_speed",
                "order_scroll_speed", "order_interval_ms", "order_auto_submit",
                "custom_name", "device_batch", "auto_open", "auto_recover",
                "close_star_after_planting", "slow_mode", "running",
                "grid_model_beta"):
        assert key in farm_config.DEFAULTS, f"缺少保留键 {key}"
    # Gate 8F：4.3 KB 线性网格分类器重新开放，默认开启
    assert farm_config.DEFAULTS["grid_model_beta"] is True
    for key in ("local_model_diagnostics", "overlay_when_star_closed",
                "keep_screen_on", "resume_current_garden", "friend_harvest",
                "friend_harvest_high"):
        assert key not in farm_config.DEFAULTS, f"弃用键仍存在于默认值: {key}"


def test_every_builtin_crop_links_minutes():
    for name, (minutes, template) in farm_config.crops_mod.PRESETS.items():
        cfg = farm_config.normalize({"crop": name})
        assert cfg["crop"] == name
        assert cfg["minutes"] == minutes, f"{name} 成熟时间未联动"
        assert (Path(farm_config.crops_mod.__file__).parent.parent / "assets" / "farm"
                / template).is_file(), f"{name} 模板缺失: {template}"


def test_click_interval_clamped_and_kept_in_kwargs():
    low = farm_config.normalize({"click_interval_ms": 1})
    high = farm_config.normalize({"click_interval_ms": 99999})
    assert low["click_interval_ms"] == 50
    assert high["click_interval_ms"] == 3000
    kwargs = farm_config.runner_kwargs(farm_config.normalize({"click_interval_ms": 300}))
    assert kwargs["click_interval_ms"] == 300
    assert kwargs["click_interval"] == pytest.approx(0.3)


def test_runner_kwargs_contains_every_retained_option():
    cfg = farm_config.normalize({
        "crop": "自定义作物", "minutes": 120, "click_interval_ms": 300,
        "seedbar_scroll_speed": 450, "order_scroll_speed": 350,
        "order_interval_ms": 250, "order_auto_submit": False,
        "device_batch": False, "auto_open": False, "auto_recover": False,
        "close_star_after_planting": True, "slow_mode": True,
        "custom_name": "测试花",
    })
    kwargs = farm_config.runner_kwargs(cfg)
    expected = {
        "crop_name": "测试花", "minutes": 120, "click_interval_ms": 300,
        "seedbar_scroll_speed": 450, "order_scroll_speed": 350,
        "order_interval_ms": 250, "order_auto_submit": False,
        "device_batch": False, "auto_open": False, "auto_recover": False,
        "close_star_after_planting": True, "slow_mode": True,
        "grid_model_beta": True,
    }
    for key, value in expected.items():
        assert kwargs.get(key) == value, f"{key} 未穿透: {kwargs.get(key)!r}"


def test_deprecated_keys_are_dropped_by_normalize():
    cfg = farm_config.normalize({
        "grid_model_beta": False, "local_model_diagnostics": True,
        "overlay_when_star_closed": True, "keep_screen_on": True,
        "resume_current_garden": True, "friend_harvest": True,
        "friend_harvest_high": True, "click_interval_ms": 600,
    })
    # Gate 8F：grid_model_beta 不再是弃用键，可显式关闭；默认开启
    assert cfg["grid_model_beta"] is False
    assert farm_config.normalize({})["grid_model_beta"] is True
    for key in ("local_model_diagnostics", "overlay_when_star_closed",
                "keep_screen_on", "resume_current_garden", "friend_harvest",
                "friend_harvest_high"):
        assert key not in cfg
    assert cfg["click_interval_ms"] == 600


def test_features_schema_has_no_deprecated_items():
    keys = {item["key"] for item in features.RUN_ITEMS}
    for key in ("grid_model_beta", "resume_current_garden", "friend_harvest",
                "friend_interval_ms"):
        assert key not in keys, f"配置 schema 仍含弃用键 {key}"
    for key in ("order_interval_ms", "order_auto_submit", "auto_recover",
                "close_star_after_planting"):
        assert key in keys, f"配置 schema 缺少保留键 {key}"
    by_key = {item["key"]: item for item in features.RUN_ITEMS}
    assert by_key["click_interval_ms"]["min"] == 50
    assert by_key["click_interval_ms"]["max"] == 3000
    assert by_key["seedbar_scroll_speed"]["min"] == 100
    assert by_key["order_scroll_speed"]["min"] == 100


def test_store_run_options_no_longer_carries_legacy_defaults(env):
    """旧 store.run_options 不得再带出 600ms/白晶 等旧值覆盖配置中心。"""
    from sfa_web import db
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('legacy@example.com', 0)")
    options = store.run_options(user_id)
    assert "click_interval_ms" not in options
    assert "crop_name" not in options
    assert "minutes" not in options


# ---------------------------------------------------------------- 配置中心 → TaskManager
class _NoopOrders:
    """默认的订单服务桩：创建即成功，不触发任何识别。"""

    def __init__(self, runner, assets, publish, *, scroll_speed=500):
        self.runner = runner
        self.assets = assets
        self.publish = publish
        self.scroll_speed = scroll_speed
        self.due = time.monotonic() + 3600

    def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
        return True


def _seed_device(env, **overrides):
    from sfa_web import config_store, db
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('pen@example.com', 0)")
    with db.tx() as conn:
        device_id = int(conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "pen", "harmony", "th-pen", "sh-pen", f"u{user_id}", 10999, 1),
        ).lastrowid)
    values = {
        # Gate 18D-Hotfix：预设 crop 会清空 custom_name，自定义名场景需显式选「自定义作物」
        "crop": "自定义作物", "minutes": 120, "click_interval_ms": 300,
        "seedbar_scroll_speed": 450, "order_scroll_speed": 350,
        "order_interval_ms": 250, "order_auto_submit": False,
        "device_batch": False, "auto_open": False, "auto_recover": False,
        "close_star_after_planting": True, "slow_mode": True,
        "custom_name": "自定义花", "running": True,
    }
    values.update(overrides)
    config_store.put(device_id, "farm", values, expected_revision=0, source="test")
    return user_id, device_id


def test_farm_options_reads_config_center_not_legacy(env, tmp_path):
    user_id, _device_id = _seed_device(env)
    manager = TaskManager(data_root=tmp_path / "users")
    options = manager._farm_options(user_id)
    assert options["crop_name"] == "自定义花"
    assert options["click_interval_ms"] == 300
    assert options["click_interval"] == pytest.approx(0.3)
    assert options["seedbar_scroll_speed"] == 450
    assert options["order_scroll_speed"] == 350
    assert options["order_interval_ms"] == 250
    assert options["order_auto_submit"] is False
    assert options["device_batch"] is False
    assert options["auto_open"] is False
    assert options["auto_recover"] is False
    assert options["close_star_after_planting"] is True
    assert options["slow_mode"] is True
    assert options["grid_model_beta"] is True


def test_run_passes_config_center_values_to_farm_runner(env, tmp_path, monkeypatch):
    user_id, _device_id = _seed_device(env)
    captured = {}

    class FakeDevice:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.target = None
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10999"

        def connect(self):
            self.target = "127.0.0.1:10999"
            return self.target

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            self.data = Path(args[2])
            self.crop_name = args[3]
            self.minutes = args[4]
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = None
            self.maturity_placeholder = False

        def set_phase_hook(self, hook):
            pass

    def cycle(runner):
        runner.stop.set()
        return 0, 0

    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 3600,
    )
    fake_awake = SimpleNamespace(
        ScreenAwake=lambda log: SimpleNamespace(configure=lambda *a: None,
                                                 start=lambda *a: None, stop=lambda *a: None),
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    real_load = runner_module.core.load

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_NoopOrders)
        return real_load(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=FakeDevice))
    monkeypatch.setattr(TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10999")

    session = TaskSession(user_id=user_id, data_dir=tmp_path / "userdata")
    manager = TaskManager(data_root=tmp_path / "users")
    manager._run(session, {})
    kwargs = captured["kwargs"]
    assert kwargs["click_interval"] == pytest.approx(0.3)
    assert kwargs["grid_model_beta"] is True
    assert kwargs["auto_open"] is False
    assert kwargs["device_batch"] is False
    assert kwargs["slow_mode"] is True
    assert kwargs["seedbar_scroll_speed"] == 450
    settings = kwargs["settings_provider"]()
    assert settings["click_interval_ms"] == 300
    assert settings["order_scroll_speed"] == 350
    assert settings["order_interval_ms"] == 250
    assert settings["order_auto_submit"] is False
    assert settings["auto_recover"] is False
    assert settings["close_star_after_planting"] is True


# ---------------------------------------------------------------- 花园订单
def test_order_service_manual_count_and_submit_switch(env, tmp_path, monkeypatch):
    user_id, _device_id = _seed_device(env)
    order_calls = []

    class FakeOrders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            order_calls.append(("init", scroll_speed))
            self.runner = runner
            self.assets = assets
            self.publish = publish
            self.due = None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            order_calls.append(("step", manual, can_submit()))
            self.publish("订单总数 2 · 最近清点时可提交 1、刷新中 1")
            return True

    class FakeDevice:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.target = None
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10999"

        def connect(self):
            self.target = "127.0.0.1:10999"
            return self.target

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.crop_name = args[3]
            self.minutes = args[4]
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = None
            self.maturity_placeholder = False
            self.kwargs = kwargs

        def set_phase_hook(self, hook):
            pass

    calls = {"n": 0}

    def cycle(runner):
        calls["n"] += 1
        if calls["n"] == 1:
            return 0, 0
        runner.stop.set()
        return 0, 0

    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 1,
    )
    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    real_load = runner_module.core.load

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=FakeOrders)
        return real_load(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=FakeDevice))
    monkeypatch.setattr(TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10999")
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)

    session = TaskSession(user_id=user_id, data_dir=tmp_path / "userdata")
    session.order_count_requested.set()
    manager = TaskManager(data_root=tmp_path / "users")
    manager._run(session, {})
    assert ("init", 350) in order_calls
    manual_steps = [c for c in order_calls if c[0] == "step" and c[1] is True]
    assert manual_steps, f"未触发手动清点: {order_calls}"
    assert manual_steps[0][2] is False, "手动清点不应提交订单"
    auto_steps = [c for c in order_calls if c[0] == "step" and c[1] is False]
    assert auto_steps, "未调用自动订单检查"
    assert auto_steps[0][2] is False, "order_auto_submit=False 仍允许提交"
    assert session.order_state.startswith("订单总数")


def test_request_order_count_requires_running_session(env, tmp_path):
    manager = TaskManager(data_root=tmp_path / "users")
    assert manager.request_order_count(1) is False
    session = TaskSession(user_id=1, data_dir=tmp_path / "u1", status="running")
    manager._sessions[1] = session
    assert manager.request_order_count(1) is True
    assert session.order_count_requested.is_set()


# ---------------------------------------------------------------- 自动恢复
def test_auto_recover_retries_then_succeeds(env, tmp_path, monkeypatch):
    user_id, _device_id = _seed_device(env, auto_recover=True)
    attempts = {"n": 0}

    class FakeDevice:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.target = None
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10999"

        def connect(self):
            self.target = "127.0.0.1:10999"
            return self.target

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.crop_name = args[3]
            self.minutes = args[4]
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = None
            self.maturity_placeholder = False

        def set_phase_hook(self, hook):
            pass

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("模拟可恢复异常")
        runner.stop.set()
        return 1, 0

    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 1,
    )
    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    real_load = runner_module.core.load

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_NoopOrders)
        return real_load(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=FakeDevice))
    monkeypatch.setattr(TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10999")
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)

    session = TaskSession(user_id=user_id, data_dir=tmp_path / "userdata")
    manager = TaskManager(data_root=tmp_path / "users")
    manager._run(session, {})
    assert attempts["n"] == 2, "auto_recover=True 应自动重试一轮"
    assert session.status == "stopped"


def test_auto_recover_disabled_stops_on_error(env, tmp_path, monkeypatch):
    user_id, _device_id = _seed_device(env)
    attempts = {"n": 0}

    class FakeDevice:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.target = None
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10999"

        def connect(self):
            self.target = "127.0.0.1:10999"
            return self.target

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.crop_name = args[3]
            self.minutes = args[4]
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = None
            self.maturity_placeholder = False

        def set_phase_hook(self, hook):
            pass

    def cycle(runner):
        attempts["n"] += 1
        raise RuntimeError("模拟可恢复异常")

    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 1,
    )
    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    real_load = runner_module.core.load

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_NoopOrders)
        return real_load(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=FakeDevice))
    monkeypatch.setattr(TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10999")

    session = TaskSession(user_id=user_id, data_dir=tmp_path / "userdata")
    manager = TaskManager(data_root=tmp_path / "users")
    manager._run(session, {})
    assert attempts["n"] == 1, "auto_recover=False 不得重试"
    assert session.status == "failed"


# ---------------------------------------------------------------- 日志时间
def test_task_session_log_formats_shanghai_time(monkeypatch):
    monkeypatch.setattr(runner_module.time, "time", lambda: 0.0)
    session = TaskSession(user_id=1, data_dir=Path("/tmp"))
    session.log("测试日志")
    line = session.tail(0)["lines"][-1]
    assert line["time"] == "08:00:00", f"日志时间应为东八区，实际 {line['time']}"
    assert line["at"] == 0
