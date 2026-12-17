"""P1 收尾补丁回归测试。

Bug 1：未播种轮次（harvest=0, plant=0）读到长倒计时（如 5832 秒）时，
       旧逻辑 `if planted > 0 and delay >= 30` 走短周期亮屏分支（且有 3600 秒截断），
       导致重启后只读到成熟倒计时的轮次整夜亮屏不熄屏。
Bug 2：Web 顶栏内联脚本被 CSP `script-src 'self'` 拦截 → 指标永不轮询，
       停在模板默认的「0 / 8 · 空闲」；/app/connect 的 connect.js 用 `data.ok`
       判断，而 /app/status 返回体没有 ok 字段 → 徽章永不更新为「在线」。
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession


# ---------------------------------------------------------------- Bug 1：未播种长等待也熄屏
class RecordingDevice:
    instances: list["RecordingDevice"] = []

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

    def set_phase_hook(self, _hook):
        pass


def _install(monkeypatch, *, cycle, next_check):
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

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return real_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=object)
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=RecordingDevice))
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: {})
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    RecordingDevice.instances.clear()


def test_unplanted_long_countdown_enters_waiting_and_suspends(tmp_path, monkeypatch):
    """harvested=0, planted=0, delay=5832 → 必须 enter_wait（suspend）并进入 phase=waiting。"""
    def cycle(runner):
        runner.observed_maturity_at = time.time() + 5832
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 5832)
    session = TaskSession(user_id=9, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = RecordingDevice.instances[-1]
    suspends = [c for c in device.calls if "suspend" in c]
    assert suspends, f"未播种长等待必须主动熄屏，实际命令: {device.calls}"
    assert session.phase == "waiting", f"phase 应为 waiting，实际 {session.phase}"
    assert "已熄屏" in session.message, session.message
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "已熄屏等待" in logs


def test_short_wait_does_not_suspend(tmp_path, monkeypatch):
    """等待 < 30 秒（1 分钟作物剩 25 秒）不应熄屏。"""
    def cycle(runner):
        return 0, 0

    _install(monkeypatch, cycle=cycle, next_check=lambda runner, planted: 20)
    session = TaskSession(user_id=10, data_dir=tmp_path)
    manager = TaskManager(data_root=tmp_path)
    # 进入短等待后立刻停止
    threading.Timer(0.1, session.stop.set).start()
    manager._run(session, {"address": "127.0.0.1:10002"})

    device = RecordingDevice.instances[-1]
    assert [c for c in device.calls if "suspend" in c] == []
    assert session.phase != "waiting"


# ---------------------------------------------------------------- Bug 2：状态失真
def _template(name: str) -> str:
    root = Path(__file__).resolve().parents[1]
    return (root / "templates" / name).read_text(encoding="utf-8")


def _static(name: str) -> str:
    root = Path(__file__).resolve().parents[1]
    return (root / "static" / name).read_text(encoding="utf-8")


def test_base_has_no_inline_script_blocked_by_csp():
    """CSP script-src 'self' 会拦截内联脚本；模板中不得再有内联 <script>。"""
    body = _template("base.html")
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body)
    assert inline == [], f"存在被 CSP 拦截的内联脚本: {inline}"


def test_topbar_metrics_polling_is_external_script():
    """顶栏指标轮询必须放在外部静态脚本，随 ?v= 版本号加载。"""
    base = _template("base.html")
    assert "/static/topbar.js?v=" in base
    js = _static("topbar.js")
    for token in ("/api/v1/metrics", "topParallel", "topAction", "topTunnel",
                  "隧道在线", "隧道离线"):
        assert token in js, f"topbar.js 缺少 {token}"
    assert "setInterval" in js and "5000" in js


def test_theme_boot_script_is_external_and_before_css():
    base = _template("base.html")
    assert "/static/theme-boot.js?v=" in base
    assert base.index("theme-boot.js") < base.index("/static/theme.css")
    js = _static("theme-boot.js")
    assert "sfa-theme" in js and "data-theme" in js


def test_connect_js_accepts_status_without_ok_field():
    """/app/status 返回体没有 ok 字段，connect.js 不能因 data.ok 为 undefined 而跳过更新。"""
    js = _static("connect.js")
    assert "data.ok" not in js, "connect.js 仍在依赖不存在的 data.ok"
    assert "typeof data.online" in js or "data.online" in js
    assert "stateBadge" in js


def test_app_status_payload_shape(client, helpers):
    """/app/status 必须返回 online 布尔与 device，前端据此实时更新徽章。"""
    helpers.register(client, "status@example.com")
    body = client.get("/app/status").json()
    assert isinstance(body.get("online"), bool)
    assert "state" in body
    assert body.get("device") is not None
    assert "last_seen_at" in body["device"]


def test_connect_page_badge_has_id_and_polling(client, helpers):
    helpers.register(client, "badge@example.com")
    body = client.get("/app/connect").text
    assert 'id="stateBadge"' in body
    assert 'id="lastSeen"' in body
    assert "/static/connect.js?v=" in body
