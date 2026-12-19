"""Gate 7D：存储瘦身 + 动态水位并发/唤醒错峰 + Release 直链秒拉 HAP。

覆盖：
  1. 存储瘦身：实时帧优先 /dev/shm 且每设备单帧覆盖、回退系统临时目录；
     诊断图 JPEG 质量 75 + 每用户 15 张滚动上限 + 7 天 TTL；
     清理崩溃残留 tmp 目录；
  2. 版本库：只保留 latest + prev 至多两个包，自动清理多余旧包；
  3. 动态调度器：低水位扩容 / 高水位收缩且不杀在途任务 / FIFO 排队与前方人数 /
     stop_event 可打断；
  4. 唤醒微错峰：0~45 秒可配置随机偏移，设 0 时恒为 0；
  5. runner 集成：高水位时任务显示「排队中（前方 N 位）」，拿到槽位后才执行，
     结束后槽位归还；
  6. Release 秒拉：HTTPS 流式下载 + sha256 校验失败不替换、成功原子更新并保留 prev；
  7. /api/v1/metrics 返回动态 parallel_max 与 queue_position；
  8. 管理员 POST /api/v1/app/release/pull 与 deploy/pull_release.sh。
"""
from __future__ import annotations

import hashlib
import io
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sfa_web import app_release, scheduler, storage
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager

ROOT = Path(__file__).resolve().parents[2]


# ================================================================ 1) 存储瘦身
def test_frame_root_prefers_shm_and_falls_back(monkeypatch, tmp_path):
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.delenv("SFA_FRAME_DIR", raising=False)
    monkeypatch.setattr(storage, "_SHM_ROOT", str(shm))
    root = storage.frame_root()
    assert root == shm / storage.FRAME_SUBDIR
    assert root.is_dir()

    path = storage.frame_path("127.0.0.1:10002")
    assert path == root / "127.0.0.1_10002.jpg"
    path.write_bytes(b"first-frame")
    # 同一设备永远复用同一个文件（原地覆盖，只留 1 帧）
    assert storage.frame_path("127.0.0.1:10002") == path
    path.write_bytes(b"second-frame")
    assert path.read_bytes() == b"second-frame"
    assert [p.name for p in root.glob("*.jpg")] == ["127.0.0.1_10002.jpg"]
    # 不同设备互不覆盖
    assert storage.frame_path("dev-2") != path

    # /dev/shm 不可用时回退系统临时目录
    monkeypatch.setattr(storage, "_SHM_ROOT", str(tmp_path / "missing-shm"))
    sys_tmp = tmp_path / "systmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(storage.tempfile, "gettempdir", lambda: str(sys_tmp))
    fallback = storage.frame_root()
    assert fallback == sys_tmp / storage.FRAME_SUBDIR
    assert fallback.is_dir()


def test_device_screenshot_writes_to_frame_store():
    src = (ROOT / "sfa_web" / "adapter" / "device.py").read_text(encoding="utf-8")
    body = src.split("def screenshot(")[1].split("def recognize(")[0]
    assert "storage.frame_path(" in body
    # 不再在持久化用户目录里创建临时目录
    assert "TemporaryDirectory(dir=self.data)" not in body


def _touch_diag(folder: Path, name: str, *, age_days: float = 0.0, stamp: float | None = None):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64)
    moment = stamp if stamp is not None else time.time() - age_days * 86400
    os.utime(path, (moment, moment))
    return path


def test_prune_diagnostics_caps_15_and_removes_ttl(tmp_path):
    folder = tmp_path / "farm_diagnostics"
    expired = _touch_diag(folder, "expired.jpg", age_days=8)
    base = time.time() - 1000
    for i in range(19):
        _touch_diag(folder, f"f{i:02d}.jpg", stamp=base + i)
    removed = storage.prune_diagnostics(folder)
    names = sorted(p.name for p in folder.glob("*.jpg"))
    assert not expired.exists()
    assert len(names) == 15
    assert "f00.jpg" not in names and "f03.jpg" not in names
    assert "f04.jpg" in names and "f18.jpg" in names
    assert removed == 5


def test_save_diagnostic_writes_jpeg75_and_prunes(tmp_path):
    from sfa_web.farm_core import diagnostics

    user_dir = tmp_path / "u1"
    folder = user_dir / "farm_diagnostics"
    base = time.time() - 1000
    for i in range(20):
        _touch_diag(folder, f"pre{i:02d}.jpg", stamp=base + i)

    image = Image.new("RGB", (24, 24), (12, 34, 56))
    path = diagnostics.save_diagnostic(image, user_dir, "unit")
    assert path.suffix == ".jpg" and path.is_file()
    with Image.open(path) as loaded:
        assert loaded.format == "JPEG"
    remaining = list(folder.glob("*.jpg"))
    assert len(remaining) <= storage.DIAG_MAX_FILES
    assert path.name in {p.name for p in remaining}
    src = Path(diagnostics.__file__).read_text(encoding="utf-8")
    assert "quality=75" in src
    assert "prune_diagnostics" in src


def test_cleanup_user_data_removes_stale_tmp_dirs(tmp_path):
    user_dir = tmp_path / "users" / "1"
    user_dir.mkdir(parents=True)
    stale = user_dir / "tmpstale123"
    stale.mkdir()
    old = time.time() - 8 * 86400
    os.utime(stale, (old, old))
    fresh = user_dir / "tmpfresh456"
    fresh.mkdir()
    diag = user_dir / "farm_diagnostics"
    expired = _touch_diag(diag, "old.jpg", age_days=8)

    result = storage.cleanup_user_data(user_dir)
    assert result == {"diagnostics": 1, "tmp_dirs": 1}
    assert not stale.exists() and fresh.exists()
    assert not expired.exists()


# ================================================================ 2) 版本库保留 latest + prev
def test_save_release_keeps_only_latest_and_prev(env):
    rdir = app_release.releases_dir()
    (rdir / "ancient.hap").write_bytes(b"ancient")
    (rdir / "stale.tmp").write_bytes(b"tmp")

    app_release.save_release(filename="a.hap", data=b"HAP-ONE",
                             version_code=1, version_name="0.1")
    # 首次登记即自动清理历史遗留旧包与临时文件
    assert not (rdir / "ancient.hap").exists()
    assert not (rdir / "stale.tmp").exists()

    app_release.save_release(filename="b.hap", data=b"HAP-TWO",
                             version_code=2, version_name="0.2")
    app_release.save_release(filename="c.hap", data=b"HAP-THREE",
                             version_code=3, version_name="0.3")

    names = sorted(p.name for p in rdir.glob("*.hap"))
    assert names == ["sfa-harmony-latest.hap", "sfa-harmony-prev.hap"]
    assert not (rdir / "ancient.hap").exists()
    assert not (rdir / "stale.tmp").exists()
    assert app_release.hap_path().read_bytes() == b"HAP-THREE"
    assert app_release.prev_path().read_bytes() == b"HAP-TWO"
    assert app_release.latest_release()["version_code"] == 3
    assert app_release.verify_release_file() == (True, "ok")


# ================================================================ 3) 动态水位调度器
def _sched(*, lo: int = 2, hi: int = 8, state: dict | None = None):
    state = state if state is not None else {"cpu": 10.0, "mem": 20.0}
    sched = scheduler.WatermarkScheduler(
        sample_provider=lambda: (state["cpu"], state["mem"]),
        min_parallel=lo, max_parallel=hi,
    )
    return sched, state


def test_scheduler_scales_with_watermarks():
    """Gate 10B：废除水位降容，target_parallel 恒为 max_parallel；高并发资源压力才排队。"""
    sched, state = _sched()
    assert sched.target_parallel() == 8
    state.update(cpu=80.0, mem=30.0)
    assert sched.target_parallel() == 8, "单机低并发不再因 CPU 抖动被降容"
    state.update(cpu=95.0, mem=30.0)
    assert sched.target_parallel() == 8
    # 高并发（active >= 2）且资源压力 → 拒绝进场；单机 active=1 不受影响
    sched2, state2 = _sched(lo=2, hi=8, state={"cpu": 95.0, "mem": 10.0})
    sched2._pressure = lambda: True
    assert sched2.acquire("a") is True
    assert sched2._can_admit() is True, "活跃 ≤ 2 时永不因 CPU 抖动排队"
    assert sched2.acquire("b") is True
    assert sched2._can_admit() is False, "活跃 ≥ 2 且资源压力大时才排队"


def test_scheduler_limits_env_and_auto_default(monkeypatch):
    monkeypatch.setenv("SFA_MIN_PARALLEL", "3")
    monkeypatch.setenv("SFA_MAX_PARALLEL", "7")
    sched = scheduler.WatermarkScheduler(sample_provider=lambda: (0.0, 0.0))
    assert sched.limits() == (3, 7)

    monkeypatch.delenv("SFA_MIN_PARALLEL")
    monkeypatch.delenv("SFA_MAX_PARALLEL")
    auto = scheduler.WatermarkScheduler(sample_provider=lambda: (0.0, 0.0))
    lo, hi = auto.limits()
    assert lo == 4
    # Gate 9B：默认上限从自动计算改为固定 20（管理员可在系统设置 1~50 调整）
    assert hi == 20 == scheduler.DEFAULT_MAX_PARALLEL
    assert 4 <= scheduler.auto_max_parallel() <= 20


def test_scheduler_queue_fifo_and_never_preempts_in_flight():
    sched, _ = _sched(lo=2, hi=2, state={"cpu": 10.0, "mem": 30.0})  # 上限=2，占满后排队
    assert sched.acquire("a") is True
    assert sched.acquire("b") is True
    assert sched.occupancy() == 2

    seen: list[int] = []
    result: dict[str, bool] = {}

    def waiter(key: str) -> None:
        result[key] = sched.acquire(key, on_queue=lambda pos: seen.append(pos))

    t = threading.Thread(target=waiter, args=("c",), daemon=True)
    t.start()
    deadline = time.time() + 2
    while sched.queue_position("c") == 0 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.06)
    assert sched.queue_position("c") == 1
    assert result == {}  # 还排在队里
    assert seen and seen[-1] == 1
    # 高水位下在途任务绝不被中断
    assert sched.is_holding("a") and sched.is_holding("b") and sched.occupancy() == 2

    assert sched.release("a") is True
    t.join(2)
    assert result == {"c": True}
    assert sched.is_holding("b") and sched.is_holding("c")
    assert sched.occupancy() == 2
    assert sched.queue_position("c") == 0


def test_scheduler_acquire_respects_stop_event_and_tracks_position():
    sched, _ = _sched(lo=1, hi=1, state={"cpu": 10.0, "mem": 10.0})
    assert sched.acquire("holder") is True
    stop = threading.Event()
    out: dict[str, bool] = {}
    t = threading.Thread(target=lambda: out.setdefault("ok", sched.acquire("waiter", stop_event=stop)),
                         daemon=True)
    t.start()
    deadline = time.time() + 2
    while sched.queue_position("waiter") == 0 and time.time() < deadline:
        time.sleep(0.01)
    assert sched.queue_position("waiter") == 1
    stop.set()
    t.join(2)
    assert out == {"ok": False}
    assert sched.queue_position("waiter") == 0
    assert sched.is_holding("holder")


def test_scheduler_default_singleton_and_reset():
    scheduler.set_scheduler(None)
    sched = scheduler.get_scheduler()
    assert sched is scheduler.get_scheduler()
    sched.acquire("x")
    assert sched.occupancy() == 1
    sched.reset()
    assert sched.occupancy() == 0 and sched.queue_len() == 0
    assert sched.release("x") is False


# ================================================================ 4) 唤醒微错峰
def test_wake_jitter_window_and_disable(monkeypatch):
    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "45")
    # Gate 9B：单机空闲（在线设备 <= 2）时窗口收敛为 0~3 秒
    values = [scheduler.wake_jitter_delay() for _ in range(40)]
    assert all(0.0 <= v <= 3.0 for v in values)
    assert len(set(values)) > 1
    assert scheduler.wake_jitter_seconds() == 3.0

    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "0")
    assert scheduler.wake_jitter_seconds() == 0.0
    assert scheduler.wake_jitter_delay() == 0.0

    # 确定性 RNG 便于断言上限（单机窗口 3 秒）
    class _Rng:
        def uniform(self, a, b):
            return b

    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "45")
    assert scheduler.wake_jitter_delay(rng=_Rng()) == 3.0


# ================================================================ 5) runner 集成：先拿槽位再执行
class _RecDevice:
    instances: list[_RecDevice] = []

    def __init__(self, *args, **kwargs):
        self.stop = kwargs.get("stop")
        self.target = None
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        _RecDevice.instances.append(self)

    def connect(self):
        self.target = "127.0.0.1:10002"
        return self.target

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed or (self.stop is not None and self.stop.is_set()):
            raise InterruptedError("停止")
        return ""

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None

    def swipe(self, _box):
        return ""

    def screenshot(self, *args, **kwargs):
        raise AssertionError("本用例不应截图")


class _FakeRunner:
    def __init__(self, *args, **kwargs):
        self.data = Path(args[2])
        self.stop = args[6]
        self.log = args[7]
        self.observed_maturity_at = None
        self.vision = SimpleNamespace(seedbar_positions=None)

    def set_phase_hook(self, _hook):
        pass


def _install_farm(monkeypatch, *, cycle):
    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=_FakeRunner, PHASE_LABELS={}, STAR_BUNDLE="com.example.star",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 60,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=object)
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_RecDevice))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options", lambda self, _uid: {})
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    _RecDevice.instances.clear()


def test_runner_waits_in_queue_with_position_until_slot_freed(tmp_path, monkeypatch):
    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "0")
    sched = scheduler.WatermarkScheduler(
        sample_provider=lambda: (10.0, 10.0),
        min_parallel=1, max_parallel=1,
    )
    assert sched.acquire(999)  # 占满唯一槽位
    earlier: dict[str, bool] = {}
    t_early = threading.Thread(
        target=lambda: earlier.setdefault("ok", sched.acquire(888)), daemon=True)
    t_early.start()
    deadline = time.time() + 2
    while sched.queue_position(888) == 0 and time.time() < deadline:
        time.sleep(0.01)
    assert sched.queue_position(888) == 1

    ran = threading.Event()
    held_during_cycle: dict[str, bool] = {}

    def cycle(_runner):
        held_during_cycle["held"] = sched.is_holding(77)
        ran.set()
        _runner.observed_maturity_at = time.time() + 60
        return 0, 0

    _install_farm(monkeypatch, cycle=cycle)
    session = runner_module.TaskSession(user_id=77, data_dir=tmp_path)
    manager = TaskManager(data_root=tmp_path, scheduler=sched)
    t_task = threading.Thread(target=manager._run, args=(session, {"address": "127.0.0.1:10002"}),
                              daemon=True)
    t_task.start()

    # 任务排在第 2 位：前方 1 位（888），手机保持未唤醒
    deadline = time.time() + 2
    while sched.queue_position(77) == 0 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    assert sched.queue_position(77) == 2
    assert session.phase == "排队中（前方 1 位）"
    assert session.message == "排队中（前方 1 位）"
    assert not ran.is_set(), "队列未轮到前不得执行控制手机的周期"
    assert session.device is not None
    assert not any("wakeup" in c for c in session.device.calls)

    # 释放 999 → 888 拿到槽位，任务 77 升到第 1 位（前方 0 位）
    assert sched.release(999) is True
    t_early.join(2)
    assert earlier == {"ok": True}
    deadline = time.time() + 2
    while sched.queue_position(77) != 1 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    assert session.phase == "排队中（前方 0 位）"
    assert not ran.is_set()

    # 再释放 888 → 任务 77 立即拿到槽位并执行周期
    assert sched.release(888) is True
    assert ran.wait(3), "拿到槽位后应立即执行本轮"
    assert held_during_cycle == {"held": True}
    session.stop.set()
    t_task.join(5)
    assert not t_task.is_alive()
    # 任务结束后槽位归还
    assert not sched.is_holding(77)
    assert sched.occupancy() == 0
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "排队中（前方" in logs


# ================================================================ 6) Release 直链秒拉
class _FakeResponse:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _opener(payload: bytes):
    def _open(url: str, timeout: float):
        assert timeout > 0
        return _FakeResponse(payload)
    return _open


def test_pull_release_success_rotates_prev_and_verifies(env):
    app_release.save_release(filename="old.hap", data=b"OLD-HAP",
                             version_code=1, version_name="0.1")
    payload = b"NEW-HAP-CONTENT" * 32
    digest = hashlib.sha256(payload).hexdigest()
    meta = app_release.pull_release(
        url="https://github.com/missyouling/StarFriendAssistant/releases/download/v0.2.4/sfa-harmony-signed.hap",
        sha256=digest.upper(),  # 大小写不敏感
        version_code=1000005, version_name="0.2.4", release_notes="Gate 7D",
        opener=_opener(payload),
    )
    assert meta["available"] is True
    assert meta["version_code"] == 1000005 and meta["version_name"] == "0.2.4"
    assert meta["sha256"] == digest and meta["size_bytes"] == len(payload)
    assert app_release.hap_path().read_bytes() == payload
    assert app_release.prev_path().read_bytes() == b"OLD-HAP"
    assert app_release.verify_release_file() == (True, "ok")
    assert sorted(p.name for p in app_release.releases_dir().glob("*.hap")) == [
        "sfa-harmony-latest.hap", "sfa-harmony-prev.hap"]


def test_pull_release_sha_mismatch_keeps_existing(env):
    app_release.save_release(filename="keep.hap", data=b"KEEP-ME",
                             version_code=7, version_name="0.7")
    with pytest.raises(ValueError, match="SHA256"):
        app_release.pull_release(
            url="https://example.test/sfa-harmony-signed.hap",
            sha256="0" * 64, opener=_opener(b"TAMPERED"),
        )
    assert app_release.hap_path().read_bytes() == b"KEEP-ME"
    assert app_release.latest_release()["version_code"] == 7
    assert not app_release.prev_path().exists()
    assert list(app_release.releases_dir().glob("*.tmp")) == []


@pytest.mark.parametrize("url,match", [
    ("http://example.test/a.hap", "HTTPS"),
    ("https://example.test/a.zip", "hap"),
])
def test_pull_release_rejects_bad_url(env, url, match):
    with pytest.raises(ValueError, match=match):
        app_release.pull_release(url=url, opener=_opener(b"X"))


def test_pull_release_rejects_bad_sha_format(env):
    with pytest.raises(ValueError, match="SHA256"):
        app_release.pull_release(url="https://example.test/a.hap", sha256="xyz",
                                 opener=_opener(b"X"))


# ================================================================ 7) metrics 动态并发与排位
def _bind(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


def test_metrics_reports_dynamic_parallel_max_and_queue_position(client, helpers, monkeypatch):
    token = _bind(client, helpers, "g7dm@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Gate 10B：废除水位限流，parallel_max 恒为 max_parallel
    high = scheduler.WatermarkScheduler(sample_provider=lambda: (90.0, 90.0),
                                        min_parallel=2, max_parallel=10)
    monkeypatch.setattr(scheduler, "_default", high)
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["parallel_max"] == 10
    assert body["max_parallel_tasks"] == 10
    assert body["queue_position"] == 0
    assert body["queue_state"] == "ok"

    low = scheduler.WatermarkScheduler(sample_provider=lambda: (10.0, 10.0),
                                       min_parallel=2, max_parallel=10)
    monkeypatch.setattr(scheduler, "_default", low)
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["parallel_max"] == 10
    assert body["queue_position"] == 0


def test_metrics_api_exposes_queue_position_field(client, helpers):
    token = _bind(client, helpers, "g7dq@example.com")
    body = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"}).json()
    assert "queue_position" in body
    assert isinstance(body["queue_position"], int)
    assert body["queue_position"] >= 0


# ================================================================ 8) 管理员拉取接口与脚本
def test_release_pull_route_requires_admin(client, helpers, monkeypatch, env):
    helpers.register(client, "g7dp@example.com")
    denied = client.post("/api/v1/app/release/pull",
                         json={"url": "https://example.test/a.hap"})
    assert denied.status_code in (401, 403)

    from sfa_web import db

    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("g7dp@example.com",))
    called: dict = {}

    def fake_pull(**kwargs):
        called.update(kwargs)
        return app_release.save_release(filename="a.hap", data=b"ADMIN-HAP",
                                        version_code=1000006, version_name="0.3.0")

    monkeypatch.setattr(app_release, "pull_release", fake_pull)
    resp = client.post("/api/v1/app/release/pull", json={
        "url": "https://github.com/o/r/releases/download/v1/sfa-harmony-signed.hap",
        "sha256": "", "version_code": 1000006, "version_name": "0.3.0",
        "release_notes": "pull",
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["release"]["version_code"] == 1000006
    assert called["url"].endswith("sfa-harmony-signed.hap")
    assert called["version_name"] == "0.3.0"


def test_pull_release_script_is_present_and_verifies():
    script = ROOT / "deploy" / "pull_release.sh"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    for token in ("set -euo pipefail", "docker exec", "app_release.pull_release",
                  "verify_release_file", "sfa-web"):
        assert token in text, f"pull_release.sh 缺少 {token}"


# ================================================================ 9) 手册同步
def test_manual_synced_for_gate7d():
    doc = (ROOT / "docs" / "manual" / "01-连接与保活.md").read_text(encoding="utf-8")
    for token in ("/dev/shm/sfa_frames", "质量 75", "15 张", "7 天", "sfa-harmony-prev.hap",
                  "SFA_MIN_PARALLEL", "SFA_MAX_PARALLEL", "排队中（前方 N 位）",
                  "queue_position", "SFA_WAKE_JITTER_SECONDS", "/api/v1/app/release/pull",
                  "deploy/pull_release.sh"):
        assert token in doc, f"手册 01 缺少 {token}"
