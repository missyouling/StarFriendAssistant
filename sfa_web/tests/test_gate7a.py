"""Gate 7A：VPS 客户端版本库 + 两段式异步 HDC 远程升级。

覆盖：
  1. 版本库：GET /app/release/latest（无包 available=false / 有包元数据）、
     POST /app/release/upload（管理员、后缀/体积校验、sha256/size 计算、非管理员 403）；
  2. 心跳版本上报：link/ping 可选 app_version_code/app_version_name，旧客户端兼容；
  3. metrics 返回 app_version_code / app_version_name / latest_release / has_update / upgrade；
  4. 两段式升级：任务执行中 409、SHA256 不一致中止并清理、命令顺序与 nohup 脱钩、
     重连上报新版本自动 done、并发互斥；
  5. 真实 bundle_name 从 AppScope/app.json5 读取。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sfa_web import app_release, db, upgrade
from sfa_web.adapter.runner import TaskSession

ROOT = Path(__file__).resolve().parents[2]


def _bind(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert payload["ok"] is True, payload
    return payload["device_token"]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_release(env_path: Path, *, data: bytes = b"HAP-DATA", version_code: int = 1000001,
                  version_name: str = "0.2.0", sha: str | None = None,
                  bundle: str = "") -> dict:
    folder = env_path / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    hap = folder / app_release.HAP_NAME
    hap.write_bytes(data)
    digest = sha or hashlib.sha256(data).hexdigest()
    meta = {
        "version_code": version_code,
        "version_name": version_name,
        "bundle_name": bundle or app_release.bundle_name(),
        "sha256": digest,
        "size_bytes": len(data),
        "release_notes": "测试版本",
        "updated_at": int(time.time()),
    }
    (folder / app_release.META_NAME).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def _promote_admin(email: str, monkeypatch) -> None:
    from sfa_web import config

    monkeypatch.setenv("SFA_ADMIN_EMAILS", email)
    config.configure()


# ---------------------------------------------------------------- 1) 版本库接口
def test_release_latest_unavailable_when_empty(client, helpers):
    token = _bind(client, helpers, "r1@example.com")
    body = client.get("/api/v1/app/release/latest", headers=_bearer(token)).json()
    assert body["ok"] is True
    assert body["release"]["available"] is False
    assert body["bundle_name"] == "com.mozuiapp.sfa"


def test_release_upload_requires_admin(client, helpers):
    helpers.register(client, "r2@example.com")
    resp = client.post("/api/v1/app/release/upload",
                       files={"file": ("a.hap", b"data", "application/octet-stream")})
    assert resp.status_code == 403


def test_release_upload_rejects_bad_suffix_and_empty(client, helpers, monkeypatch, env):
    email = "r3@example.com"
    _promote_admin(email, monkeypatch)
    helpers.register(client, email)
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))
    bad = client.post("/api/v1/app/release/upload",
                      files={"file": ("notes.txt", b"data", "text/plain")})
    assert bad.status_code == 400
    assert "hap" in bad.json()["msg"].lower()
    empty = client.post("/api/v1/app/release/upload",
                        files={"file": ("empty.hap", b"", "application/octet-stream")})
    assert empty.status_code == 400


def test_release_upload_and_latest_roundtrip(client, helpers, monkeypatch, env):
    email = "r4@example.com"
    _promote_admin(email, monkeypatch)
    helpers.register(client, email)
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))
    payload = b"\x00HAP-CONTENT-" * 100
    resp = client.post(
        "/api/v1/app/release/upload",
        files={"file": ("sfa-harmony-signed.hap", payload, "application/octet-stream")},
        data={"version_code": "1000002", "version_name": "0.3.0", "release_notes": "Gate 7A"},
    )
    assert resp.status_code == 200, resp.text
    meta = resp.json()["release"]
    assert meta["available"] is True
    assert meta["version_code"] == 1000002
    assert meta["version_name"] == "0.3.0"
    assert meta["size_bytes"] == len(payload)
    assert meta["sha256"] == hashlib.sha256(payload).hexdigest()
    assert app_release.hap_path().read_bytes() == payload
    # 非管理员也能读 latest
    token = _bind(client, helpers, "r4b@example.com")
    latest = client.get("/api/v1/app/release/latest", headers=_bearer(token)).json()["release"]
    assert latest["version_code"] == 1000002
    assert latest["release_notes"] == "Gate 7A"


def test_release_upload_rejects_oversize(client, helpers, monkeypatch, env):
    email = "r5@example.com"
    _promote_admin(email, monkeypatch)
    helpers.register(client, email)
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))
    monkeypatch.setattr(app_release, "MAX_HAP_BYTES", 1024)
    resp = client.post("/api/v1/app/release/upload",
                       files={"file": ("big.hap", b"x" * 2048, "application/octet-stream")})
    assert resp.status_code == 400
    assert "上限" in resp.json()["msg"]
    assert not app_release.hap_path().exists()


# ---------------------------------------------------------------- 2) 心跳版本上报
def test_link_ping_version_fields_and_backward_compat(client, helpers):
    token = _bind(client, helpers, "r6@example.com")
    h = _bearer(token)
    # 旧客户端：空体仍 200
    assert client.post("/api/v1/link/ping", headers=h).status_code == 200
    resp = client.post("/api/v1/link/ping", headers=h,
                       json={"app_version_code": 1000000, "app_version_name": "0.1.0"})
    assert resp.status_code == 200
    row = db.q1("SELECT app_version_code, app_version_name FROM devices ORDER BY id DESC LIMIT 1")
    assert row["app_version_code"] == 1000000
    assert row["app_version_name"] == "0.1.0"
    # 负版本号被 pydantic 拒绝
    assert client.post("/api/v1/link/ping", headers=h,
                       json={"app_version_code": -1}).status_code == 422


def test_metrics_exposes_release_and_update_flags(client, helpers, env):
    token = _bind(client, helpers, "r7@example.com")
    h = _bearer(token)
    _make_release(env, version_code=1000001, version_name="0.2.0")
    client.post("/api/v1/link/ping", headers=h,
                json={"app_version_code": 1000000, "app_version_name": "0.1.0"})
    body = client.get("/api/v1/metrics", headers=h).json()
    assert body["app_version_code"] == 1000000
    assert body["app_version_name"] == "0.1.0"
    assert body["latest_release"]["available"] is True
    assert body["latest_release"]["version_code"] == 1000001
    assert body["has_update"] is True
    assert body["upgrade"]["status"] == "idle"
    assert "message" in body["upgrade"] and "updated_at" in body["upgrade"]
    # 设备已是新版 → has_update=False
    client.post("/api/v1/link/ping", headers=h,
                json={"app_version_code": 1000001, "app_version_name": "0.2.0"})
    assert client.get("/api/v1/metrics", headers=h).json()["has_update"] is False


# ---------------------------------------------------------------- 3) bundle_name 来源
def test_bundle_name_reads_real_app_json5():
    app = app_release._read_app_json5()
    assert app.get("bundleName") == "com.mozuiapp.sfa"
    assert app_release.bundle_name() == "com.mozuiapp.sfa"


def test_detached_install_command_is_nohup_wrapped():
    args = upgrade.detached_install_command(10002, "com.mozuiapp.sfa")
    assert args[:3] == ["-t", "127.0.0.1:10002", "shell"]
    cmd = args[3]
    assert cmd.startswith("nohup sh -c '")
    assert "sleep 1" in cmd and "bm install -p /data/local/tmp/sfa_update.hap -r" in cmd
    assert "rm -f /data/local/tmp/sfa_update.hap" in cmd
    assert "aa start -a EntryAbility -b com.mozuiapp.sfa" in cmd
    assert "/data/local/tmp/sfa_upgrade.log 2>&1 &" in cmd


# ---------------------------------------------------------------- 4) 两段式推送
class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _setup_user_with_device(email: str = "up@example.com") -> int:
    user_id = db.ex("INSERT INTO users(email, role, created_at) VALUES (?, 'user', 0)", (email,))
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "up", "harmony", "th-up", "sh-up", f"u{user_id}", 10995, 1),
        )
    return user_id


def _patch_online(monkeypatch, online: bool = True):
    from sfa_web import tunnel

    monkeypatch.setattr(tunnel, "online", lambda _port: online)


def test_push_rejects_when_task_executing(env, monkeypatch):
    user_id = _setup_user_with_device("up-busy@example.com")
    _make_release(env)
    _patch_online(monkeypatch, True)
    task = {"running": True, "phase": "收获"}
    with pytest.raises(upgrade.UpgradeError) as exc:
        upgrade.push_upgrade(user_id=user_id, task=task,
                             runner=lambda *a, **k: _FakeCompleted())
    assert exc.value.status == 409
    assert "等待当前操作完成" in str(exc.value)


def test_push_rejects_when_tunnel_offline(env, monkeypatch):
    user_id = _setup_user_with_device("up-off@example.com")
    _make_release(env)
    _patch_online(monkeypatch, False)
    with pytest.raises(upgrade.UpgradeError) as exc:
        upgrade.push_upgrade(user_id=user_id, task={"running": False},
                             runner=lambda *a, **k: _FakeCompleted())
    assert exc.value.status == 409
    assert "不在线" in str(exc.value)


def test_push_rejects_when_release_sha_mismatch(env, monkeypatch):
    user_id = _setup_user_with_device("up-sha@example.com")
    _make_release(env, sha="0" * 64)
    _patch_online(monkeypatch, True)
    with pytest.raises(upgrade.UpgradeError) as exc:
        upgrade.push_upgrade(user_id=user_id, task={"running": False},
                             runner=lambda *a, **k: _FakeCompleted())
    assert "SHA256" in str(exc.value)


def _hdc_runner(meta, calls, *, file_rc=0, file_out="FileTransfer finish", file_err=""):
    """构造 fake runner：tconn / list targets 正常，file send 与 sha256sum 按需返回。"""

    def runner(args, timeout=120.0):
        calls.append(list(args))
        if "tconn" in args[0]:
            return _FakeCompleted(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _FakeCompleted(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _FakeCompleted(file_rc, file_out, file_err)
        if "sha256sum" in " ".join(args):
            return _FakeCompleted(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        return _FakeCompleted(0, "ok")

    return runner


def test_push_two_stage_success_and_done_on_reconnect(env, monkeypatch):
    user_id = _setup_user_with_device("up-ok@example.com")
    data = b"NEW-HAP-BYTES"
    meta = _make_release(env, data=data, version_code=1000001, version_name="0.2.0")
    _patch_online(monkeypatch, True)
    calls: list[list[str]] = []
    runner = _hdc_runner(meta, calls)

    state = upgrade.push_upgrade(user_id=user_id, task={"running": False}, runner=runner)
    assert state["status"] == "installing"
    # 步骤 0：先 tconn + list targets 确保 hdc 会话表有该目标（热修）
    assert calls[0] == ["tconn", "127.0.0.1:10995"]
    assert calls[1][:2] == ["list", "targets"]
    # 第一步：file send 到固定临时路径
    assert calls[2][:4] == ["-t", "127.0.0.1:10995", "file", "send"]
    assert calls[2][-1] == "/data/local/tmp/sfa_update.hap"
    # 第二步：手机端 sha256sum 校验（单串命令，避免参数被 shell 拆分）
    assert calls[3][2:] == ["shell", "sha256sum /data/local/tmp/sfa_update.hap"]
    # 第三步：nohup 脱钩安装 + 拉起，bundle 来自真实配置
    cmd = calls[4][3]
    assert cmd.startswith("nohup sh -c '")
    assert "aa start -a EntryAbility -b com.mozuiapp.sfa" in cmd
    # 新版本重连上报 → 自动 done
    upgrade.record_device_version(1, 1000001, "0.2.0")
    final = app_release.get_upgrade_state()
    assert final["status"] == "done"
    assert "已安装" in final["message"]


def test_push_aborts_and_cleans_when_remote_sha_mismatch(env, monkeypatch):
    user_id = _setup_user_with_device("up-badsha@example.com")
    _make_release(env, data=b"AAA", version_code=1000001)
    _patch_online(monkeypatch, True)
    calls: list[list[str]] = []
    bad = {"sha256": "f" * 64}
    runner = _hdc_runner(bad, calls, file_out="ok")

    state = upgrade.push_upgrade(user_id=user_id, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "SHA256" in state["message"]
    # 清理临时文件，且绝不下发安装命令
    assert any("rm" in c and "/data/local/tmp/sfa_update.hap" in c for c in calls)
    assert not any("nohup" in " ".join(c) for c in calls)


def test_push_aborts_when_file_send_fails(env, monkeypatch):
    user_id = _setup_user_with_device("up-sendfail@example.com")
    _make_release(env, data=b"BBB", version_code=1000001)
    _patch_online(monkeypatch, True)
    calls: list[list[str]] = []
    runner = _hdc_runner({"sha256": "0" * 64}, calls, file_rc=1, file_out="", file_err="transfer failed")

    state = upgrade.push_upgrade(user_id=user_id, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "传输失败" in state["message"]
    # 已做过 tconn/list，file send 失败后直接中止，不再校验或安装
    assert any("file" in " ".join(c) for c in calls)
    assert not any("sha256sum" in " ".join(c) for c in calls)
    assert not any("nohup" in " ".join(c) for c in calls)


def test_push_api_returns_409_when_task_running(client, helpers, monkeypatch, env):
    token = _bind(client, helpers, "r8@example.com")
    _make_release(env)
    _patch_online(monkeypatch, True)
    user = db.q1("SELECT id FROM users WHERE email = 'r8@example.com'")
    session = TaskSession(user_id=user["id"], data_dir=env, status="running", phase="收获")
    monkeypatch.setattr(client.app.state.tasks, "status",
                        lambda _uid: {"running": True, "phase": "收获", "status": "running"})
    monkeypatch.setattr(client.app.state.tasks, "get", lambda _uid: session)
    resp = client.post("/api/v1/app/upgrade/push", headers=_bearer(token))
    assert resp.status_code == 409
    assert "等待当前操作完成" in resp.json()["msg"]


def test_push_api_triggers_async_and_marks_installing(client, helpers, monkeypatch, env):
    token = _bind(client, helpers, "r9@example.com")
    meta = _make_release(env, data=b"HAP", version_code=1000001)
    _patch_online(monkeypatch, True)

    def fake_async(*, user_id, task, logger=None, runner=upgrade._run_hdc):
        app_release.set_upgrade_state("installing", "已下发脱钩安装命令", 1000001)
        return app_release.get_upgrade_state()

    monkeypatch.setattr(upgrade, "start_upgrade_async", fake_async)
    resp = client.post("/api/v1/app/upgrade/push", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["upgrade"]["status"] == "installing"
    metrics = client.get("/api/v1/metrics", headers=_bearer(token)).json()
    assert metrics["upgrade"]["status"] == "installing"
    _ = meta


def test_push_api_mutual_exclusion(env, monkeypatch):
    user_id = _setup_user_with_device("up-lock@example.com")
    _make_release(env)
    _patch_online(monkeypatch, True)
    # 占用互斥锁 → 第二次调用立即 409
    assert upgrade._lock.acquire(blocking=False)
    try:
        with pytest.raises(upgrade.UpgradeError) as exc:
            upgrade.push_upgrade(user_id=user_id, task={"running": False},
                                 runner=lambda *a, **k: _FakeCompleted())
        assert exc.value.status == 409
        assert "进行中" in str(exc.value)
    finally:
        upgrade._lock.release()


def test_start_upgrade_async_runs_in_background(env, monkeypatch):
    user_id = _setup_user_with_device("up-bg@example.com")
    meta = _make_release(env, data=b"BG-HAP", version_code=1000001)
    _patch_online(monkeypatch, True)
    calls: list[list[str]] = []
    runner = _hdc_runner(meta, calls, file_out="ok")

    state = upgrade.start_upgrade_async(user_id=user_id, task={"running": False}, runner=runner)
    assert state["status"] in {"pushing", "verifying", "installing", "idle"}
    deadline = time.time() + 5
    while time.time() < deadline and app_release.get_upgrade_state()["status"] != "installing":
        time.sleep(0.05)
    assert app_release.get_upgrade_state()["status"] == "installing"
    assert any("file" in " ".join(c) for c in calls)
    assert any("nohup" in " ".join(c) for c in calls)
    # 后台线程结束后锁已释放
    deadline = time.time() + 2
    while time.time() < deadline and upgrade._lock.locked():
        time.sleep(0.05)
    assert not upgrade._lock.locked()


def test_upgrade_snapshot_idle_done_when_current(env):
    user_id = _setup_user_with_device("up-snap@example.com")
    _make_release(env, version_code=1000001)
    device = {"app_version_code": 1000001, "app_version_name": "0.2.0"}
    snap = upgrade.upgrade_snapshot(user_id, device, {"running": False})
    assert snap["has_update"] is False
    assert snap["upgrade"]["status"] == "done"
    device_old = {"app_version_code": 1000000, "app_version_name": "0.1.0"}
    snap2 = upgrade.upgrade_snapshot(user_id, device_old, {"running": False})
    assert snap2["has_update"] is True
    _ = SimpleNamespace


# ---------------------------------------------------------------- 5) Web / App 静态校验
def test_web_connect_page_has_release_card_and_external_script(client, helpers):
    helpers.register(client, "r10@example.com")
    # 绑定设备后 /app/connect 兼容跳转到服务状态默认主页（内含升级卡片）
    client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket("r10@example.com")})
    body = client.get("/app/connect").text
    for marker in ('id="clientReleasePanel"', 'id="btnPushUpgrade"', 'id="relLatest"',
                   'id="relDevice"', 'id="relStatus"', "/static/release.js?v="):
        assert marker in body, f"连接页缺少 {marker}"
    js = (ROOT / "sfa_web" / "static" / "release.js").read_text(encoding="utf-8")
    for token in ("/api/v1/metrics", "/api/v1/app/upgrade/push", "has_update",
                  "latest_release", "app_version_code", "旧版客户端", "确认推送最新客户端到手机"):
        assert token in js, f"release.js 缺少 {token}"
    assert "Math.random" not in js


def test_harmony_version_bumped_and_upgrade_ui_wired():
    app = json.loads((ROOT / "sfa_harmony" / "AppScope" / "app.json5").read_text(encoding="utf-8"))["app"]
    # Gate 7C 起版本号随发版递增，这里只断言「不低于 1000002」并保持单调
    assert app["versionCode"] >= 1000002
    assert app["versionName"]
    ets = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
    api = (ets / "service" / "ApiClient.ets").read_text(encoding="utf-8")
    assert "app_version_code" in api and "pushUpgrade(" in api
    assert "/api/v1/app/upgrade/push" in api
    tab = (ets / "view" / "ConnectTab.ets").read_text(encoding="utf-8")
    assert "bundleManager.getBundleInfoForSelfSync" in tab
    assert "has_update" in tab and "confirmUpgrade" in tab and "triggerUpgrade" in tab
    assert "POST /api/v1/app/upgrade/push" in tab or "pushUpgrade()" in tab
    models = (ets / "model" / "Models.ets").read_text(encoding="utf-8")
    assert "class LatestRelease" in models and "class UpgradeState" in models
    assert "class PingBody" in models and "class UpgradePushResponse" in models
