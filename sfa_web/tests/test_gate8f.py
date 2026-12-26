"""Gate 8F：定位保活仅模糊定位 + 纯插件兜底 + FarmBatchConflict 锁死根治 + 种植增强（v0.2.8）。

覆盖：
  1. App KeepAlive：定位权限仅申请并校验 APPROXIMATELY_LOCATION（不再强求精确位置），
     低功耗 30 秒监听，后台定位受限用 requestPermissionOnSetting 温和引导且仍零静默吞错；
  2. App 纯插件兜底：TunnelBridge.ets / bridge.go 在 plugin metadatas 存在时忽略残留全局 auth.token；
  3. 后端：任务启动清理过期/已结束/作物不一致 pending；resume_pending 面对 15→16 地块数变化
     不抛 FarmBatchConflict 而安全清理并交回主循环；相同网格防重复收获仍保持冲突；
  4. grid_model_beta 默认开启 + 清除作物栏缓存接口/按钮；
  5. 版本 0.2.8 / 1000009 与手册 01/02 同步。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sfa_web import farm_config
from sfa_web.adapter import core
from sfa_web.adapter import runner as runner_module

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ================================================================ 1) App 定位保活仅模糊定位
def test_keepalive_requests_only_approximate_location():
    src = _text(ETS / "service" / "KeepAlive.ets")
    assert "const approximate: Permissions[] = ['ohos.permission.APPROXIMATELY_LOCATION'];" in src
    assert "requestPermissionsFromUser(context, approximate)" in src
    # 不再强求精确位置（只允许模糊定位弹窗）
    assert "'ohos.permission.LOCATION'" not in src
    assert "需要同时授予" not in src
    assert "需要授予「始终允许使用定位」后台定位权限" not in src
    # 后台定位受限时温和引导设置页，不阻断
    assert "requestPermissionOnSetting(context, ['ohos.permission.LOCATION_IN_BACKGROUND'])" in src
    assert "guideBackgroundLocationSetting" in src
    # 低功耗低频模糊定位参数，纯心跳计数，不接触坐标字段
    assert "LOCATION_INTERVAL_SECONDS: number = 30;" in src
    assert "interval: LOCATION_INTERVAL_SECONDS" in src
    assert "PowerConsumptionScenario.LOW_POWER_CONSUMPTION" in src
    assert "locationTicks += 1" in src
    assert "latitude" not in src and "longitude" not in src
    # 双独立开关、多模式 bgModes 与零静默吞错保持不变
    for token in ("keep_alive_audio", "keep_alive_location",
                  "bgModes.push(BG_MODE_AUDIO)", "bgModes.push(BG_MODE_LOCATION)",
                  "startBackgroundRunning(context, bgModes, agent)",
                  "promptAction.showToast",
                  "SettingsStore.put('keep_alive_location', false)"):
        assert token in src, f"KeepAlive.ets 缺少 {token}"


def test_harmony_manifest_still_declares_location_permissions():
    manifest = _text(ROOT / "sfa_harmony" / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for permission in ("ohos.permission.APPROXIMATELY_LOCATION",
                       "ohos.permission.LOCATION_IN_BACKGROUND"):
        assert permission in manifest, f"module.json5 缺少权限 {permission}"


# ================================================================ 2) 纯插件模式兜底
def test_tunnel_plugin_mode_ignores_stale_global_token():
    bridge = _text(ETS / "service" / "TunnelBridge.ets")
    assert "loginMetas.token.length > 0 || loginMetas.secret.length > 0" in bridge
    assert "config.token = pluginMode ? '' : safe.token;" in bridge
    go = _text(ROOT / "sfa_harmony" / "native" / "frpcbridge" / "bridge.go")
    assert 'pluginAuth := cfg.Metadatas["token"] != "" || cfg.Metadatas["secret"] != ""' in go
    assert 'if cfg.Token != "" && !pluginAuth {' in go
    test_go = _text(ROOT / "sfa_harmony" / "native" / "frpcbridge" / "bridge_test.go")
    assert "TestRenderConfigPluginModeIgnoresStaleGlobalToken" in test_go


# ================================================================ 3) grid_model_beta 默认开启
def test_grid_model_beta_default_and_wiring():
    cfg = farm_config.normalize({})
    assert cfg["grid_model_beta"] is True
    assert farm_config.runner_kwargs(cfg)["grid_model_beta"] is True
    assert farm_config.runner_kwargs(farm_config.normalize({"grid_model_beta": False}))[
        "grid_model_beta"] is False
    runner_src = _text(ROOT / "sfa_web" / "adapter" / "runner.py")
    assert 'grid_model_beta=bool(options.get("grid_model_beta", True))' in runner_src
    assert (ROOT / "sfa_web" / "assets" / "farm" / "grid_model.json").is_file()


# ================================================================ 4) pending 启动清理
def _pending_record(*, crop="黄色向日葵", started_at=None, count=15, phase="播种"):
    grid = [(row, col) for row in range(6) for col in range(4)][:count]
    return {
        "phase": phase,
        "crop": crop,
        "started_at": time.time() if started_at is None else started_at,
        "fingerprint": "a" * 64,
        "size": [1280, 2832],
        "grid": [list(p) for p in grid],
        "dispatch_finished": True,
        "receipt_count": count,
    }


def test_cleanup_stale_pending_rules(tmp_path):
    logs: list[str] = []
    data = tmp_path / "u1"
    data.mkdir()
    pending_path = data / runner_module.PENDING_FILE_NAME
    marker_path = data / runner_module.PENDING_ENDED_MARKER

    def reset(record):
        for path in (pending_path, marker_path):
            path.unlink(missing_ok=True)
        pending_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    # 同作物、窗口内、无结束标记：保留给上游保守核对
    reset(_pending_record())
    assert runner_module.cleanup_stale_pending(data, "黄色向日葵", 1, logs.append) is False
    assert pending_path.exists() and not logs

    # 来自已停止的历史任务（存在任务结束伴随标记）：清理
    marker_path.write_text("{}", encoding="utf-8")
    assert runner_module.cleanup_stale_pending(data, "黄色向日葵", 1, logs.append) is True
    assert not pending_path.exists() and not marker_path.exists()
    assert "已清理上次中断遗留的待确认批次记录" in logs[-1]
    assert "来自已停止的历史任务" in logs[-1]

    # 作物名称不一致：清理
    reset(_pending_record(crop="粉色初心蕊"))
    assert runner_module.cleanup_stale_pending(data, "黄色向日葵", 1, logs.append) is True
    assert not pending_path.exists()
    assert "作物名称不一致" in logs[-1]

    # 超过安全窗口（2 周期 / 至少 10 分钟）：清理
    reset(_pending_record(started_at=time.time() - 700))
    assert runner_module.cleanup_stale_pending(data, "黄色向日葵", 1, logs.append) is True
    assert not pending_path.exists()
    assert "超过安全窗口" in logs[-1]

    # 记录损坏：清理
    pending_path.write_text("{broken", encoding="utf-8")
    assert runner_module.cleanup_stale_pending(data, "黄色向日葵", 1, logs.append) is True
    assert not pending_path.exists()
    assert "无法解析" in logs[-1]

    # 只有孤立的结束标记而无 pending：顺手清掉标记且不报清理日志
    marker_path.write_text("{}", encoding="utf-8")
    before = len(logs)
    assert runner_module.cleanup_stale_pending(data, "黄色向日葵", 1, logs.append) is False
    assert not marker_path.exists() and len(logs) == before


def test_task_start_cleans_stale_pending_before_connect(env, tmp_path, monkeypatch):
    from sfa_web.adapter.runner import TaskManager, TaskSession

    class BrokenDevice:
        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")

        def connect(self, **kwargs):
            raise RuntimeError("模拟连接失败")

        def command(self, *args, **kwargs):
            return ""

        def close(self):
            pass

    manager = TaskManager(data_root=tmp_path / "users")
    monkeypatch.setattr(manager, "_farm_options", lambda uid: {
        "crop_name": "黄色向日葵", "minutes": 1, "grid_model_beta": True,
    })
    monkeypatch.setattr(manager, "_device_module", lambda: SimpleNamespace(Device=BrokenDevice))
    monkeypatch.setattr(manager, "_tunnel_address", lambda uid: "127.0.0.1:10099")
    session = TaskSession(user_id=901, data_dir=tmp_path / "userdata")
    session.data_dir.mkdir(parents=True, exist_ok=True)
    stale = _pending_record(started_at=time.time() - 7200)
    pending_path = session.data_dir / runner_module.PENDING_FILE_NAME
    pending_path.write_text(json.dumps(stale, ensure_ascii=False), encoding="utf-8")

    manager._run(session, {})

    assert not pending_path.exists(), "过期 pending 必须在启动阶段被清理"
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "已清理上次中断遗留的待确认批次记录" in logs
    assert "模拟连接失败" in logs


# ================================================================ 5) resume_pending 15→16 不锁死
def _make_pending_runner(tmp_path, *, grid_count=16, state="empty", result_holder=None,
                         logs=None):
    farm = core.load("farm")
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.log = (logs if logs is not None else []).append
    runner.crop_name = "黄色向日葵"
    runner.minutes = 1
    runner.verify_pending_after_reconnect = False
    runner.pending_phase = "播种"
    runner.last_image = object()
    runner.stop = threading.Event()
    runner.vision = SimpleNamespace(
        grid=[(row, col) for row in range(6) for col in range(4)][:grid_count],
        seedbar_positions=None,
    )
    runner.daily_grid_identity = lambda: {
        "fingerprint": "a" * 64, "size": [1280, 2832],
    }
    holder = result_holder if result_holder is not None else {"state": state}
    runner.inspect_batch_samples = (
        lambda image, first_probe=None: (holder["state"], image, holder.get("basket")))
    runner.clear_pending = lambda: farm.FarmRunner.clear_pending(runner)
    return farm, runner


def test_resume_pending_grid_growth_empty_clears_without_conflict(tmp_path):
    logs: list[str] = []
    farm, runner = _make_pending_runner(tmp_path, grid_count=16, state="empty", logs=logs)
    pending = _pending_record(count=15, phase="播种")
    (tmp_path / "farm_pending.json").write_text(
        json.dumps(pending, ensure_ascii=False), encoding="utf-8")

    state, _image, _basket = runner.resume_pending("frame", pending)

    assert state == "empty"
    assert not (tmp_path / "farm_pending.json").exists(), "过期 pending 必须被清理"
    text = "\n".join(logs)
    assert "地块数已变化（记录 15 块，当前 16 块）" in text
    assert "不重放旧批次" in text
    assert "已清理过期记录" in text


def test_resume_pending_grid_growth_mature_harvest_continues(tmp_path):
    logs: list[str] = []
    farm, runner = _make_pending_runner(tmp_path, grid_count=16, state="mature", logs=logs)
    pending = _pending_record(count=15, phase="收获")
    (tmp_path / "farm_pending.json").write_text(
        json.dumps(pending, ensure_ascii=False), encoding="utf-8")

    state, _image, _basket = runner.resume_pending("frame", pending)

    assert state == "mature"
    assert not (tmp_path / "farm_pending.json").exists()
    assert "不重放旧批次" in "\n".join(logs)


def test_resume_pending_same_grid_mature_still_conflicts(tmp_path):
    logs: list[str] = []
    farm, runner = _make_pending_runner(tmp_path, grid_count=15, state="mature", logs=logs)
    pending = _pending_record(count=15, phase="收获")
    (tmp_path / "farm_pending.json").write_text(
        json.dumps(pending, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(farm.FarmBatchConflict):
        runner.resume_pending("frame", pending)
    assert (tmp_path / "farm_pending.json").exists(), "同一网格冲突必须保留待确认记录"


def test_recenter_grid_change_clears_pending_instead_of_conflict(env, tmp_path):
    from sfa_web.services import sample_registry

    # Gate 20G：默认引擎已切为 blueprint，本用例验证经典引擎的 pending 清理逻辑
    sample_registry.update_policy({"farm_engine_mode": "legacy"})
    farm = core.load("farm")
    logs: list[str] = []
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = tmp_path
    runner.log = logs.append
    runner.crop_name = "黄色向日葵"
    runner.minutes = 1
    runner.last_image = object()
    runner.seed_template = object()
    runner.verify_pending_after_reconnect = False
    runner.pending_phase = "播种"
    runner.vision = SimpleNamespace(
        grid=[(row, col) for row in range(6) for col in range(4)][:16],
        seedbar_positions=None,
    )
    pending = _pending_record(count=15, phase="播种")
    (tmp_path / "farm_pending.json").write_text(
        json.dumps(pending, ensure_ascii=False), encoding="utf-8")

    class StopAfterClear(Exception):
        pass

    def fail_prepare():
        raise farm.GardenCalibrationRequired("视角变化")

    def fake_recenter(_image):
        runner._pending_batch_recenter_grid = [tuple(p) for p in pending["grid"]]
        return "reset-frame"

    runner.prepare_garden = fail_prepare
    runner.recenter_pending_batch = fake_recenter
    runner.detect_daily_grid = lambda image: image
    runner.device_seed_path = lambda: None
    runner.inspect_plot = lambda image, label: (_ for _ in ()).throw(StopAfterClear())

    with pytest.raises(StopAfterClear):
        runner._run_cycle()

    assert not (tmp_path / "farm_pending.json").exists()
    text = "\n".join(logs)
    assert "复位后的网格编号与待确认批次不一致" in text
    assert "已清理过期待确认记录" in text


# ================================================================ 6) 清除作物栏缓存
def test_seedbar_clear_endpoint_and_ui(client, helpers, monkeypatch):
    from sfa_web.routes import recognition as recognition_route

    response, _ = helpers.register(client, "g8f-seedbar@example.com")
    assert response.status_code in (302, 303)
    from sfa_web import db as _db

    _db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("g8f-seedbar@example.com",))

    class FakePositions:
        def __init__(self):
            self.calls: list[str] = []

        def clear_runtime_tray(self):
            self.calls.append("clear")
            return True

    class FakeDevice:
        def __init__(self):
            self.positions = FakePositions()
            self.closed = False

        def page_positions(self, page):
            assert page == "farm_seedbar"
            return self.positions

        def close(self):
            self.closed = True

    fake = FakeDevice()
    monkeypatch.setattr(recognition_route, "_open_device", lambda uid_, row: fake)
    payload = client.post("/api/v1/recognition/seedbar/clear").json()
    assert payload["ok"] is True
    assert payload["removed"] is True
    assert "已清除作物栏自动定位缓存" in payload["msg"]
    assert fake.positions.calls == ["clear"]
    assert fake.closed is True

    # 无缓存可清：仍然 200，返回 removed=False 与可读提示
    fake2 = FakeDevice()
    fake2.positions.clear_runtime_tray = lambda: False
    monkeypatch.setattr(recognition_route, "_open_device", lambda uid_, row: fake2)
    payload2 = client.post("/api/v1/recognition/seedbar/clear").json()
    assert payload2["ok"] is True and payload2["removed"] is False
    assert "没有可清除" in payload2["msg"]

    page = _text(ROOT / "sfa_web" / "templates" / "_settings_samples.html")
    assert 'id="btnSampleClearTray"' in page and "清除作物栏缓存" in page
    script = _text(ROOT / "sfa_web" / "static" / "samples.js")
    assert "/api/v1/recognition/seedbar/clear" in script
    assert "btnSampleClearTray" in script


def test_page_positions_clear_runtime_tray_keeps_confirmed_keys(tmp_path):
    positions_module = core.load("page_positions")
    positions = positions_module.PagePositions(
        tmp_path, "127.0.0.1:10002", (1280, 2832), "farm_seedbar")
    positions.save(tray=[1, 2, 3, 4], runtime_tray=[5, 6, 7, 8])
    assert positions.clear_runtime_tray() is True
    reloaded = positions_module.PagePositions(
        tmp_path, "127.0.0.1:10002", (1280, 2832), "farm_seedbar")
    assert reloaded.box("runtime_tray") is None
    assert reloaded.box("tray") == (1, 2, 3, 4)
    assert reloaded.clear_runtime_tray() is False


# ================================================================ 7) 版本与手册
def test_version_0_2_8_and_manuals_synced():
    app = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    assert '"versionCode": 1000027' in app
    assert '"versionName": "0.2.26"' in app
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 8F", "APPROXIMATELY_LOCATION", "仅模糊定位", "无需开启精确位置",
                  "requestPermissionOnSetting", "纯插件模式", "auth.token"):
        assert token in doc1, f"手册 01 缺少 {token}"
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 8F", "grid_model_beta", "farm_pending", "不重放旧批次",
                  "清除作物栏缓存", "FarmBatchConflict"):
        assert token in doc2, f"手册 02 缺少 {token}"
