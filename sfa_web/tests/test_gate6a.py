"""Gate 6A：03:13 根因修复 + 与 main 全链路对齐 + 服务端监控指标升级。

覆盖：
  1. PlotResponseUnconfirmed 在 auto_recover=True 下有限次安全恢复（重启星空 + 冷却），
     成功一轮清零计数；连续超上限才停机；auto_recover=False 直接失败。
  2. close_star_after_planting 严格遵守：False 不执行 force-stop，True 才关闭。
  3. order_auto_submit / 订单自动巡检：每轮收种后服务订单，等待期订单到期临时唤醒。
  4. 13 种内置作物默认成熟分钟映射 + minutes<=0 兜底。
  5. /api/v1/metrics：waiting 期 parallel=0、服务端 CPU/内存历史、累计在线/下行流量。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from sfa_web import db, farm_config, tunnel
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession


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
        if self.closed:
            raise InterruptedError("设备已关闭")
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("任务已停止")
        if "suspend" in args and self.stop is not None:
            threading.Timer(0.05, self.stop.set).start()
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


def _install(monkeypatch, *, cycle, next_check, options=None, orders_cls=None):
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
    opts = {"crop_name": "粉色初心蕊", "minutes": 15}
    if options is not None:
        opts = options
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: dict(opts))
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)
    RecordingDevice.instances.clear()


# ---------------------------------------------------------------- 1) PlotResponseUnconfirmed 恢复
def test_plot_unconfirmed_recovers_and_resets_counter(tmp_path, monkeypatch):
    """连续两次 PlotResponseUnconfirmed 后恢复成功 → 重启星空并最终成功，计数清零。"""
    from sfa_web.farm_core.farm import PlotResponseUnconfirmed

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PlotResponseUnconfirmed("点击地块后无法确认倒计时、收获篮或作物栏，请检查诊断图。")
        runner.stop.set()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"crop_name": "粉色初心蕊", "minutes": 15, "auto_recover": True})
    session = TaskSession(user_id=21, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = RecordingDevice.instances[-1]
    force_stops = [c for c in device.calls if "force-stop" in c]
    assert len(force_stops) == 2, f"每次 PlotResponseUnconfirmed 都应重启星空，实际 {device.calls}"
    assert attempts["n"] == 3
    assert session.status == "stopped"
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "安全恢复" in logs and "不重放旧批次" in logs


def test_plot_unconfirmed_stops_after_max_attempts(tmp_path, monkeypatch):
    """连续 3 次恢复仍失败且通道探针失败（隧道断联）→ 停机（failed）。"""
    from sfa_web.farm_core.farm import PlotResponseUnconfirmed

    attempts = {"n": 0}

    class DeadChannelDevice(RecordingDevice):
        def command(self, *args, **kwargs):
            if args == ("shell", "echo", "ok"):
                self.calls.append(tuple(args))
                raise RuntimeError("tunnel down")
            return super().command(*args, **kwargs)

    def cycle(runner):
        attempts["n"] += 1
        raise PlotResponseUnconfirmed("点击地块后无法确认倒计时、收获篮或作物栏，请检查诊断图。")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"crop_name": "粉色初心蕊", "minutes": 15, "auto_recover": True})
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=DeadChannelDevice))
    session = TaskSession(user_id=22, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert attempts["n"] == runner_module.RECOVERY_MAX_ATTEMPTS + 1
    assert session.status == "failed"
    assert "PlotResponseUnconfirmed" in session.error
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "隧道已彻底断联" in logs


def test_plot_unconfirmed_fails_fast_when_auto_recover_off(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import PlotResponseUnconfirmed

    attempts = {"n": 0}

    def cycle(runner):
        attempts["n"] += 1
        raise PlotResponseUnconfirmed("点击地块后无法确认倒计时、收获篮或作物栏，请检查诊断图。")

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 1,
             options={"crop_name": "粉色初心蕊", "minutes": 15, "auto_recover": False})
    session = TaskSession(user_id=23, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert attempts["n"] == 1
    assert session.status == "failed"


# ---------------------------------------------------------------- 2) close_star_after_planting
def test_close_star_false_never_force_stops_star(tmp_path, monkeypatch):
    def cycle(runner):
        runner.observed_maturity_at = time.time() + 600
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 600,
             options={"crop_name": "粉色初心蕊", "minutes": 15,
                      "close_star_after_planting": False})
    session = TaskSession(user_id=24, data_dir=tmp_path)
    # Gate 9C：未勾选时不再 suspend 熄屏，等待中由计时器停止任务
    # Gate 14G：放宽停止计时（CI 调度抖动下 0.2s 可能早于等待日志写出导致偶发失败）
    threading.Timer(1.2, session.stop.set).start()
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = RecordingDevice.instances[-1]
    assert [c for c in device.calls if "force-stop" in c] == [], "开关为 False 不得关闭鸿蒙星空"
    # Gate 9C：未勾选「等待时关闭星空」时严禁 suspend 熄屏，全程保持亮屏等待
    assert [c for c in device.calls if "suspend" in c] == [], "开关为 False 不得熄屏"
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "已关闭鸿蒙星空" not in logs
    assert "保持亮屏等待" in logs


def test_close_star_true_force_stops_star_before_suspend(tmp_path, monkeypatch):
    def cycle(runner):
        runner.observed_maturity_at = time.time() + 600
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 600,
             options={"crop_name": "粉色初心蕊", "minutes": 15,
                      "close_star_after_planting": True})
    session = TaskSession(user_id=25, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = RecordingDevice.instances[-1]
    stops = [c for c in device.calls if "force-stop" in c]
    assert len(stops) == 1 and "com.atomicservice.6917586830203553346" in stops[0]
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "已关闭鸿蒙星空（等待期省电）" in logs


# ---------------------------------------------------------------- 3) 订单自动巡检
def test_orders_serviced_after_each_cycle_and_submit_switch(tmp_path, monkeypatch):
    steps: list[tuple] = []

    class Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            steps.append((manual, can_submit()))
            if not steps:
                return True
            self.due = time.monotonic() + 3600
            return True

    def cycle(runner):
        # 不立刻置 stop：service_orders 在 cycle 之后执行，can_submit 依赖 stop 未置位
        threading.Timer(1.0, runner.stop.set).start()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 600,
             options={"crop_name": "粉色初心蕊", "minutes": 15,
                      "order_auto_submit": True}, orders_cls=Orders)
    session = TaskSession(user_id=26, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert steps, "每轮收种结束后必须服务一次花园订单（修复夜间订单从未被巡检）"
    assert steps[0] == (False, True), "order_auto_submit=True 时到期应允许提交"


def test_orders_auto_submit_false_still_checks_but_blocks_submit(tmp_path, monkeypatch):
    steps: list[tuple] = []

    class Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            steps.append((manual, can_submit()))
            return True

    def cycle(runner):
        threading.Timer(0.15, runner.stop.set).start()
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 600,
             options={"crop_name": "粉色初心蕊", "minutes": 15,
                      "order_auto_submit": False}, orders_cls=Orders)
    session = TaskSession(user_id=27, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    assert steps and steps[0][1] is False, "order_auto_submit=False 时不得允许提交"


# ---------------------------------------------------------------- 4) 作物成熟时间映射
def test_crop_minutes_map_covers_all_13_builtin():
    mapping = farm_config.crop_minutes_map()
    assert len(mapping) == 13
    for name, (minutes, _template) in farm_config.crops_mod.PRESETS.items():
        assert mapping[name] == minutes
    assert mapping["粉色初心蕊"] == 15
    assert mapping["珊瑚星云球"] == 120


def test_config_api_returns_crop_minutes_map(client, helpers):
    helpers.register(client, "g6crop@example.com")
    ticket = helpers.ticket("g6crop@example.com")
    token = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]
    body = client.get("/api/v1/config/farm", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["ok"] is True
    assert len(body["crops"]) == 13
    assert body["crop_minutes"]["黄色向日葵"] == 1
    assert body["crop_minutes"]["草莓毛绒绒"] == 240


def test_minutes_zero_fallback_for_builtin_and_custom():
    assert farm_config.normalize({"crop": "粉色初心蕊", "minutes": 0})["minutes"] == 15
    assert farm_config.normalize({"crop": "自定义作物", "custom_name": "测试花",
                                  "minutes": 0})["minutes"] == 60
    # 未选作物保持 0
    assert farm_config.normalize({"crop": "", "minutes": 0})["minutes"] == 0


# ---------------------------------------------------------------- 5) metrics 口径与监控
def _bind(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


def test_metrics_waiting_phase_parallel_zero(client, helpers):
    token = _bind(client, helpers, "g6m1@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    task = client.get("/api/v1/task", headers=headers).json()["task"]
    assert task["running"] is False
    body = client.get("/api/v1/metrics", headers=headers).json()
    # 没有活动任务时 parallel=0（空闲不计活动）
    assert body["parallel"] == 0
    assert body["parallel_max"] >= 1
    assert "farm_enabled" in body and "business_active" in body


def test_metrics_includes_server_system_history_and_totals(client, helpers):
    token = _bind(client, helpers, "g6m2@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    body = client.get("/api/v1/metrics", headers=headers).json()
    for key in ("server_cpu_pct", "server_mem_used_mb", "server_mem_total_mb",
                "server_mem_pct", "server_metrics_history",
                "session_online_seconds", "total_online_seconds", "total_down_bytes",
                "business_active"):
        assert key in body, f"metrics 缺少 {key}"
    history = body["server_metrics_history"]
    assert isinstance(history, list) and len(history) >= 1
    point = history[-1]
    for key in ("at", "cpu_pct", "mem_used_mb", "mem_total_mb", "mem_pct"):
        assert key in point
    assert 0 <= body["server_cpu_pct"] <= 100
    assert body["server_mem_total_mb"] >= 0


def test_link_ping_accumulates_totals_and_is_backward_compatible(client, helpers):
    token = _bind(client, helpers, "g6m3@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    # 旧客户端：空体心跳仍 200
    assert client.post("/api/v1/link/ping", headers=headers).status_code == 200
    # 新客户端：上报增量，安全累加
    resp = client.post("/api/v1/link/ping", headers=headers,
                       json={"online_seconds": 30, "down_bytes": 2048})
    assert resp.status_code == 200
    resp = client.post("/api/v1/link/ping", headers=headers,
                       json={"online_seconds": 15, "down_bytes": 1024})
    assert resp.status_code == 200
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["total_online_seconds"] == 45
    assert body["total_down_bytes"] == 3072
    # 负值被 pydantic 拒绝（422）
    bad = client.post("/api/v1/link/ping", headers=headers,
                      json={"online_seconds": -1, "down_bytes": -5})
    assert bad.status_code == 422


def test_metrics_active_task_counts_only_control_phases(env, tmp_path, monkeypatch):
    """活动任务口径：仅 executing 阶段计 1；waiting / idle 计 0。"""
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('g6active@example.com', 0)")
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "g6", "harmony", "th-g6", "sh-g6", f"u{user_id}", 10977, 1),
        )
    session = TaskSession(user_id=user_id, data_dir=tmp_path, status="running")
    session.phase = "waiting"
    monkeypatch.setattr(tunnel, "link_status", lambda _uid: {
        "state": "online", "online": True,
        "device": {"id": 1, "name": "g6", "remote_port": 10977,
                   "last_seen_at": db.now(), "hdc_port": 0, "local_ip": "127.0.0.1"},
    })
    manager = TaskManager(data_root=tmp_path)
    manager._sessions[user_id] = session
    monkeypatch.setattr(runner_module.TaskManager, "capacity",
                        lambda self: {"max": 8, "running": 1, "left": 7})
    # 直接调用 metrics 路由函数的逻辑等价路径：通过 FastAPI TestClient
    from fastapi.testclient import TestClient
    from sfa_web import config, security
    from sfa_web.app import create_app

    config.configure()
    app = create_app()
    app.state.tasks = manager
    with TestClient(app) as client:
        # 用设备令牌鉴权
        device = db.q1("SELECT * FROM devices WHERE user_id = ?", (user_id,))
        token = security.new_secret(32, security.DEVICE_PREFIX)
        db.ex("UPDATE devices SET token_hash = ? WHERE id = ?",
              (security.digest(token), device["id"]))
        headers = {"Authorization": f"Bearer {token}"}
        body = client.get("/api/v1/metrics", headers=headers).json()
        assert body["parallel"] == 0, f"waiting 期活动任务必须为 0: {body}"
        session.phase = "inspect"
        body2 = client.get("/api/v1/metrics", headers=headers).json()
        assert body2["parallel"] == 1, f"执行期活动任务应为 1: {body2}"
