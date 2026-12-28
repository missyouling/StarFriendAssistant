"""Gate 22A-fix：根治隧道断线后的僵尸重连与对账器 tconn 风暴。

覆盖：
  1. device.connect() 抛出 tconn 失败时，finally 跳过关星/熄屏清理且不触发自动重连；
  2. 工作线程异步建连失败回写对账器，按 15→30→60→120→300 指数退避且冷却期不重拉；
  3. 旧 worker_thread 仍存活时对账器拒绝拉起第二条并发任务；
  4. record_connect_success / tunnel-online 事件 / 手动开始种植均可立即重置退避。
"""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from sfa_web import db, desired_state, reconciler, tunnel
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]
STAR = "com.atomicservice.6917586830203553346"


@pytest.fixture(autouse=True)
def reset_reconciler():
    reconciler.reset_state()
    yield
    reconciler.reset_state()


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


def _patch_tunnel_online(monkeypatch, uid: int = 0) -> None:
    monkeypatch.setattr(tunnel, "device_for", lambda user_id: {"id": 77, "user_id": user_id})
    monkeypatch.setattr(tunnel, "is_bound", lambda user_id: True)
    monkeypatch.setattr(tunnel, "device_online", lambda device: True)
    monkeypatch.setattr(reconciler, "snapshot_config", lambda user_id: {"crop": "向日葵"})
    monkeypatch.setattr(reconciler.random, "uniform", lambda a, b: 0.0)


# ================================================================ 1) 建连失败清理守卫
def test_gate22a_fix_connect_failure_skips_cleanup_and_has_no_reconnect(tmp_path, monkeypatch):
    class FailingConnectDevice:
        instances: list[FailingConnectDevice] = []

        def __init__(self, *args, **kwargs):
            self.calls: list[tuple] = []
            self.closed = False
            self.reconnect_suppressed = False
            FailingConnectDevice.instances.append(self)

        def connect(self, **kwargs):
            raise RuntimeError("tconn 连接隧道失败（已尝试 4 次）：[Fail]Connect failed")

        def command(self, *args, **kwargs):
            self.calls.append(tuple(args))
            raise AssertionError("建连失败后不得再执行任何设备命令（会触发自动重连）")

        def close(self):
            self.closed = True

        def set_reconnect_suppressed(self, suppressed: bool = True):
            self.reconnect_suppressed = bool(suppressed)

    class _Sched:
        def release(self, user_id):
            return None

    monkeypatch.setattr(runner_module.core, "load",
                        lambda name: SimpleNamespace(STAR_BUNDLE=STAR))
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=FailingConnectDevice))
    monkeypatch.setattr(TaskManager, "_farm_options",
                        lambda self, _uid: {"crop_name": "粉色初心蕊", "minutes": 15,
                                            "close_star_after_planting": True})
    monkeypatch.setattr(TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")

    session = TaskSession(user_id=9401, data_dir=tmp_path)
    TaskManager(data_root=tmp_path, scheduler=_Sched())._run(session, {"address": "127.0.0.1:10002"})

    assert session.status == "failed"
    assert "tconn 连接隧道失败" in session.error
    device = FailingConnectDevice.instances[-1]
    assert device.calls == [], f"建连失败后不得再发任何 hdc 命令，实际 {device.calls}"
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "连接未建立，跳过关星与熄屏收尾" in logs
    assert "异常退出清理" not in logs
    assert reconciler.backoff_remaining(9401) > 0, "异步建连失败必须回写对账器退避"


def test_gate22a_fix_device_suppress_reconnect_blocks_tconn(tmp_path):
    from sfa_web.adapter.device import Device

    fake_bin = tmp_path / "fake-bin"
    fake_bin.write_text("", encoding="utf-8")
    device = Device(str(fake_bin), str(fake_bin), "127.0.0.1:10002", tmp_path / "data")
    device.log = None
    device._port_listening = lambda: True
    connected: list[dict] = []

    def fake_connect(**kwargs):
        connected.append(dict(kwargs))
        return device.address

    device.connect = fake_connect
    assert device._maybe_reconnect("ExecuteCommand need connect-key?") is True
    assert len(connected) == 1
    device.set_reconnect_suppressed(True)
    assert device._maybe_reconnect("ExecuteCommand need connect-key?") is False
    assert device.ensure_connected() is False
    assert len(connected) == 1, "收尾抑制期间不得再次发起 tconn"


# ================================================================ 2) 异步失败指数退避
def test_gate22a_fix_async_failure_exponential_backoff_no_relaunch_during_cooldown(monkeypatch):
    uid = 9402
    clock = {"t": 1000.0}
    logs: list[tuple[int, str]] = []
    monkeypatch.setattr(reconciler, "_now", lambda: clock["t"])
    monkeypatch.setattr(reconciler, "_log_for_user", lambda uid_, text: logs.append((uid_, text)))
    _patch_tunnel_online(monkeypatch)

    class _Session:
        def __init__(self):
            self.thread: threading.Thread | None = None
            self.failed = False
            self.logs: list[str] = []

        def log(self, text: str):
            self.logs.append(text)

    class _Manager:
        def __init__(self):
            self.started = 0
            self.sessions: dict[int, _Session] = {}
            self.last_thread: threading.Thread | None = None

        def status(self, user_id):
            session = self.sessions.get(user_id)
            if session is not None and not session.failed:
                return {"running": True}
            return {"running": False}

        def get(self, user_id):
            return self.sessions.get(user_id)

        def start(self, user_id, options):
            self.started += 1
            session = _Session()
            self.sessions[user_id] = session

            def worker():
                # 模拟工作线程 ~9 秒后异步建连失败并回写对账器
                reconciler.record_async_failure(
                    user_id, reason="RuntimeError: tconn 连接隧道失败")
                session.failed = True

            thread = threading.Thread(target=worker)
            session.thread = thread
            self.last_thread = thread
            thread.start()
            return session

    manager = _Manager()
    expected_delays = [15.0, 30.0, 60.0, 120.0, 300.0, 300.0]
    for idx, expected in enumerate(expected_delays):
        assert reconciler._try_resume(uid, manager, reason="timer") is True
        assert manager.last_thread is not None
        manager.last_thread.join(3)
        assert manager.started == idx + 1
        assert reconciler.backoff_remaining(uid) == pytest.approx(expected)
        before_logs = len(logs)
        # 冷却期内每 15 秒定时拍直接跳过：不重拉、不刷屏写日志
        for _ in range(3):
            assert reconciler._try_resume(uid, manager, reason="timer") is False
        assert manager.started == idx + 1
        assert len(logs) == before_logs
        clock["t"] += expected + 0.01

    assert manager.started == len(expected_delays)
    failure_logs = [text for _uid, text in logs if "进入退避" in text]
    assert len(failure_logs) == 5, "达到 300s 封顶后不再重复刷「进入新一档」日志"
    assert all("下次重试时间" in text for text in failure_logs)
    retry_logs = [text for _uid, text in logs if "冷却到期" in text]
    assert len(retry_logs) == len(expected_delays) - 1


# ================================================================ 3) 线程存活门禁
def test_gate22a_fix_reconciler_rejects_launch_while_old_worker_alive(monkeypatch):
    uid = 9403
    _patch_tunnel_online(monkeypatch)
    started: list[int] = []

    class _OldThread:
        def __init__(self, alive: bool):
            self.alive = alive

        def is_alive(self):
            return self.alive

    old_thread = _OldThread(True)

    class _Manager:
        def status(self, user_id):
            return {"running": False}

        def get(self, user_id):
            return SimpleNamespace(thread=old_thread)

        def start(self, user_id, options):
            started.append(user_id)
            return SimpleNamespace(log=lambda text: None)

    manager = _Manager()
    assert reconciler._try_resume(uid, manager, reason="timer") is False
    assert started == [], "旧工作线程未完全退出前绝不允许拉起第二条并发任务"

    old_thread.alive = False
    assert reconciler._try_resume(uid, manager, reason="timer") is True
    assert started == [uid]


# ================================================================ 4) 退避全路径清零
def test_gate22a_fix_backoff_reset_by_connect_success_and_tunnel_online(monkeypatch):
    uid = 9404
    for _ in range(3):
        reconciler.record_async_failure(uid, reason="tconn")
    assert reconciler.in_backoff(uid) is True
    reconciler.record_connect_success(uid)
    assert reconciler.in_backoff(uid) is False
    assert reconciler.record_async_failure(uid, reason="tconn") == 15.0

    for _ in range(3):
        reconciler.record_failure(uid)
    assert reconciler.in_backoff(uid) is True
    fired: list[int] = []
    monkeypatch.setattr(reconciler.desired_state, "get",
                        lambda _uid: {"desired_running": True, "config": {}})
    monkeypatch.setattr(reconciler, "_try_resume",
                        lambda user_id, tasks=None, *, reason="timer":
                        (fired.append(user_id), True)[1])
    timer = reconciler.schedule_event_reconcile(uid, None, delay=0.02, reason="tunnel-online")
    timer.join(2)
    assert fired == [uid]
    assert reconciler.in_backoff(uid) is False


def test_gate22a_fix_backoff_reset_by_manual_start(client, helpers, monkeypatch):
    token = _bind_token(client, helpers, "g22afix-manual@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    user_id = int(db.q1(
        "SELECT id FROM users WHERE email = 'g22afix-manual@example.com'")["id"])
    for _ in range(3):
        reconciler.record_failure(user_id, reason="tconn")
    assert reconciler.in_backoff(user_id) is True

    monkeypatch.setattr(tunnel, "online", lambda port: True)
    manager = client.app.state.tasks

    def fake_start(uid, options):
        session = SimpleNamespace(snapshot=lambda: {"running": True, "status": "running"})
        session.log = lambda text: None
        return session

    monkeypatch.setattr(manager, "start", fake_start)
    monkeypatch.setattr(manager, "status", lambda uid: {"running": True})
    monkeypatch.setattr(manager, "capacity",
                        lambda: {"max": 20, "running": 1, "left": 19})
    saved = client.put("/api/v1/config/farm", headers=headers,
                       json={"value": {"crop": "黄色向日葵"}})
    assert saved.status_code == 200, saved.text
    resp = client.post("/api/v1/task/start", headers=headers, json={})
    assert resp.status_code == 200, resp.text
    assert reconciler.in_backoff(user_id) is False, "手动开始种植必须立即清零退避"
    desired_state.clear(user_id)
