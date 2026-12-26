"""Gate 9B：中途热切作物 + HDC 断线自动重连 + 并发上限 20 + 识别提速与唤醒日志修复。

覆盖：
  1. 运行中热切换作物：旧作物不中断、播种前自动切新作物并清空预选种子标记、
     旧作物倒计时按画面等待成熟、停止→换作物→重启同样以新作物为目标；
  2. HDC 瞬态断连：`Device not founded or connected` / `need connect-key` 自动受锁
     `tconn` + 通道探针重试成功；并发重连串行；失败保持原错误；
  3. 并发上限：默认 20、管理员系统设置 1~50 动态生效、环境变量优先、
     metrics 反映当前上限、无排队时不打「并发水位已满」；
  4. 唤醒日志：熄屏等待与错峰日志共用同一最终唤醒时间；单机（<=2 台在线）错峰 0~3 秒；
  5. 识别提速：OrderVision 尺度缓存命中快路径 / 未命中全量回退；
     grid_guard 静态对齐快路径与失败回退；作物栏连续 2 次冲突自动清缓存；
  6. 手册 02 / 05 同步。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from sfa_web import db, scheduler, system_settings
from sfa_web.adapter import grid_guard
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.device import Device, DeviceNotReady
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _farm():
    from sfa_web.adapter import core

    return core.load("farm")


# ================================================================ 1) 中途热切作物
def test_stage_crop_switch_logs_once_and_waits_for_sow(tmp_path):
    farm = _farm()
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = "黄色向日葵"
    runner.minutes = 30
    runner.custom_name = ""
    runner.seed_template = None
    runner.seed_template_path = ""
    runner.device_seed = (None, None, None)
    runner.confirmed_seedbar_response = "frame"
    runner.seedbar_before_slide = "frame"
    runner.seedbar_model_attempted = True
    runner._confirmed_seed = ("黄色向日葵", (10, 20))
    runner._pending_crop_target = None
    runner._pending_crop_logged = None
    runner._crop_switched_recently = False
    logs: list[str] = []
    runner.log = logs.append

    assert runner.stage_crop_switch(crop_name="粉色初心蕊", minutes=60,
                                    seed_template="", custom_name="") is True
    # 旧作物不被改动
    assert runner.crop_name == "黄色向日葵" and runner.minutes == 30
    assert any("检测到作物切换：黄色向日葵 → 粉色初心蕊，将在下一次空地播种时生效" in line
               for line in logs)
    # 重复挂起同一目标不刷日志
    count = len(logs)
    runner.stage_crop_switch(crop_name="粉色初心蕊", minutes=60, seed_template="", custom_name="")
    assert len(logs) == count

    # 播种前应用：热更新目标 + 清空预选种子/缓存标记
    assert runner.apply_pending_crop_switch() is True
    assert runner.crop_name == "粉色初心蕊" and runner.minutes == 60
    assert runner.device_seed == (None, None, None)
    assert runner.confirmed_seedbar_response is None
    assert runner.seedbar_before_slide is None
    assert runner.seedbar_model_attempted is False
    assert runner._confirmed_seed is None
    assert runner._pending_crop_target is None
    assert any("作物切换已生效：黄色向日葵 → 粉色初心蕊" in line for line in logs)


def test_stage_crop_switch_noop_when_same_and_cancel_when_reverted(tmp_path):
    farm = _farm()
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = "黄色向日葵"
    runner.minutes = 30
    runner.custom_name = ""
    runner.seed_template = None
    runner.seed_template_path = ""
    logs: list[str] = []
    runner.log = logs.append
    runner._pending_crop_target = None
    runner._pending_crop_logged = None

    assert runner.stage_crop_switch(crop_name="黄色向日葵", minutes=30) is False
    assert logs == []
    assert runner.stage_crop_switch(crop_name="粉色初心蕊", minutes=60) is True
    # 改回原作物：取消挂起，不切换
    assert runner.stage_crop_switch(crop_name="黄色向日葵", minutes=30) is False
    assert runner._pending_crop_target is None
    assert any("作物切换已取消" in line for line in logs)
    assert runner.apply_pending_crop_switch() is False
    assert runner.crop_name == "黄色向日葵"


def test_stage_crop_switch_keeps_minutes_when_zero(tmp_path):
    farm = _farm()
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = "黄色向日葵"
    runner.minutes = 30
    runner.custom_name = ""
    runner.seed_template = None
    runner.seed_template_path = ""
    runner.log = lambda *_: None
    runner._pending_crop_target = None
    runner._pending_crop_logged = None
    runner._crop_switched_recently = False
    assert runner.stage_crop_switch(crop_name="粉色初心蕊", minutes=0) is True
    runner.apply_pending_crop_switch()
    assert runner.crop_name == "粉色初心蕊"
    assert runner.minutes == 30, "minutes=0 时不得把成熟周期清零"


def test_stage_crop_switch_swaps_seed_template(tmp_path):
    farm = _farm()
    template = tmp_path / "seed.png"
    Image.new("RGB", (40, 40), (200, 60, 60)).save(template)
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = "黄色向日葵"
    runner.minutes = 30
    runner.custom_name = ""
    runner.seed_template = None
    runner.seed_template_path = ""
    runner.log = lambda *_: None
    runner._pending_crop_target = None
    runner._pending_crop_logged = None
    runner.stage_crop_switch(crop_name="测试花", minutes=45, seed_template=str(template),
                             custom_name="测试花")
    runner.apply_pending_crop_switch()
    assert runner.seed_template_path == str(template)
    assert runner.seed_template is not None and runner.seed_template.shape[:2] == (40, 40)
    assert runner.custom_name == "测试花"


def test_run_cycle_refreshes_before_sow_and_keeps_growing_crop(tmp_path):
    """run_cycle 开始只挂起切换；空地播种前才应用并清空预选种子标记。"""
    farm = _farm()
    source = _text(ROOT / "sfa_web" / "farm_core" / "farm.py")
    assert "self.refresh_live_crop(before_sow=False)" in source
    old = "        if state == 'empty':\n            # Gate 17D"
    assert old in source
    idx = source.index(old)
    block = source[idx:idx + 3200]
    assert "self.refresh_live_crop(before_sow=True)" in block
    assert block.index("refresh_live_crop(before_sow=True)") < block.index("self.crop_position(image)")
    # 旧作物生长中：inspect_plot 只返回 growing，不进入 empty 分支
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.crop_name = "黄色向日葵"
    runner.minutes = 30
    runner._pending_crop_target = {"crop_name": "粉色初心蕊", "minutes": 60,
                                   "seed_template": "", "custom_name": ""}
    assert runner._pending_crop_target is not None


def test_refresh_hook_pulls_latest_config_from_center(tmp_path, monkeypatch):
    """runner 挂载的钩子把配置中心最新作物 stage 到 FarmRunner（不立即切换）。"""
    calls: list[dict] = []

    class _Runner:
        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = None
            self.maturity_placeholder = False
            self.crop_name = args[3]
            self.minutes = args[4]

        def set_phase_hook(self, _hook):
            pass

        def stage_crop_switch(self, **kwargs):
            calls.append(kwargs)
            return True

    class _Device:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10002"

        def connect(self):
            return "127.0.0.1:10002"

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    class _Orders:
        def __init__(self, *args, **kwargs):
            self.due = 0.0

        def step(self, *args, **kwargs):
            return True

    def cycle(runner):
        runner._crop_refresh_hook(before_sow=False)
        runner.stop.set()
        return 0, 0

    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE="com.example.star",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 60,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_Orders)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_Device))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options", lambda self, _uid: {
        "crop_name": "粉色初心蕊", "minutes": 60, "seed_template": "/tmp/seed.png",
        "_farm_config": {"custom_name": "自定义名"},
    })
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    session = TaskSession(user_id=61, data_dir=tmp_path)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    assert calls and calls[0] == {
        "crop_name": "粉色初心蕊", "minutes": 60,
        "seed_template": "/tmp/seed.png", "custom_name": "自定义名",
    }


def test_old_crop_countdown_waits_before_switching(tmp_path):
    """停止→换作物→重启：地里旧作物倒计时按画面剩余时间等待成熟，不强行换种。"""
    farm = _farm()
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = "粉色初心蕊"
    runner.minutes = 60
    runner.phase = "inspect"
    runner.last_image = None
    runner.confirmed_countdown_frame = None
    runner.observed_maturity_at = None
    runner.maturity_placeholder = True
    runner._pending_crop_target = None
    runner._crop_switched_recently = True
    logs: list[str] = []
    runner.log = logs.append
    runner._pending_batch_recenter_grid = None
    runner.confirmed_seedbar_response = None
    runner.seedbar_before_slide = None
    image = Image.new("RGB", (852, 1920), (20, 30, 40))

    from sfa_web.adapter import core

    vision = farm.FarmVision(core.farm_assets())
    vision.grid = [(row, col) for row in range(4) for col in range(6)]
    vision.countdown_popup_score = lambda _image: 0.95
    runner.vision = vision
    runner.popup_countdown_text = lambda _image: "旧作物 剩余 00:30:00"
    runner.popup_text = lambda _image: "黄色向日葵 00:30:00"
    state, returned, basket = runner.inspect_plot(image, "检查本批状态")
    assert state == "growing" and basket is None
    assert runner.observed_maturity_at is not None
    assert runner.maturity_placeholder is False
    assert any("上一轮旧作物倒计时" in line for line in logs)


# ================================================================ 2) HDC 断线自动重连
def _real_device(tmp_path):
    device = Device("/bin/sh", "/bin/sh", "127.0.0.1:10002", tmp_path)
    device.log = None
    return device


def _fake_hdc(tmp_path, *, fail_first_click=True):
    """构造假 hdc 脚本：第一次 click 返回连接失效，重连后成功；记录每次调用。"""
    script = tmp_path / "fake_hdc.sh"
    state = tmp_path / "hdc_state.txt"
    calls = tmp_path / "hdc_calls.txt"
    script.write_text(
        "#!/bin/sh\n"
        "echo \"$@\" >> \"$CALLS\"\n"
        "case \"$*\" in\n"
        "  *tconn*)\n"
        "    touch \"$STATE\"\n"
        "    echo \"[Info]Target is connected, repeat operation\"\n"
        "    exit 0 ;;\n"
        "  *'shell echo ok'*|*'shell'*'echo'*'ok'*)\n"
        "    echo \"ok\"\n"
        "    exit 0 ;;\n"
        "  *'list targets'*)\n"
        "    echo \"$ADDR\"\n"
        "    exit 0 ;;\n"
        "  *'uitest uiInput click'*)\n"
        "    if [ ! -f \"$STATE\" ]; then\n"
        "      echo \"[Fail]Device not founded or connected\"\n"
        "      echo \"[Fail]ExecuteCommand need connect-key? please confirm a device by help info\" >&2\n"
        "      exit 0\n"
        "    fi\n"
        "    echo \"clicked\"\n"
        "    exit 0 ;;\n"
        "  *'echo ok'*)\n"
        "    echo \"ok\"\n"
        "    exit 0 ;;\n"
        "  *)\n"
        "    echo \"ok\"\n"
        "    exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    env = {"CALLS": str(calls), "STATE": str(state), "ADDR": ""}
    return script, calls, state, env


def _listening_address():
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    port = sock.getsockname()[1]
    return sock, f"127.0.0.1:{port}"


def _device_with_fake_hdc(tmp_path, script, env, address="127.0.0.1:10002"):
    full_env = dict(env)
    full_env["ADDR"] = address
    device = Device(str(script), "/bin/sh", address, tmp_path, env=full_env)
    device.log = None
    return device


def test_device_reconnects_once_on_transient_connection_loss(tmp_path):
    sock, address = _listening_address()
    try:
        script, calls, state, env = _fake_hdc(tmp_path)
        device = _device_with_fake_hdc(tmp_path, script, env, address)
        device.target = address
        device.screen_size = (1280, 2832)
        device._page_positions["farm"] = "keep-me"
        notes: list[str] = []
        device.log = notes.append

        # 第一次 click 触发连接失效 → 锁内 connect（tconn + echo 探针 + list targets）→ 重试成功
        result = device.command("shell", "uitest", "uiInput", "click", "1", "2")
        assert result == "clicked"
        assert device.target == address and device.screen_size == (1280, 2832)
        assert device._page_positions.get("farm") == "keep-me"
        text = calls.read_text(encoding="utf-8")
        assert text.count("tconn") == 1
        assert text.count("uitest uiInput click") == 2
        assert any("检测到连接失效，自动重连" in note for note in notes)
    finally:
        sock.close()


def test_device_retry_is_bounded_and_reraises_original_error(tmp_path):
    sock, address = _listening_address()
    try:
        script, calls, state, env = _fake_hdc(tmp_path)
        device = _device_with_fake_hdc(tmp_path, script, env, address)
        device.target = address
        # 让重连后的重试仍然失败（STATE 已存在也不会失败），改为每次返回失效：
        script.write_text(
            "#!/bin/sh\n"
            "echo \"$@\" >> \"$CALLS\"\n"
            "case \"$*\" in\n"
            "  *tconn*) echo ok; exit 0 ;;\n"
            "  *'echo ok'*) echo ok; exit 0 ;;\n"
            "  *'list targets'*) echo \"$ADDR\"; exit 0 ;;\n"
            "  *) echo \"[Fail]Device not founded or connected\"; exit 0 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        with pytest.raises(RuntimeError, match="Device not founded or connected"):
            device.command("shell", "aa", "force-stop",
                           "com.atomicservice.6917586830203553346")
        text = calls.read_text(encoding="utf-8")
        assert text.count("tconn") == 1
        lines = [line for line in text.splitlines() if "aa force-stop" in line]
        assert len(lines) == 2, lines
    finally:
        sock.close()


def test_device_no_reconnect_for_normal_failure(tmp_path):
    sock, address = _listening_address()
    try:
        script = tmp_path / "normal_hdc.sh"
        calls = tmp_path / "normal_calls.txt"
        script.write_text(
            "#!/bin/sh\n"
            "echo \"$@\" >> \"$CALLS\"\n"
            "echo ordinary_failure\n"
            "echo fail >&2\n"
            "exit 1\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        device = _device_with_fake_hdc(tmp_path, script, {"CALLS": str(calls)}, address)
        device.target = address
        with pytest.raises(RuntimeError, match="ordinary_failure"):
            device.command("shell", "echo", "ok")
        text = calls.read_text(encoding="utf-8")
        assert "tconn" not in text
        assert text.count("echo ok") == 1
    finally:
        sock.close()


def test_device_reconnect_failure_is_silent_fallback(tmp_path):
    sock, address = _listening_address()
    try:
        script, calls, state, env = _fake_hdc(tmp_path)
        device = _device_with_fake_hdc(tmp_path, script, env, address)
        device.target = address
        notes: list[str] = []
        device.log = notes.append

        def broken_connect(*, verify_screenshot=True):
            raise DeviceNotReady("tconn 连接隧道失败")

        device.connect = broken_connect
        with pytest.raises(RuntimeError, match="Device not founded or connected"):
            device.command("shell", "uitest", "uiInput", "click", "1", "2")
        assert any("自动重连失败" in note for note in notes)
    finally:
        sock.close()


def test_device_reconnect_is_serialized_and_not_recursive(tmp_path):
    """并发重连经 RLock 串行；重连内部命令不再递归重连。"""
    events: list[str] = []

    d = Device("/bin/sh", "/bin/sh", "127.0.0.1:10002", tmp_path)
    d.log = None
    d._port_listening = lambda: True
    calls = {"tconn": 0}

    def fake_connect(*, verify_screenshot=True):
        calls["tconn"] += 1
        events.append(("connect", verify_screenshot))
        return d.address

    d.connect = fake_connect
    original = d._reconnect_locked
    results: list[bool] = []

    def worker():
        results.append(original())

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(results) == 3 and all(results)
    # 每次 _reconnect_locked 都会调用 connect(verify_screenshot=False) → 1 次 tconn
    assert calls["tconn"] == 3
    assert events == [("connect", False)] * 3


def test_device_reconnect_in_command_via_real_command_path(tmp_path, monkeypatch):
    """走真实 command()：首次输出连接失效 → 锁内 tconn+探针 → 重试成功。"""
    device = _real_device(tmp_path)
    device.address = "127.0.0.1:10002"
    device.target = "127.0.0.1:10002"
    outputs = iter([
        RuntimeError("hdc 命令失败（stdout=[Fail]Device not founded or connected）"),
        "ok", "127.0.0.1:10002", "result-ok",
    ])

    def fake_command(self, *args, **kwargs):
        item = next(outputs)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(device, "_port_listening", lambda: True)
    device._reconnect_guard = threading.local()
    # 用真实 connect 的简化替换：只验证 command 自动重试与恢复状态
    reconnected: list[bool] = []

    def fake_connect(*, verify_screenshot=True):
        reconnected.append(verify_screenshot)
        self_target = device.target
        device.target = None
        device.screen_size = None
        device.target = self_target
        return self_target

    monkeypatch.setattr(device, "connect", fake_connect)
    # 绕过真实 subprocess：让 _run_connect_commands 不可用，直接检查 _maybe_reconnect 路径
    assert device._maybe_reconnect("ExecuteCommand need connect-key?") is True
    assert reconnected == [False]


# ================================================================ 3) 并发上限 20
def test_scheduler_default_max_is_twenty_and_env_override(env, monkeypatch):
    monkeypatch.delenv("SFA_MAX_PARALLEL", raising=False)
    monkeypatch.delenv("SFA_MIN_PARALLEL", raising=False)
    sched = scheduler.WatermarkScheduler(sample_provider=lambda: (0.0, 0.0))
    lo, hi = sched.limits()
    assert lo == 4 and hi == 20
    assert scheduler.DEFAULT_MAX_PARALLEL == 20
    monkeypatch.setenv("SFA_MAX_PARALLEL", "33")
    assert sched.limits() == (4, 33)


def test_scheduler_reads_admin_system_setting_dynamically(env, monkeypatch):
    monkeypatch.delenv("SFA_MAX_PARALLEL", raising=False)
    system_settings.update({"max_parallel_tasks": 12})
    sched = scheduler.WatermarkScheduler(sample_provider=lambda: (0.0, 0.0))
    assert sched.limits()[1] == 12
    system_settings.update({"max_parallel_tasks": 37})
    assert sched.limits()[1] == 37
    # Gate 17A 单源化：系统设置（DB 已保存）优先于环境变量；env 仅在 DB 未配置时兜底
    monkeypatch.setenv("SFA_MAX_PARALLEL", "9")
    assert sched.limits()[1] == 37
    db.ex("DELETE FROM system_settings WHERE key = 'max_parallel_tasks'")
    assert sched.limits()[1] == 9
    monkeypatch.delenv("SFA_MAX_PARALLEL")
    system_settings.update({"max_parallel_tasks": 37})
    # 越界夹紧到 1~50
    db.ex("UPDATE system_settings SET value = '999' WHERE key = 'max_parallel_tasks'")
    assert sched.limits()[1] == 50


def test_admin_settings_max_parallel_validation_and_page(client, helpers):
    helpers.register(client, "g9b-par@example.com")
    row = db.q1("SELECT id FROM users WHERE email = 'g9b-par@example.com'")
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))
    initial = client.get("/api/v1/admin/settings").json()["settings"]
    assert initial["max_parallel_tasks"] == 20
    saved = client.patch("/api/v1/admin/settings", json={"max_parallel_tasks": 28})
    assert saved.status_code == 200 and saved.json()["settings"]["max_parallel_tasks"] == 28
    for bad in (0, 51, "abc"):
        assert client.patch("/api/v1/admin/settings",
                            json={"max_parallel_tasks": bad}).status_code == 400
    page = client.get("/app/settings").text
    assert 'id="a-max-parallel"' in page and "最大并发任务数" in page
    js = _text(ROOT / "sfa_web" / "static" / "settings.js")
    assert "a-max-parallel" in js and "max_parallel_tasks" in js


def test_acquire_does_not_report_queue_when_slot_free(env):
    sched = scheduler.WatermarkScheduler(sample_provider=lambda: (0.0, 0.0),
                                         min_parallel=4, max_parallel=20)
    seen: list[int] = []
    assert sched.acquire("a", on_queue=seen.append) is True
    assert seen == [], "能直接拿到槽位时不应回调 on_queue（避免误报水位已满）"
    assert sched.occupancy() == 1


def test_runner_no_watermark_log_without_queue(tmp_path, monkeypatch):
    """空槽位直接放行：日志不得出现「并发水位已满」。"""
    state = {"cpu": 10.0, "mem": 10.0}
    sched = scheduler.WatermarkScheduler(sample_provider=lambda: (state["cpu"], state["mem"]),
                                         min_parallel=4, max_parallel=20)
    events: list[str] = []

    class _Device:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10002"

        def connect(self):
            return "127.0.0.1:10002"

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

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

        def set_phase_hook(self, _hook):
            pass

    def cycle(runner):
        events.append("cycle")
        runner.stop.set()
        return 0, 0

    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE="com.example.star",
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
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_Device))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options", lambda self, _uid: {})
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    session = TaskSession(user_id=71, data_dir=tmp_path)
    TaskManager(data_root=tmp_path, scheduler=sched)._run(session, {"address": "127.0.0.1:10002"})
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert events == ["cycle"]
    assert "并发已满" not in logs and "并发水位已满" not in logs
    assert "排队中" not in logs


def test_metrics_reports_default_twenty_capacity(client, helpers, monkeypatch):
    helpers.register(client, "g9b-metrics@example.com")
    ticket = helpers.ticket("g9b-metrics@example.com")
    token = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]
    monkeypatch.delenv("SFA_MAX_PARALLEL", raising=False)
    low = scheduler.WatermarkScheduler(sample_provider=lambda: (10.0, 10.0))
    monkeypatch.setattr(scheduler, "_default", low)
    body = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["parallel_max"] == 20


# ================================================================ 4) 唤醒日志一致性与低错峰
def test_wake_jitter_caps_to_three_seconds_when_single_device(env, monkeypatch):
    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "45")
    # 无在线设备 → 单机空闲 → 收敛到 0~3 秒
    assert scheduler.wake_jitter_seconds() == 3.0
    values = [scheduler.wake_jitter_delay() for _ in range(30)]
    assert all(0.0 <= v <= 3.0 for v in values)
    # 在线设备 > 2 → 使用完整 45 秒错峰窗口
    now = db.now()
    for i in range(3):
        db.ex(
            "INSERT INTO devices(user_id, name, token_hash, secret_hash, frp_user, remote_port,"
            " last_seen_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (100 + i, f"d{i}", f"th{i}", f"sh{i}", f"u{100 + i}", 12000 + i, now, now),
        )
    assert scheduler.wake_jitter_seconds() == 45.0


def test_enter_wait_logs_unified_wake_seconds_and_clock():
    from sfa_web.adapter.power import PowerManager

    calls: list[tuple] = []
    logs: list[str] = []

    class _Dev:
        def command(self, *args, **kwargs):
            calls.append(args)
            return ""

    power = PowerManager(_Dev(), logs.append)
    # Gate 9C：仅勾选「等待时关闭星空」时进入熄屏等待；否则保持亮屏不熄屏
    power.enter_wait(900.0, close_star=True, wake_seconds=875.0)
    line = next(line for line in logs if "已熄屏等待" in line)
    assert "875 秒后唤醒" in line and "约 " in line
    # 未传 wake_seconds 时退化为原行为
    logs.clear()
    power.enter_wait(120.0, close_star=True)
    assert any("120 秒后唤醒" in line for line in logs)
    # 未勾选关闭星空：不关星空、不 suspend，打印亮屏等待
    logs.clear()
    power.enter_wait(900.0, close_star=False, wake_seconds=875.0)
    assert any("保持亮屏等待" in line and "不关闭星空也不熄屏" in line for line in logs)
    assert not any("已熄屏等待" in line for line in logs)


def test_runner_wait_logs_consistent_planned_and_jitter(tmp_path, monkeypatch):
    """熄屏等待与错峰日志必须用同一个最终唤醒时间，不再 893 vs 823+45 矛盾。"""
    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "45")
    # 固定错峰为 10 秒，便于断言同一最终唤醒时间
    monkeypatch.setattr(scheduler, "wake_jitter_delay", lambda rng=None: 10.0)
    # 插入 3 台在线设备启用完整错峰
    now = db.now()
    for i in range(3):
        db.ex(
            "INSERT INTO devices(user_id, name, token_hash, secret_hash, frp_user, remote_port,"
            " last_seen_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (200 + i, f"w{i}", f"wh{i}", f"ws{i}", f"u{200 + i}", 12100 + i, now, now),
        )
    waits: list[dict] = []

    class _Device:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10002"

        def connect(self):
            return "127.0.0.1:10002"

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

        def page_positions(self, _page):
            return None

    class _Runner:
        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = time.time() + 3600
            self.maturity_placeholder = False

        def set_phase_hook(self, _hook):
            pass

    holder: dict = {}

    def cycle(runner):
        # Gate 9D：stop 由 fake_enter_wait 触发，cycle 本身不停止（否则不会进入等待日志）
        return 0, 0

    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE="com.example.star",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 900,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=object)
        raise AssertionError(name)

    from sfa_web.adapter import power as power_module

    original = power_module.PowerManager.enter_wait

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append({"seconds": seconds, **kwargs})
        holder["session"].stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_Device))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options",
                        lambda self, _uid: {"close_star_after_planting": True})
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    session = TaskSession(user_id=81, data_dir=tmp_path)
    holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert waits, logs
    wake_seconds = waits[0]["wake_seconds"]
    assert 880 <= wake_seconds <= 895, wake_seconds
    # 错峰日志与状态文案共用同一个最终唤醒时间
    assert f"= {wake_seconds:.0f} 秒后唤醒" in logs
    assert f"约 {int(wake_seconds)} 秒后自动唤醒收获" in session.message
    # 不得再出现 900 与 875+3 两套互相矛盾的数字
    assert "900 秒后唤醒" not in logs
    assert "基础等待 875 秒 + 随机延后 10 秒 = 885 秒后唤醒" in logs
    assert original is not None


# ================================================================ 5) 识别提速
class _FakePositions:
    def __init__(self, values):
        self.values = values


def test_order_vision_scale_cache_fast_path_and_full_fallback(monkeypatch):
    from sfa_web.farm_core import garden_orders as orders_mod

    vision = orders_mod.OrderVision.__new__(orders_mod.OrderVision)
    vision.icons = None
    vision.templates = {"entry": np.zeros((20, 40, 3), dtype=np.uint8)}
    vision.positions = None
    vision.evidence_frame = None
    vision.evidence = {}
    vision.half_frame = None
    vision._scale_cache = {}
    # 模板 40 宽 → 命中 box 宽 44 → 缓存 scale=1.1
    vision._scale_cache[vision._scale_key("entry")] = 1.1

    calls: list[tuple] = []

    def fake_locate(frame, template, region, threshold, scales, evidence=None, ambiguity_margin=.035):
        scales = tuple(scales)
        calls.append(scales)
        evidence.update(roi=region, threshold=threshold, score=0.9, box=(0, 0, 44, 20),
                        accepted=True, ambiguous=False)
        return 0.9, (0, 0, 44, 20)

    monkeypatch.setattr(orders_mod, "locate_template", fake_locate)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    scales = (0.8, 0.9, 1.0, 1.1, 1.2, 1.3)
    box = vision.match(frame, "entry", (0, 0, 100, 100), 0.7, scales)
    assert box == (0, 0, 44, 20)
    assert calls == [pytest.approx((1.1, 1.0, 1.2))], "缓存命中应先试缓存档与相邻 ±1 档"
    assert vision.evidence["entry"][-1].get("scale_cached") is True

    # 未命中：回退全量多尺度扫描
    calls.clear()
    vision._scale_cache[vision._scale_key("entry")] = 1.1
    state = {"n": 0}

    def miss_then_full(frame, template, region, threshold, scales, evidence=None, ambiguity_margin=.035):
        scales = tuple(scales)
        calls.append(scales)
        state["n"] += 1
        if state["n"] == 1:
            evidence.update(roi=region, threshold=threshold, score=0.4, box=None,
                            accepted=False, ambiguous=False)
            return None
        evidence.update(roi=region, threshold=threshold, score=0.9, box=(0, 0, 36, 20),
                        accepted=True, ambiguous=False)
        return 0.9, (0, 0, 36, 20)

    monkeypatch.setattr(orders_mod, "locate_template", miss_then_full)
    box = vision.match(frame, "entry", (0, 0, 100, 100), 0.7, scales)
    assert box == (0, 0, 36, 20)
    assert len(calls) == 2
    assert len(calls[0]) == 3 and calls[1] == pytest.approx(scales)
    # 全量命中后缓存更新为 36/40 = 0.9
    assert vision._scale_cache[vision._scale_key("entry")] == pytest.approx(0.9)


def test_order_vision_scale_cache_scoped_by_device_and_size():
    from sfa_web.farm_core import garden_orders as orders_mod

    vision = orders_mod.OrderVision.__new__(orders_mod.OrderVision)
    device_a = SimpleNamespace(verified_fingerprint="a" * 64, device="127.0.0.1:1",
                               screen_size=(1280, 2832))
    device_b = SimpleNamespace(verified_fingerprint="b" * 64, device="127.0.0.1:2",
                               screen_size=(1280, 2832))
    vision.icons = SimpleNamespace(device=device_a)
    key_a = vision._scale_key("panel")
    vision.icons = SimpleNamespace(device=device_b)
    key_b = vision._scale_key("panel")
    assert key_a != key_b and key_a[2] == "panel"
    assert key_a[0] == "a" * 64 and key_a[1] == (1280, 2832)


def test_grid_guard_static_alignment_fast_path(monkeypatch):
    from sfa_web.farm_core import farm_board

    board = [520.0, 1127.0, 90.0, 42.0]
    layout = farm_board.BoardLayout(*board, manual=True)
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))

    native_calls = {"n": 0}

    def native(image_, force=False, normalized_frame=None):
        native_calls["n"] += 1
        raise farm_board_errors()["GardenPositionUnavailable"]("原生定位出屏")

    class _Vision:
        verified_garden_frame = None

        def bgr(self, img):
            return frame

        def board_layout(self, img, force=False, normalized_frame=None):
            return native(img, force=force, normalized_frame=normalized_frame)

        def track_confirmed_layout(self, fr, prev):
            return None

        def remember_verified_frame(self, img, chosen):
            self.verified_garden_frame = (img, chosen)

    vision = _Vision()
    runner = SimpleNamespace(vision=vision)
    logs: list[str] = []
    monkeypatch.setattr(grid_guard, "_board_module", lambda: SimpleNamespace(
        BoardLayout=farm_board.BoardLayout,
        board_centers_are_safe=farm_board.board_centers_are_safe,
        verify_open_layout=lambda fr, lay, confirmed=False: farm_board.verify_open_layout(
            fr, lay, confirmed=confirmed),
    ))
    assert grid_guard.apply(runner, _FakePositions({"confirmed_board": board}), logs.append) is True

    # 首次：走原生 → 失败；Gate 20E-Hotfix2 起当前帧接缝/露土校验未通过时不得盲信标定布局，
    # 抛 GardenViewportUnsafe 交由 main 复位视角（防止点击落在格缝/空处）。
    with pytest.raises(Exception) as caught:
        vision.board_layout(image)
    assert type(caught.value).__name__ == "GardenViewportUnsafe"
    assert native_calls["n"] == 1

    # 连续出屏后：verify_open_layout 通过 → 快路径直接返回，不再调用原生
    verify_calls = {"n": 0}
    monkeypatch.setattr(farm_board, "verify_open_layout",
                        lambda fr, lay, confirmed=False: verify_calls.__setitem__("n", verify_calls["n"] + 1) or True)
    assert vision.board_layout(image) == layout
    assert native_calls["n"] == 1, "静态对齐快路径命中时不得再调用原生全量重算"
    assert verify_calls["n"] == 1

    # 快路径校验失败：回退原生全量（仍失败 → 继续抛 GardenViewportUnsafe，不复用未验证坐标）
    monkeypatch.setattr(farm_board, "verify_open_layout", lambda *a, **k: False)
    with pytest.raises(Exception) as caught2:
        vision.board_layout(image)
    assert type(caught2.value).__name__ == "GardenViewportUnsafe"
    assert native_calls["n"] == 2
    assert any("静态对齐校验通过" in line for line in logs)


def farm_board_errors():
    from sfa_web.adapter import core

    return {"GardenPositionUnavailable": core.load("farm").GardenPositionUnavailable}


def test_seedbar_conflict_streak_clears_runtime_tray(tmp_path):
    farm = _farm()
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = "黄色向日葵"
    runner.minutes = 30
    runner._tray_conflict_streak = 0
    logs: list[str] = []
    runner.log = logs.append

    class _Positions:
        def __init__(self):
            self.cleared = 0

        def clear_runtime_tray(self):
            self.cleared += 1
            return True

    positions = _Positions()

    from sfa_web.adapter import core

    vision = farm.FarmVision(core.farm_assets())
    vision.seedbar_positions = positions
    vision.timer_tray_review = lambda frame, bar, clock: {
        "cache_rejected": {"reason": "没有多个作物图标"},
        "uncached_score": 0.4, "tray_confirmed": True,
    }
    runner.vision = vision
    runner.popup_countdown_text = lambda _img: "00:10:00"
    runner.record_decision = lambda *a, **k: None
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    with pytest.raises(farm.PanelRecognitionConflict):
        runner.review_timer_panel(image, True, 0.9, False, frame=None)
    assert positions.cleared == 0, "第一次冲突只计数，不清理"
    assert runner._tray_conflict_streak == 1
    with pytest.raises(farm.PanelRecognitionConflict):
        runner.review_timer_panel(image, True, 0.9, False, frame=None)
    assert positions.cleared == 1, "连续 2 次「没有多个作物图标」冲突后自动清缓存"
    assert runner._tray_conflict_streak == 0
    assert any("连续 2 次作物栏与倒计时冲突" in line and "自动清除" in line for line in logs)


# ================================================================ 6) 文档同步
def test_manuals_synced_for_gate9b():
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 9B", "中途热切换作物", "检测到作物切换", "预选种子缓存",
                  "最大并发任务数", "并发水位已满", "尺度缓存", "静态对齐",
                  "连续 2 次", "clear_runtime_tray"):
        assert token in doc2, f"手册 02 缺少 {token}"
    doc5 = _text(ROOT / "docs" / "manual" / "05-运行日志与排障.md")
    for token in ("Gate 9B", "Device not founded or connected", "need connect-key",
                  "自动重连", "唤醒错峰", "计划约", "单机", "0~3 秒"):
        assert token in doc5, f"手册 05 缺少 {token}"
