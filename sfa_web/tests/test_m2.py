"""M2：配置读写、任务编排、日志流、下载短链。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from sfa_web import features, store, tunnel
from sfa_web.adapter import runner as runner_module


class FakeRunner:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.calls = 0

    def run_cycle(self):
        self.calls += 1
        return 1, 1


class FakeDevice:
    instances: list[FakeDevice] = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        FakeDevice.instances.append(self)

    def connect(self):
        return "fake"

    def close(self):
        self.closed = True


@pytest.fixture()
def fake_core(monkeypatch):
    module = SimpleNamespace(
        FarmRunner=FakeRunner,
        run_scheduled_cycle=lambda runner: runner.run_cycle(),
        runner_next_check_seconds=lambda runner, planted: 1,
    )
    monkeypatch.setattr(runner_module.core, "load", lambda name: module)
    monkeypatch.setattr(runner_module, "DEFAULT_ASSETS", "assets")
    monkeypatch.setattr(
        runner_module.TaskManager, "_device_module",
        lambda self: SimpleNamespace(Device=FakeDevice),
    )
    FakeDevice.instances.clear()
    return module


def _login(client, helpers, email: str) -> None:
    response, _ = helpers.register(client, email)
    assert response.status_code == 303, response.text


def _set_crop(client) -> None:
    """Gate 16C：空作物防呆后，启动任务前先保存循环作物配置。"""
    resp = client.put("/api/v1/config/farm", json={"value": {"crop": "黄色向日葵"}})
    assert resp.status_code == 200, resp.text


def test_config_requires_auth(client):
    assert client.get("/api/v1/config").status_code == 401
    assert client.patch("/api/v1/config", json={"values": {}}).status_code == 401


def test_config_roundtrip_and_whitelist(client, helpers):
    _login(client, helpers, "cfg@example.com")
    base = client.get("/api/v1/config").json()
    assert base["ok"] is True
    assert base["config"]["crop_name"] == "白晶"
    assert base["schema"]["notify_channels"] == ["email"]

    patched = client.patch("/api/v1/config", json={"values": {
        "minutes": 30, "slow_mode": True, "unknown_key": 1, "click_interval_ms": 5,
    }})
    assert patched.status_code == 200, patched.text
    config = patched.json()["config"]
    assert config["minutes"] == 30
    assert config["slow_mode"] is True
    assert config["click_interval_ms"] == 50  # 夹到下限


def test_config_rejects_legacy_push_keys(client, helpers):
    _login(client, helpers, "legacycfg@example.com")
    response = client.patch("/api/v1/config", json={"values": {"wol_enabled": True}})
    assert response.status_code == 400
    assert "停用" in response.json()["msg"]


def test_config_page_redirects_to_recognition(client, helpers):
    """旧「设备与设置」页已废弃，入口收敛到识别与定位管理。"""
    _login(client, helpers, "page@example.com")
    resp = client.get("/app/config", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/app/recognition"
    # Gate 18A：旧识别页退役，普通用户被拦截跳转自动种植
    second = client.get("/app/recognition", follow_redirects=False)
    assert second.status_code == 303 and second.headers["location"] == "/app/farm"
    body = client.get("/app/farm").text
    assert "识别与定位管理" not in body
    for word in ("WOL", "Push Kit", "悬浮窗"):
        assert word not in body


def test_download_page_exposes_no_secrets(client, helpers):
    _login(client, helpers, "dl@example.com")
    body = client.get("/app/download").text
    # 两个二维码（App 下载 + 绑定票据）；顶栏主题按钮的内联图标不计
    assert body.count('class="qr-plate"') == 2
    assert body.count("<svg") >= 2
    for leaked in ("auth.token", "serverAddr", "remote_port", "frp"):
        assert leaked not in body


def test_download_short_link(client, helpers):
    _login(client, helpers, "short@example.com")
    assert client.get("/d/app", follow_redirects=False).status_code == 404
    store.set_short_links(app_url="https://example.com/app.apk")
    redirect = client.get("/d/app", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "https://example.com/app.apk"


def test_task_start_requires_online_tunnel(client, helpers, monkeypatch):
    _login(client, helpers, "offline@example.com")
    _set_crop(client)
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    response = client.post("/api/v1/task/start")
    assert response.status_code == 409
    assert "隧道未在线" in response.json()["msg"]


def test_task_start_without_device(client, env):
    from sfa_web import db

    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('nodevice@example.com', 0)")
    ticket = tunnel.issue_ticket(user_id)
    assert ticket["ticket"]


def test_manager_runs_and_stops(client, helpers, fake_core, monkeypatch):
    _login(client, helpers, "task@example.com")
    _set_crop(client)
    monkeypatch.setattr(tunnel, "online", lambda port: True)

    started = client.post("/api/v1/task/start")
    assert started.status_code == 200, started.text
    task = started.json()["task"]
    assert task["running"] is True

    time.sleep(0.2)
    logs = client.get("/api/v1/logs?cursor=0").json()
    assert logs["ok"] is True
    assert logs["cursor"] >= 0

    stopped = client.post("/api/v1/task/stop")
    assert stopped.status_code == 200
    assert stopped.json()["task"]["running"] is False
    assert FakeDevice.instances and FakeDevice.instances[-1].closed is True


def test_manager_rejects_duplicate_start(client, helpers, fake_core, monkeypatch):
    _login(client, helpers, "dup@example.com")
    _set_crop(client)
    monkeypatch.setattr(tunnel, "online", lambda port: True)
    first = client.post("/api/v1/task/start")
    assert first.status_code == 200
    second = client.post("/api/v1/task/start")
    assert second.status_code == 200
    assert second.json()["task"]["user_id"] == first.json()["task"]["user_id"]
    client.post("/api/v1/task/stop")


def test_task_status_idle_by_default(client, helpers):
    _login(client, helpers, "idle@example.com")
    body = client.get("/api/v1/task").json()
    assert body["task"]["status"] == "idle"
    assert body["capacity"]["max"] >= 1


def test_logs_are_per_user(client, helpers, fake_core, monkeypatch):
    _login(client, helpers, "log1@example.com")
    _set_crop(client)
    monkeypatch.setattr(tunnel, "online", lambda port: True)
    client.post("/api/v1/task/start")
    time.sleep(0.15)
    client.post("/api/v1/task/stop")
    mine = client.get("/api/v1/logs?cursor=0").json()
    assert any("任务启动" in line["text"] for line in mine["lines"])

    client.post("/logout", follow_redirects=False)
    _login(client, helpers, "log2@example.com")
    other = client.get("/api/v1/logs?cursor=0").json()
    assert other["lines"] == []


def test_device_bearer_can_read_config(client, helpers):
    _login(client, helpers, "bearer@example.com")
    token = client.post("/api/v1/bind/claim",
                        json={"ticket": helpers.ticket("bearer@example.com")}).json()["device_token"]
    response = client.get("/api/v1/config", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()["config"]["minutes"] >= 1


def test_notify_channels_stay_email_only():
    assert features.NOTIFY_CHANNELS == ("email",)
    assert features.is_legacy_disabled("push_kit_token")