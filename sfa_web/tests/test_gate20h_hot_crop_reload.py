"""Gate 20H：运行中修改作物/配置下一轮热生效（不再停留在旧作物与旧周期）。

根因：蓝图模式（Gate 20G 默认）接手后不再进入经典引擎 `state == 'empty'` 播种分支，
`refresh_live_crop(before_sow=True)` → `apply_pending_crop_switch()` 永远不被调用；
`stage_crop_switch` 只把新作物挂起在 `_pending_crop_target`，于是地平面上继续用
启动时的旧作物名 / 旧周期 / 旧种子模板执行。

覆盖：
  1. FarmRunner.apply_live_crop_config：变化时立即更新作物名/周期/模板、清空上一轮
     作物栏模板与预选种子坐标缓存、打印固定日志；未变化时无日志无缓存清理；
  2. runner 主循环每轮唤醒前热加载最新持久化配置，检测到变化后下一轮按新作物执行；
     配置未变化时不重复调用应用器、无冗余日志；
  3. 「粉色初心蕊」内置模板 pink_chuxin.png 解析正常（15 分钟），与「粉色筑梦花」区分；
  4. 保存配置接口（PUT /api/v1/config/farm）同步更新 farm_desired_state 配置快照。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from sfa_web import desired_state
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "sfa_web" / "assets" / "farm"
PINK_ZM = ASSETS / "pink_zhumeng.png"
PINK_CX = ASSETS / "pink_chuxin.png"
LOG_PREFIX = "检测到种植配置已更新：目标作物"


def _new_runner(tmp_path: Path, *, crop="粉色筑梦花", minutes=30, template=PINK_ZM):
    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.crop_name = crop
    runner.minutes = minutes
    runner.custom_name = ""
    runner.seed_template_path = str(template)
    runner.seed_template = Image.new("RGB", (4, 4), (1, 2, 3))
    runner.logs = []
    runner.log = runner.logs.append
    runner.vision = SimpleNamespace(seedbar_positions=None,
                                    seed_match_evidence={"old": 1},
                                    seed_match_adapted=True)
    runner.device_seed = ("old/path.png", 111, "old-template")
    runner._confirmed_seed = (crop, (10, 20))
    runner.confirmed_seedbar_response = "old-frame"
    runner.seedbar_before_slide = "old-frame"
    runner.seedbar_model_attempted = True
    runner._l2_seed_candidate = {"point": (1, 2)}
    runner._l2_attempts = 3
    runner._l2_vlm_at = 12.5
    runner._tray_vlm_at = 13.5
    runner._pending_crop_target = {"crop_name": "旧待切换", "minutes": 1,
                                   "seed_template": "", "custom_name": ""}
    runner._pending_crop_logged = ("旧待切换", 1, "")
    runner._crop_switched_recently = False
    return runner


# ================================================================ 1) 立即热更新应用器
def test_apply_live_crop_config_switches_and_clears_seed_cache(env, tmp_path):
    assert PINK_ZM.is_file() and PINK_CX.is_file()
    runner = _new_runner(tmp_path)

    assert runner.apply_live_crop_config(
        crop_name="粉色初心蕊", minutes=15, seed_template=str(PINK_CX), custom_name="") is True
    assert runner.crop_name == "粉色初心蕊"
    assert runner.minutes == 15
    assert runner.seed_template_path == str(PINK_CX)
    assert runner.seed_template is not None
    assert runner.custom_name == ""
    # 上一轮作物栏模板匹配坐标 / 预选种子 / L2 候选全部清空，强制本轮重新定位新作物按钮
    assert runner.device_seed == (None, None, None)
    assert runner._confirmed_seed is None
    assert runner.confirmed_seedbar_response is None
    assert runner.seedbar_before_slide is None
    assert runner.seedbar_model_attempted is False
    assert runner._l2_seed_candidate is None and runner._l2_attempts == 0
    assert runner._l2_vlm_at == 0.0 and runner._tray_vlm_at == 0.0
    assert runner._pending_crop_target is None
    assert runner.vision.seed_match_evidence == {}
    assert runner.vision.seed_match_adapted is False
    assert any(
        "检测到种植配置已更新：目标作物 粉色筑梦花 → 粉色初心蕊（周期 30→15 分钟），本轮将按新作物执行"
        in line for line in runner.logs), runner.logs
    # 新作物周期进入调度：播种后 15 分钟 + 2 秒
    assert farm_mod.runner_next_check_seconds(runner, True) == 15 * 60 + 2

    # 配置未变化：无日志、无缓存清理（caches 保持上一轮已重置状态）
    runner.device_seed = ("keep", 1, "keep")
    before = len(runner.logs)
    assert runner.apply_live_crop_config(
        crop_name="粉色初心蕊", minutes=15, seed_template=str(PINK_CX), custom_name="") is False
    assert runner.device_seed == ("keep", 1, "keep")
    assert len(runner.logs) == before

    # 周期单独变化也立即生效
    assert runner.apply_live_crop_config(
        crop_name="粉色初心蕊", minutes=20, seed_template=str(PINK_CX), custom_name="") is True
    assert runner.minutes == 20
    assert any("（周期 15→20 分钟）" in line for line in runner.logs), runner.logs

    # 新 BlueprintEngine 读取到最新目标作物与周期
    engine = be.BlueprintEngine(runner)
    assert engine._default_minutes() == 20
    assert engine.runner.crop_name == "粉色初心蕊"


def test_pink_chuxin_builtin_template_resolves_15_minutes(env):
    info = sample_registry.resolve_seed_template_info(None, "粉色初心蕊", "")
    assert info["path"].endswith("pink_chuxin.png"), info
    other = sample_registry.resolve_seed_template_info(None, "粉色筑梦花", "")
    assert other["path"].endswith("pink_zhumeng.png"), other
    from sfa_web import farm_config

    norm = farm_config.normalize({"crop": "粉色初心蕊"})
    assert norm["minutes"] == 15
    assert farm_config.effective_crop_name(norm) == "粉色初心蕊"


# ================================================================ 2) runner 每轮热加载
class _FakeDevice:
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


class _FakeOrders:
    def __init__(self, *args, **kwargs):
        self.due = 0.0
        self.count = SimpleNamespace(ready=0, refreshing=0)

    def step(self, *args, **kwargs):
        return True


def _run_two_rounds(tmp_path, monkeypatch, *, switch_after_round1: bool):
    config_a = {
        "crop_name": "粉色筑梦花", "minutes": 30, "seed_template": str(PINK_ZM),
        "_farm_config": {"custom_name": ""}, "order_auto_submit": True,
        "close_star_after_planting": True, "click_interval_ms": 600,
        "seedbar_scroll_speed": 600, "order_scroll_speed": 500,
        "device_batch": True, "auto_open": True, "auto_recover": True,
        "slow_mode": False, "grid_model_beta": True, "cloud_vlm_assist": True,
    }
    config_b = {**config_a, "crop_name": "粉色初心蕊", "minutes": 15,
                "seed_template": str(PINK_CX)}
    state = {"phase": 1}
    applied: list[dict] = []
    rounds: list[tuple] = []

    class _Runner:
        _load_seed_template = farm_mod.FarmRunner._load_seed_template
        _clear_seed_match_cache = farm_mod.FarmRunner._clear_seed_match_cache
        device_seed_path = farm_mod.FarmRunner.device_seed_path

        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.crop_name = args[3]
            self.minutes = args[4]
            self.seed_template_path = str(args[5] or "")
            self.seed_template = None
            self.custom_name = ""
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None,
                                          seed_match_evidence={}, seed_match_adapted=False)
            self.observed_maturity_at = None
            self.maturity_placeholder = False
            self.logs = []
            self.device_seed = (None, None, None)
            self._confirmed_seed = None
            self.confirmed_seedbar_response = None
            self.seedbar_before_slide = None
            self.seedbar_model_attempted = False
            self._l2_seed_candidate = None
            self._l2_attempts = 0
            self._l2_vlm_at = 0.0
            self._tray_vlm_at = 0.0
            self._pending_crop_target = None
            self._pending_crop_logged = None
            self._crop_switched_recently = False

        def set_phase_hook(self, _hook):
            pass

        def apply_live_crop_config(self, **kwargs):
            applied.append(dict(kwargs))
            return farm_mod.FarmRunner.apply_live_crop_config(self, **kwargs)

    session = runner_module.TaskSession(user_id=77, data_dir=tmp_path)

    def cycle(runner):
        if len(rounds) == 0:
            # 首轮建立旧作物的坐标 / 模板缓存，模拟用户休眠期间改配置
            runner.device_seed = ("old/cache.png", 1, "old-template")
            runner._confirmed_seed = ("粉色筑梦花", (10, 20))
            runner.vision.seed_match_evidence = {"old": True}
            runner.vision.seedbar_positions = SimpleNamespace(path=tmp_path / "pp.json")
            rounds.append((runner.crop_name, runner.minutes, None))
        else:
            seed_path = runner.device_seed_path()
            rounds.append((runner.crop_name, runner.minutes, {
                "device_seed": runner.device_seed,
                "confirmed_seed": runner._confirmed_seed,
                "evidence": runner.vision.seed_match_evidence,
                "seed_path": Path(seed_path).name if seed_path else "",
                "template_path": runner.seed_template_path,
            }))
        if len(rounds) == 1:
            if switch_after_round1:
                state["phase"] = 2
        else:
            session.stop.set()
        return (0, 0)

    def farm_options(_uid):
        return dict(config_a if state["phase"] == 1 else config_b)

    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: SimpleNamespace(configure=lambda *a: None, stop=lambda *a: None),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE="com.example.star",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 0.05,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_FakeOrders)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_FakeDevice))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options",
                        lambda self, _uid: farm_options(_uid))
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    monkeypatch.setattr(runner_module, "STAY_AWAKE_SECONDS", 60.0)
    runner_module.TaskManager(data_root=tmp_path)._run(
        session, {"address": "127.0.0.1:10002"})
    return session, applied, rounds


def test_runner_hot_reloads_changed_crop_before_next_round(tmp_path, monkeypatch):
    session, applied, rounds = _run_two_rounds(tmp_path, monkeypatch,
                                               switch_after_round1=True)
    assert rounds[0][:2] == ("粉色筑梦花", 30)
    assert rounds[1][:2] == ("粉色初心蕊", 15), rounds
    cache = rounds[1][2]
    assert cache["device_seed"] == (None, None, None)
    assert cache["confirmed_seed"] is None
    assert cache["evidence"] == {}
    assert cache["template_path"] == str(PINK_CX)
    import hashlib

    crop_hash = hashlib.sha256("粉色初心蕊".encode()).hexdigest()[:24]
    assert cache["seed_path"].endswith(f"-{crop_hash}.png"), cache
    assert len(applied) == 1 and applied[0]["crop_name"] == "粉色初心蕊", applied
    assert applied[0]["minutes"] == 15
    assert applied[0]["seed_template"] == str(PINK_CX)
    text = "\n".join(item["text"] for item in session.tail(0, 500)["lines"])
    assert ("检测到种植配置已更新：目标作物 粉色筑梦花 → 粉色初心蕊"
            "（周期 30→15 分钟），本轮将按新作物执行") in text, text


def test_runner_no_reload_work_when_config_unchanged(tmp_path, monkeypatch):
    session, applied, rounds = _run_two_rounds(tmp_path, monkeypatch,
                                               switch_after_round1=False)
    assert [item[:2] for item in rounds] == [("粉色筑梦花", 30), ("粉色筑梦花", 30)]
    assert applied == [], "配置未变化时不应调用热更新应用器（无多余开销）"
    text = "\n".join(item["text"] for item in session.tail(0, 500)["lines"])
    assert LOG_PREFIX not in text


# ================================================================ 3) 保存配置同步 desired_state
def test_put_config_updates_desired_state_snapshot(client, helpers):
    helpers.register(client, "g20h-cfg@example.com")
    ticket = helpers.ticket("g20h-cfg@example.com")
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert payload["ok"] is True, payload
    token = payload["device_token"]
    uid = helpers.user_id("g20h-cfg@example.com")
    resp = client.put("/api/v1/config/farm", headers={"Authorization": f"Bearer {token}"},
                      json={"value": {"crop": "粉色初心蕊", "minutes": 15},
                            "expected_revision": 0, "source": "app"})
    assert resp.status_code == 200, resp.text
    snapshot = desired_state.get(uid)
    assert snapshot["config"].get("crop") == "粉色初心蕊"
    assert snapshot["config"].get("minutes") == 15
    assert snapshot["desired_running"] is False
