"""Gate 6C：Web 端对齐 App + Review 修复（成熟气泡坐标、动态配置、活动任务口径）。

覆盖：
  1. Web 连接页：任务状态三栏（在线人数 / 活动任务 / 业务指示灯）、服务端实时监测面板、
     外置 monitor.js 遵守 CSP、无内联脚本；
  2. 顶栏：在线人数 / 活动任务 / 业务状态灯；
  3. 种植页：消费 crop_minutes 自动联动成熟时间；
  4. Review 修复：maturity_bubble_button 坐标推导与越界保护；
  5. Review 修复：live_setting 动态读取配置中心（TTL 过期后生效）；
  6. Review 修复：metrics 活动任务口径按「非等待/非空闲」判定（中文阶段标签也算执行期）。
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from sfa_web import db
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[1]


def _login(client, helpers, email="g6c@example.com"):
    """注册并完成设备认领：Gate 8B 起 /app/connect 仅已绑定用户才落到服务状态页。"""
    response, _ = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert claim.status_code == 200, claim.text


def _static(name: str) -> str:
    return (ROOT / "static" / name).read_text(encoding="utf-8")


def _template(name: str) -> str:
    return (ROOT / "templates" / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------- Web 连接页与顶栏
def test_connect_page_has_task_status_and_monitor_panel(client, helpers):
    _login(client, helpers)
    body = client.get("/app/connect").text
    for marker in ('id="taskStatusPanel"', 'id="monitorPanel"', 'id="monOnline"',
                   'id="monParallel"', 'id="monBusiness"',
                   'id="monCanvas"', 'id="hbCanvas"', 'id="monCpuLegend"',
                   'id="monTotal"',
                   'id="monDown"', 'id="monSession"', "/static/monitor.js?v="):
        assert marker in body, f"连接页缺少 {marker}"
    # Gate 10G：CPU 改为图内右上胶囊（monCpuLegend），KPI 行为 5 格
    # Gate 13A：5 卡重组为 在线时长 / 隧道流量 / CPU / 节点网络 / 负载
    for label in ("在线人数", "活动任务", "业务状态", "实时监测", "在线时长", "累计",
                  "隧道流量", "CPU", "节点网络", "负载", "服务端 CPU", "延迟心跳 RTT"):
        assert label in body, f"连接页缺少文案 {label}"
    # 旧的上行/下行网速展示已移除
    assert "上行" not in body and "下行（" not in body


def test_connect_page_monitor_js_is_external_and_csp_safe(client, helpers):
    _login(client, helpers)
    body = client.get("/app/connect").text
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body)
    assert inline == [], f"连接页存在被 CSP 拦截的内联脚本: {inline}"
    js = _static("monitor.js")
    for token in ("/api/v1/metrics", "server_metrics_history", "server_cpu_pct",
                  "server_mem_used_mb", "total_online_seconds", "total_down_bytes",
                  "session_online_seconds", "getContext('2d')", "visibilitychange"):
        assert token in js, f"monitor.js 缺少 {token}"
    assert "Math.random" not in js


def test_status_page_has_task_metrics_and_topbar_is_clean(client, helpers):
    """Gate 8B：在线人数/活动任务/业务指示灯回归「服务状态」页内，顶栏不再挂状态胶囊。"""
    _login(client, helpers)
    body = client.get("/app/connect").text
    for marker in ('id="monOnline"', 'id="monParallel"',
                   'id="monBusiness"', 'id="statusHero"'):
        assert marker in body, f"服务状态页缺少 {marker}"
    assert 'id="monBusinessDot"' not in body, "Gate 8D：业务状态只显示纯文字，不再有圆点指示灯"
    js = _static("monitor.js")
    for token in ("online_devices", "parallel_max", "business_active", "farm_enabled",
                  "taskStrip", "taskAction"):
        assert token in js, f"monitor.js 缺少 {token}"
    # 顶栏不得再出现旧状态胶囊
    for gone in ('id="topOnline"', 'id="topParallel"', 'id="topBusiness"', 'id="topTunnel"'):
        assert gone not in body


def test_farm_js_consumes_crop_minutes():
    js = _static("farm.js")
    assert "crop_minutes" in js
    assert "minutesFor(" in js
    # 切换作物自动回填，初始回显为 0 也补齐
    assert "onCropChange" in js
    assert "minutes <= 0 && v.crop" in js
    # 双向同步提示文案（Gate 7B：Web 与 App 平等，冲突不再 409）
    assert "已同步手机端最新设置" in js and "已同步网页端最新设置" in js


# ---------------------------------------------------------------- Review：成熟气泡坐标
def test_maturity_bubble_button_derives_scoop_from_label_box():
    from sfa_web.adapter import core

    farm = core.load("farm")
    vision = SimpleNamespace(
        bgr=lambda image: image,
        overlay_icon=lambda frame, name: (0.91, (468, 987, 546, 1018)),
    )
    runner = SimpleNamespace(vision=vision)
    point = farm.FarmRunner.maturity_bubble_button(runner, object())
    # 标签框右边缘 546 + 34 = 580；垂直中心 (987+1018)//2 - 4 = 998
    assert point == (580, 998)
    assert 0 <= point[0] < farm.VIRTUAL[0] and 0 <= point[1] < farm.VIRTUAL[1]


def test_maturity_bubble_button_rejects_low_score_or_invalid_box():
    from sfa_web.adapter import core

    farm = core.load("farm")
    low = SimpleNamespace(bgr=lambda image: image,
                          overlay_icon=lambda frame, name: (0.60, (468, 987, 546, 1018)))
    assert farm.FarmRunner.maturity_bubble_button(SimpleNamespace(vision=low), object()) is None
    none_box = SimpleNamespace(bgr=lambda image: image,
                               overlay_icon=lambda frame, name: (0.95, None))
    assert farm.FarmRunner.maturity_bubble_button(SimpleNamespace(vision=none_box), object()) is None
    edge = SimpleNamespace(bgr=lambda image: image,
                           overlay_icon=lambda frame, name: (0.95, (800, 987, 840, 1018)))
    assert farm.FarmRunner.maturity_bubble_button(SimpleNamespace(vision=edge), object()) is None


# ---------------------------------------------------------------- Review：动态配置读取
def test_live_setting_reads_config_center_after_ttl(env, tmp_path, monkeypatch):
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('g6c-live@example.com', 0)")
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "g6c", "harmony", "th-g6c", "sh-g6c", f"u{user_id}", 10998, 1),
        )
    state = {"value": {"crop_name": "粉色初心蕊", "minutes": 15, "slow_mode": False,
                       "close_star_after_planting": False, "order_auto_submit": True}}

    def fake_options(_self, _uid):
        return dict(state["value"])

    monkeypatch.setattr(TaskManager, "_farm_options", fake_options)
    monkeypatch.setattr(runner_module, "SETTINGS_TTL_SECONDS", 0.0)
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.01)

    captured = {}

    class FakeDevice:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.target = None
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10998"

        def connect(self):
            self.target = "127.0.0.1:10998"
            return self.target

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    observed = {}

    class FakeRunner:
        def __init__(self, *args, **kwargs):
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = None
            self.maturity_placeholder = False
            captured["provider"] = kwargs.get("settings_provider")
            observed["first"] = kwargs["settings_provider"]()["slow_mode"]

        def set_phase_hook(self, hook):
            pass

    def cycle(runner):
        # 运行中修改配置中心：下一次 live_setting 应拿到新值（provider 即 runner.settings_provider）
        state["value"] = dict(state["value"], slow_mode=True, close_star_after_planting=True)
        provider = captured["provider"]
        observed["second"] = provider()["slow_mode"]
        observed["close_star"] = provider()["close_star_after_planting"]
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

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=FakeDevice))
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10998")

    session = TaskSession(user_id=user_id, data_dir=tmp_path / "userdata")
    manager = TaskManager(data_root=tmp_path / "users")
    manager._run(session, {})
    assert observed["first"] is False
    assert observed["second"] is True
    assert observed["close_star"] is True
    assert callable(captured["provider"])


# ---------------------------------------------------------------- Review：活动任务口径
def _seed_bound_user(email: str) -> tuple[int, dict[str, str]]:
    from sfa_web import security

    user_id = db.ex("INSERT INTO users(email, created_at) VALUES (?, 0)", (email,))
    token = security.new_secret(32, security.DEVICE_PREFIX)
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "g6c", "harmony", security.digest(token), "sh-g6c",
             f"u{user_id}", 10996, 1),
        )
    return user_id, {"Authorization": f"Bearer {token}"}


def test_metrics_counts_chinese_phase_as_active(env, tmp_path, monkeypatch):
    from sfa_web import tunnel

    user_id, headers = _seed_bound_user("g6c-active@example.com")
    session = TaskSession(user_id=user_id, data_dir=tmp_path, status="running")
    session.phase = "waiting"
    monkeypatch.setattr(tunnel, "link_status", lambda _uid: {
        "state": "online", "online": True,
        "device": {"id": 1, "name": "g6c", "remote_port": 10996,
                   "last_seen_at": db.now(), "hdc_port": 0, "local_ip": "127.0.0.1"},
    })
    manager = TaskManager(data_root=tmp_path)
    manager._sessions[user_id] = session
    monkeypatch.setattr(runner_module.TaskManager, "capacity",
                        lambda self: {"max": 8, "running": 1, "left": 7})

    from fastapi.testclient import TestClient
    from sfa_web import config
    from sfa_web.app import create_app

    config.configure()
    app = create_app()
    app.state.tasks = manager
    with TestClient(app) as client:
        assert client.get("/api/v1/metrics", headers=headers).json()["parallel"] == 0
        # FarmRunner 执行期 phase 是中文阶段标签（来自 PHASE_LABELS），必须计为活动任务
        session.phase = "检查本批状态"
        assert client.get("/api/v1/metrics", headers=headers).json()["parallel"] == 1
        session.phase = "收获"
        assert client.get("/api/v1/metrics", headers=headers).json()["parallel"] == 1
        session.phase = "idle"
        assert client.get("/api/v1/metrics", headers=headers).json()["parallel"] == 0
