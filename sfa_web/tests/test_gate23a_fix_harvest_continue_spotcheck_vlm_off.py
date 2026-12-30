"""Gate 23A-fix：收获篮不再按 due_count 硬停 + 漂移补种抽查闭环 + 游戏业务强制关闭 cloud_vlm_assist。"""
from __future__ import annotations

import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from sfa_web import config, config_store, db, farm_config
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import digital_twin, sample_autolearn

LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)
NOW = 1_800_000_000.0
BASKET_POINT = (450, 1700)
SEED_POS = (430, 1700)
STAR_BUNDLE = "com.atomicservice.6917586830203553346"


def _insert_user(email: str) -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, "user", f"用户-{email[:6]}", version, stamp, stamp, stamp)))


def _set_plot(uid: int, plot_no: int, state: str, crop_code: str = "",
              *, planted_at: int | None = None, mature_at: int | None = None) -> None:
    fields: dict[str, object] = {"state": state, "crop_code": crop_code,
                                 "data_source": "server_planted"}
    if planted_at is not None:
        fields["planted_at"] = planted_at
    if mature_at is not None:
        fields["mature_at"] = mature_at
    digital_twin.update_plot(uid, plot_no, fields)


def _rows_by_no(uid: int) -> dict[int, dict]:
    rows = db.q("SELECT * FROM plot_twin_state WHERE user_id = ? ORDER BY plot_no", (uid,))
    return {int(row["plot_no"]): row for row in rows}


def _crop_grow() -> int:
    return max(1, int(digital_twin.crop_grow_minutes("C05") or 0))


class _Vision:
    def __init__(self) -> None:
        self.seedbar = False
        self.basket = False
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None

    def seedbar_visible(self, image, normalized_frame=None) -> bool:
        return bool(self.seedbar)

    def basket_position(self, image, normalized_frame=None):
        return BASKET_POINT if self.basket else None

    def overlay_scores(self, image):
        return (0.9 if self.basket else 0.0, 0.9 if self.seedbar else 0.0)


class _Runner:
    """Gate 23A-fix 假 runner：模拟收获篮实际成熟格数 > 台账到期数、漂移补种后抽查回执。"""

    def __init__(self, tmp_path: Path, uid: int, *, responses=None,
                 basket_remaining: int = 0, harvest_after_probe: int = 0) -> None:
        self.data = Path(tmp_path)
        self.owner_user_id = uid
        self.crop_code = "C05"
        self.crop_name = "粉色筑梦花"
        self.minutes = 30
        self.plot_crop_plan: dict[int, str] = {}
        self.logs: list[str] = []
        self.log = self.logs.append
        self.phase = "idle"
        self.stop = threading.Event()
        self.retry_soon = False
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self._blueprint_remaining_seconds = None
        self._last_probe_remaining = None
        self.last_image = Image.new("RGB", (852, 1920), (20, 40, 20))
        self.vision = _Vision()
        self.device = SimpleNamespace(device="dev-23afix", verified_fingerprint="fp-23afix")
        self.clock_ref = {"t": NOW}
        self.clicks: list[tuple[int, int]] = []
        self.click_phases: list[str] = []
        self.batches: list[dict] = []
        self.waits: list[float] = []
        self.screenshots = 0
        self.dismiss_calls = 0
        self.responses = deque(responses or [])
        self.harvest_sent = 0
        self.sow_sent = 0
        self.seed_pos = SEED_POS
        self.harvest_point = BASKET_POINT
        self.select_crop_calls: list[str] = []
        self.settings = {"cloud_vlm_assist": False, "grid_model_beta": False,
                         "slow_mode": False}
        self.basket_remaining = int(basket_remaining or 0)
        self.harvest_after_probe = int(harvest_after_probe or 0)
        self.orders = None

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def _cloud_model_endpoint(self):
        return None

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}

    def foreground_bundles(self):
        return {STAR_BUNDLE}

    def _next_image(self):
        self.screenshots += 1
        self.last_image = Image.new(
            "RGB", (852, 1920), (20, 40, (20 + self.screenshots) % 200))
        return self.last_image

    def transition_screenshot(self, *args, **kwargs):
        return self._next_image()

    def screenshot(self, *args, **kwargs):
        return self._next_image()

    def wait(self, seconds):
        self.waits.append(seconds)

    def click(self, point, reference=None):
        self.clicks.append((int(point[0]), int(point[1])))
        self.click_phases.append(self.phase)
        if self.phase == "sow":
            self.vision.seedbar = True
            self.vision.basket = False

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        self.batches.append({"point": tuple(point), "count": count,
                             "harvest": harvest, "chunk": chunk_size})
        if harvest:
            if self.basket_remaining > 0:
                tapped = min(count, self.basket_remaining)
                self.basket_remaining -= tapped
                self.vision.basket = self.basket_remaining > 0
            else:
                tapped = count
                self.vision.basket = False
            self.harvest_sent += tapped
            self._next_image()
            return tapped
        self.sow_sent += count
        # 模拟批量连播后作物栏提前收起（实际只种满少数空地）
        self.vision.seedbar = False
        self._next_image()
        return count

    def read_plot_response(self, *, max_frames=3):
        if not self.responses:
            raise AssertionError("意外的 read_plot_response 调用：测试应显式提供回执")
        state, remaining = self.responses.popleft()
        self._last_probe_remaining = remaining
        basket = None
        if state == "empty":
            self.vision.seedbar = True
            self.vision.basket = False
        elif state == "mature":
            self.vision.seedbar = False
            self.vision.basket = True
            if self.basket_remaining <= 0:
                self.basket_remaining = max(1, int(self.harvest_after_probe or 1))
            basket = self.harvest_point
        else:
            self.vision.seedbar = False
            self.vision.basket = False
        return state, self._next_image(), basket

    def safe_batch_harvest_point(self, image, basket):
        return self.harvest_point

    def confirm_seed(self, image):
        return None

    def crop_position(self, image):
        return self.seed_pos, image

    def select_plot_crop(self, crop_code, image):
        self.select_crop_calls.append(crop_code)
        return self.seed_pos, image

    def dismiss_overlay_no_grid(self, image=None, *, max_tries=2):
        self.dismiss_calls += 1
        self.vision.seedbar = False
        self.vision.basket = False
        return True


# ================================================================ 1) 到期 3 格但实际 20 格成熟：续收到收获篮关闭
def test_gate23afix_harvest_continues_past_due_count_until_basket_closes(env, tmp_path):
    uid = _insert_user("g23afix-harvest@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 4):
        _set_plot(uid, no, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    for no in range(4, 21):
        _set_plot(uid, no, "empty")
    runner = _Runner(tmp_path, uid, responses=[("mature", None)], basket_remaining=20)
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    engine._twin_uid = uid
    rows = digital_twin.plot_twins(uid)
    blueprint = engine._blueprint_from_twin(rows, LAYOUT, NOW)
    engine._twin_harvest(runner.last_image, blueprint, [1, 2, 3], rows, NOW)

    # 首轮按 due_count=3 触摸后收获篮仍开 → 自动续收（4 格/批 + 安全补尾）直至第 20 下关闭
    harvest_batches = [b["count"] for b in runner.batches if b["harvest"]]
    assert harvest_batches == [3, 4, 4, 4, 4, 1], runner.batches
    assert runner.harvest_sent == 20 and engine.harvested == 20
    assert engine.planted == 0
    rows_after = _rows_by_no(uid)
    assert all(rows_after[no]["state"] == "empty" for no in range(1, 21))
    dirty = digital_twin.stock_dirty_state(uid)
    assert dirty["dirty"] is True and dirty["reason"] == "twin_harvest_drift"
    joined = "\n".join(runner.logs)
    assert "精准收获 20 格" in joined and "超出到期台账 17 格" in joined, runner.logs
    assert "保留台账待下轮重试" not in joined, runner.logs


# ================================================================ 2) 漂移补种抽查尾格为收获篮：不谎报 20 格
def test_gate23afix_drift_sow_spot_check_basket_harvests_and_replants(env, tmp_path):
    uid = _insert_user("g23afix-drift@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 4):
        _set_plot(uid, no, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    for no in range(4, 21):
        _set_plot(uid, no, "empty")
    grow = _crop_grow()
    # 1 号到期格实际为空地（drift 切入）→ 批量补种后作物栏提前收起 → 抽查尾格 20 号弹出收获篮
    runner = _Runner(tmp_path, uid, responses=[("empty", None), ("mature", None)],
                     harvest_after_probe=17)
    runner.clock_ref["t"] = NOW
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)

    joined = "\n".join(runner.logs)
    assert "仍弹出收获篮" in joined and "立即续收 17 次" in joined, runner.logs
    assert "拒绝谎报播种 20 格" in joined, runner.logs
    assert "漂移自愈批量补种：连续补种 20 下，实际落种 20 格" not in joined, runner.logs
    # 先补收剩余成熟格，再同轮补种新空地（不再谎报后直接休眠）
    assert runner.harvest_sent == 17 and harvested == 17
    # 漂移批量连播 20 下未采信，仅抽查确认后的正常补种写入 20 格 growing 台账
    assert [b["count"] for b in runner.batches if not b["harvest"]] == [20, 20]
    assert runner.sow_sent == 40 and planted == 20 and engine.planted == 20
    assert joined.index("仍弹出收获篮") < joined.index("精准补种 20 格"), runner.logs
    rows_after = _rows_by_no(uid)
    expected_mature = int(round(NOW)) + grow * 60
    for no in range(1, 21):
        assert rows_after[no]["state"] == "growing", (no, rows_after[no])
        assert rows_after[no]["mature_at"] == expected_mature, (no, rows_after[no])
    dirty = digital_twin.stock_dirty_state(uid)
    assert dirty["dirty"] is True and dirty["reason"] == "twin_harvest_drift"
    assert runner.observed_maturity_at is not None
    assert float(runner.observed_maturity_at) <= NOW + grow * 60 + 10


# ================================================================ 3) 抽查倒计时不一致：reconcile_plot_scan + 短退避
def test_gate23afix_drift_sow_spot_mismatch_reconciles_without_false_claim(env, tmp_path):
    uid = _insert_user("g23afix-mismatch@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 4):
        _set_plot(uid, no, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    for no in range(4, 21):
        _set_plot(uid, no, "empty")
    grow = _crop_grow()
    wrong_remaining = grow * 60 + 600
    runner = _Runner(tmp_path, uid, responses=[
        ("empty", None), ("growing", wrong_remaining)])
    runner.clock_ref["t"] = NOW
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)

    joined = "\n".join(runner.logs)
    assert "倒计时不一致" in joined and "reconcile_plot_scan" in joined, runner.logs
    assert "实际落种 20 格" not in joined, runner.logs
    assert harvested == 0 and planted == 0
    assert runner.sow_sent == 20, "仅漂移批量连播已发送，抽查不一致后不得再次补种"
    assert any("短退避 60 秒" in line and "60 分钟休眠" in line for line in runner.logs), runner.logs
    dirty = digital_twin.stock_dirty_state(uid)
    assert dirty["dirty"] is True and dirty["reason"] == "twin_drift_spot_mismatch"
    probe_row = _rows_by_no(uid)[20]
    assert probe_row["state"] == "growing"
    assert probe_row["mature_at"] == int(round(NOW + wrong_remaining))
    assert runner.observed_maturity_at is not None
    assert NOW <= float(runner.observed_maturity_at) <= NOW + 65, (
        "抽查不一致后必须短退避唤醒，绝不能休眠 60 分钟")


# ================================================================ 4) 老库 cloud_vlm_assist=True 运行时强制 False
def _seed_device_with_old_config(email: str, cfg: dict) -> tuple[int, int]:
    uid = _insert_user(email)
    stamp = db.now()
    with db.tx() as conn:
        device_id = int(conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (uid, "Mate80", "harmony", f"th-{uid}", f"sh-{uid}",
             f"u{uid}", 10990, stamp)).lastrowid)
    config_store.put(device_id, "farm", cfg, expected_revision=0, source="test")
    return uid, device_id


def test_gate23afix_old_cloud_vlm_true_is_forced_false_and_never_called(env, tmp_path, monkeypatch):
    uid, _device_id = _seed_device_with_old_config("g23afix-oldvlm@example.com", {
        "crop": "粉色筑梦花", "minutes": 30, "cloud_vlm_assist": True,
    })
    saved = config_store.get(_device_id, "farm", farm_config.DEFAULTS).value
    assert saved.get("cloud_vlm_assist") is True, "模拟老库历史字段仍保存 True"
    # 配置归一化可保留历史字段，但传给运行时的任务参数必须强制 False
    assert farm_config.runner_kwargs(farm_config.normalize(saved))["cloud_vlm_assist"] is False
    manager = runner_module.TaskManager(data_root=tmp_path / "users")
    options = manager._farm_options(uid)
    assert options["cloud_vlm_assist"] is False
    assert runner_module._cloud_vlm_assist_enabled({"cloud_vlm_assist": True}) is False

    # 蓝图 VLM 校核：老配置 True + blueprint_vlm_enabled 也 100% 不调用
    calls = {"post": 0}

    def fail_post(*args, **kwargs):
        calls["post"] += 1
        raise AssertionError("游戏业务不得调用云端 VLM")

    monkeypatch.setattr(be, "_post_vlm_json", fail_post)
    class _OldRunner:
        def live_setting(self, key, default=None):
            return True if key in ("cloud_vlm_assist", "blueprint_vlm_enabled") else default

        def _cloud_model_endpoint(self):
            return {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "Qwen4-35B-A3B"}

    blueprint = SimpleNamespace(cells=[SimpleNamespace(index=i, state="mature", group_id=i % 3)
                                       for i in range(24)])
    features = {i: {"plant_fraction": 0.4, "flower_fraction": 0.4} for i in range(24)}
    assert be._vlm_should_run(_OldRunner(), blueprint, features) is False
    assert calls["post"] == 0

    # 样本自学习兜底：game_vlm_enabled 永远 False，propose_box 0 次调用
    proposed = {"n": 0}
    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box",
                        lambda *a, **k: (proposed.__setitem__("n", proposed["n"] + 1) or (1, 1, 2, 2)))
    old_runner = _OldRunner()
    old_runner.logs = []
    assert sample_autolearn.game_vlm_enabled(old_runner) is False
    assert sample_autolearn.locate_by_vlm(
        old_runner, Image.new("RGB", (630, 1422)), "粉色筑梦花",
        log=old_runner.logs.append) is None
    ctrl_logs: list[str] = []
    assert sample_autolearn.locate_control_by_vlm(
        old_runner, Image.new("RGB", (852, 1920)), "farm", "back", log=ctrl_logs.append) is None
    assert proposed["n"] == 0
    assert any("默认不依赖云端 VLM" in line for line in old_runner.logs), old_runner.logs

    # 底板自愈入口也强制跳过云端
    monkeypatch.setattr(runner_module, "_cloud_vlm_ready", lambda: True)
    session = SimpleNamespace(logs=[], log=lambda text: session.logs.append(text))
    device = SimpleNamespace(screenshot=lambda name: Image.new("RGB", (852, 1920)))
    assert runner_module.auto_heal_board(
        session, SimpleNamespace(), device, {"cloud_vlm_assist": True}) is False
    assert any("云端视觉模型未就绪" in line for line in session.logs), session.logs
    assert calls["post"] == 0 and proposed["n"] == 0
    # 系统模型能力保留给聊天/审核模块
    for fname in ("services/chat_bot.py", "chat_guard.py"):
        text = (Path(__file__).resolve().parent.parent / fname).read_text(encoding="utf-8")
        assert "cloud_model_endpoint" in text
