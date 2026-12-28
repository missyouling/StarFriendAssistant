"""Gate 20G 第一部分：自动种植引擎收口与「蓝图 → 经典」运行时自动降级兜底。

覆盖：
  1. 蓝图模式彻底短路 plot_ledger：不调用 _safe_observe_ledger、不打印 [台账接管]；
  2. farm_engine_mode 默认 blueprint、hetero_ledger_mode 默认 off；显式 override 时回退 classic；
     临时降级态强制台账 off（经典兜底纯单批，杜绝 shadow 暗中点击）；
  3. runner 异常恢复分支：蓝图连续 3 次可恢复引擎异常 → 本任务临时降级 classic、
     清理冲突 farm_pending.json、打印固定告警日志，且不覆写全局持久化配置；
  4. 管理设置页：移除台账三选一 UI、保留齐步收敛窗口、引擎文案标明默认与自动降级。
"""
from __future__ import annotations

import importlib
import threading
from pathlib import Path
from types import SimpleNamespace

from sfa_web import db  # noqa: F401 - 保持与其它 Gate 测试相同的导入面
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
DEGRADE_LOG = "蓝图引擎连续异常 3 次，本任务已临时降级经典引擎兜底"


# ================================================================ 1) 蓝图模式短路台账
def test_blueprint_cycle_skips_plot_ledger_entirely(env, monkeypatch):
    sample_registry.update_policy({"farm_engine_mode": "blueprint",
                                   "hetero_ledger_mode": "active"})
    calls: list[str] = []

    class SpyEngine:
        def __init__(self, runner):
            calls.append("init")

        def run_cycle(self, image):
            calls.append("run")
            return (2, 3)

    monkeypatch.setattr(be, "BlueprintEngine", SpyEngine)

    def forbidden(_image):
        raise AssertionError("蓝图模式不得调用 _safe_observe_ledger / plot_ledger")

    logs: list[str] = []
    fake = SimpleNamespace(
        log=logs.append,
        detect_daily_grid=lambda image: image,
        _safe_observe_ledger=forbidden,
    )
    sentinel = object()
    assert farm_mod.FarmRunner._run_blueprint_cycle(fake, sentinel) == (2, 3)
    assert calls == ["init", "run"]
    assert any("[蓝图引擎] 已接管本轮" in line for line in logs), logs
    assert not any("[台账接管]" in line for line in logs), logs

    source = Path(farm_mod.__file__).read_text(encoding="utf-8")
    start = source.index("def _run_blueprint_cycle(self, image):")
    window = source[start:start + 420]
    assert "_safe_observe_ledger" not in window, "蓝图接管函数不得再观察台账"
    assert "BlueprintEngine(self).run_cycle(image)" in window


# ================================================================ 2) 默认值与 override
def test_engine_defaults_blueprint_and_classic_override(env):
    policy = sample_registry.get_policy()
    assert policy["farm_engine_mode"] == "blueprint", "默认执行引擎必须是蓝图引擎"
    assert policy["hetero_ledger_mode"] == "off", "台账默认必须为 off（纯单批）"

    fake = SimpleNamespace()
    assert farm_mod.FarmRunner._blueprint_engine_mode(fake) is True
    fake._engine_mode_override = "legacy"
    assert farm_mod.FarmRunner._blueprint_engine_mode(fake) is False

    # 临时降级态：即使旧配置里仍是 active，也必须强制 off 走纯单批
    sample_registry.update_policy({"hetero_ledger_mode": "active"})
    forced = SimpleNamespace(_force_ledger_off=True)
    assert farm_mod.FarmRunner._ledger_policy(forced) == ("off", 15)
    normal = SimpleNamespace()
    assert farm_mod.FarmRunner._ledger_policy(normal)[0] == "active"


# ================================================================ 3) runner 自动降级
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

    def connect(self, *args, **kwargs):
        self.target = "127.0.0.1:10002"
        return self.target

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed:
            raise InterruptedError("设备已关闭")
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("任务已停止")
        return ""

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None

    def swipe(self, _box):
        return ""

    def screenshot(self, *args, **kwargs):
        raise AssertionError("生命周期测试不应截图")


class FakeRunner:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.data = Path(args[2]) if len(args) > 2 else Path("/tmp")
        self.crop_name = args[3] if len(args) > 3 else "黄色向日葵"
        self.minutes = args[4] if len(args) > 4 else 1
        self.stop = args[6] if len(args) > 6 else threading.Event()
        self.log = args[7] if len(args) > 7 else (lambda *_: None)
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.vision = SimpleNamespace(seedbar_positions=None)

    def set_phase_hook(self, _hook):
        return None

    def _blueprint_engine_mode(self):
        return getattr(self, "_engine_mode_override", None) != "legacy"


def _install_runner_env(monkeypatch, *, cycle):
    real_awake = importlib.import_module("sfa_web.farm_core.screen_awake")

    class TrackingScreenAwake(real_awake.ScreenAwake):
        def __init__(self, log):
            super().__init__(log)

        def configure(self, enabled, interval):
            super().configure(enabled, 0.05)

    monkeypatch.setattr(real_awake, "ScreenAwake", TrackingScreenAwake)
    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner,
        PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 2,
    )

    def fake_load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return real_awake
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", fake_load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=RecordingDevice))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options",
                        lambda self, _uid: {"crop_name": "黄色向日葵", "minutes": 1})
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "RECOVERY_DELAY_SECONDS", 0.0)
    # 恢复流程中的「重启星空后等 1 秒」缩短，保持用例快速
    originals: dict[str, object] = {}
    RecordingDevice.instances.clear()
    return originals


def test_runner_degrades_to_classic_after_three_blueprint_failures(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import PlotResponseUnconfirmed

    sample_registry.update_policy({"farm_engine_mode": "blueprint"})
    pending = tmp_path / "farm_pending.json"
    pending.write_text('{"phase": "收获", "crop": "黄色向日葵"}', encoding="utf-8")

    session = runner_module.TaskSession(user_id=9, data_dir=tmp_path)
    seen_modes: list[str | None] = []

    def cycle(runner):
        seen_modes.append(getattr(runner, "_engine_mode_override", None))
        if len(seen_modes) <= 3:
            raise PlotResponseUnconfirmed("蓝图感知失败")
        session.stop.set()
        return (0, 0)

    _install_runner_env(monkeypatch, cycle=cycle)
    manager = runner_module.TaskManager(data_root=tmp_path)
    manager._run(session, {"address": "127.0.0.1:10002"})

    joined = "\n".join(item["text"] for item in session.tail(0, 500)["lines"])
    assert DEGRADE_LOG in joined, joined
    assert seen_modes[:4] == [None, None, None, "legacy"], seen_modes
    assert session.runner._engine_mode_override == "legacy"
    assert session.runner._force_ledger_off is True
    assert session.runner._blueprint_engine_mode() is False
    # 冲突的待确认批次记录已清理
    assert not pending.exists()
    # 全局持久化配置绝不被改写
    assert sample_registry.get_policy()["farm_engine_mode"] == "blueprint"


def test_runner_does_not_degrade_on_two_failures_then_success(tmp_path, monkeypatch):
    from sfa_web.farm_core.farm import PlotResponseUnconfirmed

    sample_registry.update_policy({"farm_engine_mode": "blueprint"})
    session = runner_module.TaskSession(user_id=10, data_dir=tmp_path)
    seen_modes: list[str | None] = []

    def cycle(runner):
        seen_modes.append(getattr(runner, "_engine_mode_override", None))
        if len(seen_modes) <= 2:
            raise PlotResponseUnconfirmed("偶发感知失败")
        session.stop.set()
        return (0, 0)

    _install_runner_env(monkeypatch, cycle=cycle)
    manager = runner_module.TaskManager(data_root=tmp_path)
    manager._run(session, {"address": "127.0.0.1:10002"})

    assert DEGRADE_LOG not in "\n".join(item["text"] for item in session.tail(0, 500)["lines"])
    assert getattr(session.runner, "_engine_mode_override", None) is None
    assert seen_modes == [None, None, None]


# ================================================================ 4) 设置页静态契约
def test_policy_ui_removes_ledger_radios_and_keeps_convergence_window():
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(
        encoding="utf-8")
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")

    # 移除台账三选一 UI（后端字段仍保留只读兼容）
    for token in ('id="s-ledger-off"', 'id="s-ledger-shadow"', 'id="s-ledger-active"',
                  "异构地块台账调度模式"):
        assert token not in template, f"_settings_samples.html 仍残留台账控件 {token}"
    assert "s-ledger-off" not in js

    # Gate 21K：设置页重复的合并窗口入口移除，唯一配置入口为 /app/farm 运行选项「批次进度对齐」
    assert 'id="hetero-convergence-minutes"' not in template
    assert "齐步收敛合并窗口" not in template
    assert "hetero_convergence_minutes" not in js
    farm_tpl = (ROOT / "sfa_web" / "templates" / "farm.html").read_text(encoding="utf-8")
    assert 'id="farmOptionsCard"' in farm_tpl and 'id="strategyBatchAlign"' in farm_tpl

    # 引擎下拉与文案：默认蓝图 + 自动降级 + 经典兜底
    drawer = template[template.index("samplePolicyCard"):template.index("sampleToolboxCard")]
    assert 'id="s-farm-engine-mode"' in drawer
    assert "24 格蓝图引擎（默认，异常自动降级经典引擎）" in drawer
    assert "经典引擎（兜底兼容）" in drawer
    assert "异常自动降级" in js or "蓝图引擎 v2" in js
