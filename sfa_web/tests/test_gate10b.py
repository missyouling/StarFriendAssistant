"""Gate 10B：期望状态自愈 + 三色并发排队 + HDC 最小权限白名单 + 锁屏防呆提醒。

覆盖：
  1. HDC 重连补齐 `need connect-key?` / `please confirm a device` / `target not found`
     与 rc=0 但 stdout 含 `[Fail]` 的情形；
  2. DB v8 期望状态持久化 + 双触发对账器（事件延迟 4s / 定时兜底 / 退避 15→30→60→180）；
  3. 三色并发排队（ok / busy / congested、eta_seconds、queue_label），
     单机低并发永不因 CPU 抖动降容或排队；
  4. HDC 白名单放行（种植全链路、订单、体检、升级）与恶意注入拦截 + [SECURITY] 审计；
  5. 锁屏防呆提醒（种植页 + 向导页）与手册同步。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sfa_web import db, desired_state, reconciler, scheduler, tunnel
from sfa_web.farm_core.hdc_guard import HdcCommandBlockedError, validate_hdc_args

ROOT = Path(__file__).resolve().parents[2]
STAR = "com.atomicservice.6917586830203553346"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


# ================================================================ 1) HDC 重连补齐
def test_reconnect_hints_cover_new_phrases():
    from sfa_web.adapter.device import Device

    hints = Device._RECONNECT_HINTS
    for phrase in ("need connect-key", "please confirm a device", "target not found", "[fail]"):
        assert phrase in hints, f"重连特征缺少 {phrase}"
    assert Device._maybe_reconnect.__doc__


def test_command_treats_rc0_fail_stdout_as_failure_and_reconnects(tmp_path, monkeypatch):
    """rc=0 但 stdout 含 [Fail] 也必须判失败并触发一次透明重连重试。"""
    from sfa_web.adapter.device import Device

    script = tmp_path / "fake_hdc.sh"
    calls = tmp_path / "calls.txt"
    state = tmp_path / "state.txt"
    script.write_text(
        "#!/bin/sh\n"
        "echo \"$@\" >> \"$CALLS\"\n"
        "case \"$*\" in\n"
        "  *tconn*) echo ok; exit 0 ;;\n"
        "  *'echo ok'*) echo ok; exit 0 ;;\n"
        "  *'list targets'*) echo \"$ADDR\"; exit 0 ;;\n"
        "  *'aa force-stop'*)\n"
        "    if [ ! -f \"$STATE\" ]; then\n"
        "      echo \"$ADDR\" > \"$STATE\"\n"
        "      echo \"[Fail]ExecuteCommand need connect-key?\"\n"
        "      exit 0\n"
        "    fi\n"
        "    echo done; exit 0 ;;\n"
        "  *)\n"
        "    echo ok; exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    address = f"127.0.0.1:{sock.getsockname()[1]}"
    try:
        device = Device(str(script), "/bin/sh", address, tmp_path,
                        env={"CALLS": str(calls), "STATE": str(state), "ADDR": address})
        device.log = None
        device.target = address
        result = device.command("shell", "aa", "force-stop", STAR)
        assert result == "done"
        text = calls.read_text(encoding="utf-8")
        assert text.count("tconn") == 1
        assert text.count("aa force-stop") == 2
    finally:
        sock.close()


def test_maybe_reconnect_triggers_on_new_phrases(tmp_path):
    from sfa_web.adapter.device import Device

    device = Device("/bin/sh", "/bin/sh", "127.0.0.1:10002", tmp_path)
    device.log = None
    device._port_listening = lambda: True
    reconnected: list[bool] = []

    def fake_connect(*, verify_screenshot=True):
        reconnected.append(verify_screenshot)
        return device.address

    device.connect = fake_connect
    for phrase in ("ExecuteCommand need connect-key?",
                   "[Fail]please confirm a device",
                   "[Fail]target not found",
                   "[Fail]Device not founded or connected"):
        assert device._maybe_reconnect(phrase) is True
    assert len(reconnected) == 4


# ================================================================ 2) DB v8 期望状态与对账器
def test_db_v8_expected_state_table_and_helpers(env):
    assert db.SCHEMA_VERSION >= 14
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    tables = {row["name"] for row in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "farm_desired_state" in tables
    assert desired_state.get(1)["desired_running"] is False
    desired_state.set_desired(1, True, {"crop": "黄色向日葵", "minutes": 30})
    state = desired_state.get(1)
    assert state["desired_running"] is True
    assert state["config"]["crop"] == "黄色向日葵"
    assert 1 in desired_state.list_running()
    # update_config 不改动 desired_running
    desired_state.update_config(1, {"crop": "白晶菊", "minutes": 20})
    assert desired_state.get(1)["desired_running"] is True
    assert desired_state.get(1)["config"]["crop"] == "白晶菊"
    desired_state.clear(1)
    assert desired_state.get(1)["desired_running"] is False
    assert 1 not in desired_state.list_running()


def test_reconciler_backoff_steps_and_success_reset():
    reconciler.reset_state()
    delays = [reconciler.record_failure(9001) for _ in range(5)]
    assert delays == [15.0, 30.0, 60.0, 180.0, 180.0]
    assert reconciler.in_backoff(9001) is True
    reconciler.record_success(9001)
    assert reconciler.in_backoff(9001) is False
    assert reconciler.record_failure(9001) == 15.0
    reconciler.reset_state()


def test_reconciler_try_resume_requires_online_tunnel_and_starts(env, monkeypatch):
    reconciler.reset_state()
    db.ex("INSERT INTO users(email, role, status, created_at) VALUES (?,?,?,?)",
          ("r@example.com", "user", "active", db.now()))
    user_id = db.q1("SELECT id FROM users WHERE email = 'r@example.com'")["id"]
    tunnel.allocate_port(user_id)
    # 标记为已绑定（claim 过）：写一个 tunnel_token_plain 痕迹
    db.ex("UPDATE devices SET tunnel_token_plain = 't', last_seen_at = ? WHERE user_id = ?",
          (db.now(), user_id))
    desired_state.set_desired(user_id, True, {"crop": "黄色向日葵"})
    started: list[tuple] = []

    class _Manager:
        def status(self, uid):
            return {"running": False}

        def start(self, uid, options):
            started.append((uid, dict(options)))
            return SimpleNamespace(log=lambda text: None)

        def get(self, uid):
            return None

    monkeypatch.setattr(reconciler, "snapshot_config",
                        lambda uid: {"crop": "黄色向日葵", "minutes": 30})
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    assert reconciler._try_resume(user_id, _Manager()) is False
    assert started == []
    monkeypatch.setattr(tunnel, "online", lambda port: True)
    monkeypatch.setattr(reconciler.random, "uniform", lambda a, b: 0.0)
    assert reconciler._try_resume(user_id, _Manager()) is True
    assert started and started[0][0] == user_id
    assert started[0][1]["crop"] == "黄色向日葵"
    reconciler.reset_state()


def test_reconciler_event_trigger_delays_four_seconds(env, monkeypatch):
    reconciler.reset_state()
    db.ex("INSERT INTO users(email, role, status, created_at) VALUES (?,?,?,?)",
          ("e@example.com", "user", "active", db.now()))
    user_id = db.q1("SELECT id FROM users WHERE email = 'e@example.com'")["id"]
    desired_state.set_desired(user_id, True, {"crop": "黄色向日葵"})
    fired: list[float] = []

    def fake_try(uid, tasks=None, *, reason="timer"):
        fired.append(time.monotonic())
        return True

    monkeypatch.setattr(reconciler, "_try_resume", fake_try)
    started = time.monotonic()
    timer = reconciler.schedule_event_reconcile(user_id, None, delay=0.05)
    timer.join(2)
    assert fired and fired[0] - started >= 0.04
    assert reconciler.EVENT_TRIGGER_DELAY_SECONDS == 4.0
    reconciler.reset_state()


def test_reconcile_once_scans_desired_users(env, monkeypatch):
    reconciler.reset_state()
    desired_state.set_desired(801, True, {"crop": "a"})
    desired_state.set_desired(802, False, {"crop": "b"})
    seen: list[int] = []
    monkeypatch.setattr(reconciler, "_try_resume",
                        lambda uid, tasks=None, *, reason="timer": (seen.append(uid), True)[1])
    assert reconciler.reconcile_once(None) == [801]
    assert seen == [801]
    reconciler.reset_state()


def test_task_start_stop_updates_desired_state(client, helpers, monkeypatch):
    token = _bind_token(client, helpers, "g10b-desired@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    user_id = db.q1("SELECT id FROM users WHERE email = 'g10b-desired@example.com'")["id"]
    # 绑定设备后让隧道在线、任务立即结束（避免真实 hdc）
    monkeypatch.setattr(tunnel, "online", lambda port: True)
    manager = client.app.state.tasks

    def fake_start(uid, options):
        session = SimpleNamespace(snapshot=lambda: {"running": True, "status": "running"})
        session.log = lambda text: None
        return session

    monkeypatch.setattr(manager, "start", fake_start)
    monkeypatch.setattr(manager, "stop", lambda uid: {"stopped": True})
    monkeypatch.setattr(manager, "status", lambda uid: {"running": False})
    monkeypatch.setattr(manager, "capacity", lambda: {"max": 20, "running": 0, "left": 20})
    # Gate 16C：空作物防呆后，启动前先保存循环作物配置
    saved_cfg = client.put("/api/v1/config/farm", headers=headers,
                           json={"value": {"crop": "黄色向日葵"}})
    assert saved_cfg.status_code == 200, saved_cfg.text
    resp = client.post("/api/v1/task/start", headers=headers, json={})
    assert resp.status_code == 200, resp.text
    assert desired_state.get(user_id)["desired_running"] is True
    assert desired_state.get(user_id)["config"]  # 启动时写入完整配置快照
    resp = client.post("/api/v1/task/stop", headers=headers, json={})
    assert resp.status_code == 200
    assert desired_state.get(user_id)["desired_running"] is False


def test_metrics_expose_desired_and_resume_waiting(client, helpers, monkeypatch):
    token = _bind_token(client, helpers, "g10b-resume@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    user_id = db.q1("SELECT id FROM users WHERE email = 'g10b-resume@example.com'")["id"]
    desired_state.set_desired(user_id, True, {"crop": "黄色向日葵"})
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["desired_running"] is True
    assert body["resume_waiting"] is True
    desired_state.clear(user_id)
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["desired_running"] is False and body["resume_waiting"] is False
    # 前端种植页与状态页都消费 resume_waiting
    farm_js = _static("farm.js")
    monitor_js = _static("monitor.js")
    assert "resume_waiting" in farm_js and "等待隧道恢复后自动续种" in farm_js
    assert "resume_waiting" in monitor_js and "等待隧道恢复后自动续种" in monitor_js


def test_frps_new_proxy_schedules_reconcile(client, helpers, monkeypatch):
    _register(client, helpers, "g10b-frp@example.com", bind=True)
    user_id = db.q1("SELECT id FROM users WHERE email = 'g10b-frp@example.com'")["id"]
    device = tunnel.device_for(user_id)
    scheduled: list[tuple] = []
    monkeypatch.setattr(reconciler, "schedule_event_reconcile",
                        lambda uid, tasks=None, **kw: scheduled.append((uid, kw)) or None)
    from sfa_web import security

    secret = "known-secret-for-test"
    db.ex("UPDATE devices SET secret_hash = ? WHERE id = ?",
          (security.digest(secret), device["id"]))
    resp = client.post("/internal/frp-auth", json={
        "op": "NewProxy",
        "content": {
            "user": {"user": device["frp_user"]},
            "remote_port": device["remote_port"],
            "proxy_type": "tcp",
            "metadatas": {"user": device["frp_user"], "secret": secret},
        },
    })
    assert resp.status_code == 200
    assert scheduled and scheduled[0][0] == user_id


def test_upgrade_completion_triggers_reconcile_once(client, helpers, monkeypatch):
    from sfa_web import app_release

    token = _bind_token(client, helpers, "g10b-upg@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    user_id = db.q1("SELECT id FROM users WHERE email = 'g10b-upg@example.com'")["id"]
    app_release.set_upgrade_state("installing", "安装中", 1000011)
    monkeypatch.setattr(app_release, "latest_release",
                        lambda: {"available": True, "version_code": 1000011,
                                 "version_name": "0.2.10"})
    scheduled: list[tuple] = []
    monkeypatch.setattr(reconciler, "schedule_event_reconcile",
                        lambda uid, tasks=None, **kw: scheduled.append((uid, kw)) or None)
    resp = client.post("/api/v1/link/ping", headers=headers,
                       json={"app_version_code": 1000011, "app_version_name": "0.2.10"})
    assert resp.status_code == 200
    assert scheduled and scheduled[0][0] == user_id and scheduled[0][1].get("reason") == "upgrade-reconnected"
    # 第二次心跳状态已是 done，不再重复触发
    client.post("/api/v1/link/ping", headers=headers,
                json={"app_version_code": 1000011, "app_version_name": "0.2.10"})
    assert len(scheduled) == 1


# ================================================================ 3) 三色并发排队
def test_queue_metrics_three_states_and_labels():
    # ok：无排队且占比 < 70%
    sched = scheduler.ConcurrencyScheduler(pressure_provider=lambda: False,
                                           max_parallel=10, min_parallel=1)
    m = sched.queue_metrics()
    assert m["queue_state"] == "ok" and m["queued_tasks"] == 0
    assert m["eta_seconds"] == 0 and m["queue_label"] == "运行顺畅"
    assert m["active_tasks"] == 0 and m["max_parallel_tasks"] == 10
    # busy：占比 >= 70%（7/10）无排队
    for i in range(7):
        assert sched.acquire(f"a{i}") is True
    m = sched.queue_metrics()
    assert m["queue_state"] == "busy" and m["queue_label"] == "较繁忙"
    assert m["eta_seconds"] == 0
    # congested：占满上限后新任务排队
    for i in range(7, 10):
        assert sched.acquire(f"a{i}") is True
    result: dict[str, bool] = {}
    t = threading.Thread(target=lambda: result.setdefault("ok", sched.acquire("waiter")),
                         daemon=True)
    t.start()
    deadline = time.time() + 2
    while sched.queue_position("waiter") == 0 and time.time() < deadline:
        time.sleep(0.01)
    sched.record_round(60.0)
    m = sched.queue_metrics()
    assert m["queue_state"] == "congested"
    assert m["queued_tasks"] == 1
    assert m["eta_seconds"] >= 1
    assert "排队中" in m["queue_label"] and "1 人等待" in m["queue_label"]
    assert "预计延迟约" in m["queue_label"]
    sched.release("a0")
    t.join(2)
    assert result == {"ok": True}
    assert sched.queue_metrics()["queued_tasks"] == 0


def test_single_device_never_throttled_by_cpu_jitter():
    """单机/低并发（active ≤ 2）永不因 CPU 抖动被降容或排队。"""
    sched = scheduler.ConcurrencyScheduler(pressure_provider=lambda: True,
                                           sample_provider=lambda: (99.0, 99.0),
                                           max_parallel=20, min_parallel=4)
    assert sched.target_parallel() == 20, "CPU 99% 也不降容"
    seen: list[int] = []
    assert sched.acquire("single", on_queue=seen.append) is True
    assert seen == [], "单机第一台直接放行不排队"
    assert sched._can_admit() is True
    assert sched.acquire("second") is True
    assert sched._can_admit() is False, "active >= 2 且资源压力大才停止进场"
    assert sched.queue_metrics()["queue_state"] == "busy"


def test_metrics_expose_three_color_fields(client, helpers):
    token = _bind_token(client, helpers, "g10b-queue@example.com")
    body = client.get("/api/v1/metrics",
                      headers={"Authorization": f"Bearer {token}"}).json()
    for key in ("active_tasks", "max_parallel_tasks", "queued_tasks", "queue_state",
                "eta_seconds", "queue_label"):
        assert key in body, f"metrics 缺少 {key}"
    assert body["queue_state"] in ("ok", "busy", "congested")
    assert body["max_parallel_tasks"] == 20
    assert isinstance(body["eta_seconds"], int) and body["eta_seconds"] == 0
    assert "水位" not in body["queue_label"]
    js = _static("monitor.js")
    for token_ in ("active_tasks", "max_parallel_tasks", "queue_state", "eta_seconds",
                   "queue_label", "congested", "busy", "stat-sub"):
        assert token_ in js, f"monitor.js 缺少 {token_}"
    assert "水位限流" not in js
    css = _static("app.css")
    assert ".status-col .v.warn" in css
    assert ".stat-sub.bad" in css


# ================================================================ 4) HDC 白名单
def test_hdc_whitelist_allows_normal_operations(tmp_path):
    hap = tmp_path / "release.hap"
    hap.write_bytes(b"HAP")
    dirs = [tmp_path]
    allowed = [
        ("start",),
        ("tconn", "127.0.0.1:10002"),
        ("tconn", "127.0.0.1:10002", "-remove"),
        ("list", "targets"),
        ("shell", "echo", "ok"),
        ("shell", "power-shell", "wakeup"),
        ("shell", "power-shell", "suspend"),
        ("shell", "uitest", "uiInput", "click", "100", "200"),
        ("shell", "uitest", "uiInput", "swipe", "100", "200", "100", "800", "600"),
        ("shell", "uitest", "uiInput", "keyEvent", "Back"),
        ("shell", "uitest", "uiInput", "keyEvent", "Home"),
        ("shell", "uinput", "-T", "-d", "100", "200", "-i", "40", "-u", "100", "200"),
        ("shell", "aa", "start", "-a", "EntryAbility", "-b", STAR),
        ("shell", "aa", "force-stop", STAR),
        ("shell", "aa", "start", "-a", "EntryAbility", "-b", "com.mozuiapp.sfa"),
        ("shell", "bm", "get", "--udid"),
        ("shell", "bm", "dump", "-n", STAR),
        ("shell", "snapshot_display", "-f", "/data/local/tmp/sfa_capture.jpeg"),
        ("shell", "uitest", "dumpLayout"),
        ("shell", "hidumper", "-s", "WindowManagerService", "-a", "-a"),
        ("file", "recv", "/data/local/tmp/sfa_capture.jpeg", str(tmp_path / "local.jpeg")),
        ("install", "-r", str(hap)),
    ]
    for args in allowed:
        validate_hdc_args(args, release_dirs=dirs)


@pytest.mark.parametrize("bad", [
    ("shell", "rm", "-rf", "/data"),
    ("shell", "aa", "start", "-b", "com.tencent.mm"),
    ("shell", "aa", "force-stop", "com.eg.android.AlipayGphone"),
    ("shell", "bm", "dump", "-n", "com.tencent.mm"),
    ("shell", "cat", "/storage/emulated/0/DCIM/a.jpg"),
    ("file", "recv", "/storage/emulated/0/DCIM/a.jpg", "/tmp/a.jpg"),
    ("file", "recv", "/data/local/tmp/../secret", "/tmp/a"),
    ("shell", "snapshot_display", "-f", "/storage/emulated/0/x.jpeg"),
    ("shell", "echo", "ok; rm -rf /"),
    ("shell", "echo", "ok | sh"),
    ("shell", "echo", "$(id)"),
    ("shell", "echo", "a>b"),
    ("shell", "echo", "a\nb"),
    ("tconn", "192.168.1.5:10002"),
    ("shell", "uitest", "uiInput", "keyEvent", "Power; rm"),
    ("shell", "uinput", "-T", "-d", "1", "2", "-i", "40", "-u", "x", "y"),
    ("install", "-r", "/etc/passwd.hap"),
    ("shell", "reboot"),
])
def test_hdc_whitelist_blocks_injection(bad):
    with pytest.raises(HdcCommandBlockedError):
        validate_hdc_args(bad, user_id=42)


def test_hdc_block_writes_security_audit(env):
    db.ex("INSERT INTO users(email, role, status, created_at) VALUES (?,?,?,?)",
          ("sec@example.com", "user", "active", db.now()))
    user_id = db.q1("SELECT id FROM users WHERE email = 'sec@example.com'")["id"]
    with pytest.raises(HdcCommandBlockedError):
        validate_hdc_args(("shell", "rm", "-rf", "/"), user_id=user_id)
    row = db.q1("SELECT * FROM audit_log WHERE action = 'hdc.blocked' ORDER BY id DESC LIMIT 1")
    assert row is not None
    assert row["actor_id"] == user_id
    assert "[SECURITY]" in row["detail"]
    assert "rm -rf /" in row["detail"]


# ================================================================ 5) 锁屏防呆与手册
def test_lock_screen_hints_on_farm_and_onboarding():
    farm_html = _template("farm.html")
    assert 'id="close-star-lock-hint"' in farm_html
    for token in ("需手机关闭锁屏密码", "烧屏风险"):
        assert token in farm_html, f"种植页缺少锁屏提示 {token}"
    # Gate 10C：向导页顶部准备条以紧凑徽标提示「关闭锁屏密码」
    onboarding = _template("onboarding.html")
    assert "关闭锁屏密码" in onboarding
    assert 'id="onboardingPrep"' in onboarding
    css = _static("app.css")
    assert ".farm-lock-hint" in css


def test_manuals_synced_for_gate10b():
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 10B", "farm_desired_running", "对账器", "180 秒封顶",
                  "active_tasks", "queued_tasks", "queue_state", "eta_seconds", "queue_label",
                  "HDC 白名单", "HdcCommandBlockedError"):
        assert token in doc1, f"手册 01 缺少 {token}"
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 10B", "期望状态", "锁屏密码", "烧屏风险", "并发排队"):
        assert token in doc2, f"手册 02 缺少 {token}"
    doc5 = _text(ROOT / "docs" / "manual" / "05-运行日志与排障.md")
    for token in ("Gate 10B", "[SECURITY]", "hdc.blocked", "期望状态对账器", "等待隧道恢复后自动续种"):
        assert token in doc5, f"手册 05 缺少 {token}"
