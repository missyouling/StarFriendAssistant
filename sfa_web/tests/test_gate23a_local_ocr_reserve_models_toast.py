"""Gate 23A：RapidOCR 本地 OCR 主引擎 + 置信度门控 + 保底接管修复 + 模型配置弹窗 + 胶囊 Toast。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from sfa_web import config, db, security, system_settings
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.farm_core import garden_orders as go
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin, ocr_engine, planting_policy, sample_autolearn
from sfa_web.services import game_profile as gp

WEB = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 30, 14, 0, tzinfo=timezone(timedelta(hours=8)))


def _insert_user(email: str, *, role: str = "user") -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    if row:
        return int(row["id"])
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, role, email.split("@")[0], version, stamp, stamp, stamp)))


def _client_as(app, uid: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return client


def _plots(count: int = 20) -> list[dict]:
    return [{"plot_no": no, "is_unlocked": no <= count, "state": "empty", "crop_code": ""}
            for no in range(1, 25)]


def _crop(code: str, name: str, minutes: int, *, stock: int = 0, reserve: int = 0,
          action: str = "auto", unlocked: bool = True) -> dict:
    return {
        "crop_code": code, "name": name, "grow_minutes": minutes, "is_unlocked": unlocked,
        "stock_qty": stock, "reserve_min_qty": reserve, "reserve_action": action,
        "current_tier": 1, "harvested_qty": 0,
        "stage_tiers": [{"tier": 1, "need_qty": 10, "exp": 5}],
    }


def _font(size: int):
    for candidate in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    return None


class _DetailedDevice:
    """支持 recognize_detailed 的假设备（模拟 RapidOCR 返回文本与置信度）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def recognize_detailed(self, image, name, language="eng", psm="6", whitelist=None, *,
                           tsv=False, single_line=False, timeout=30):
        self.calls.append({"name": name, "single_line": single_line, "lang": language})
        item = self.responses[min(len(self.calls) - 1, len(self.responses) - 1)]
        if callable(item):
            item = item(name)
        if isinstance(item, str):
            return {"text": item, "confidence": 1.0, "engine": "rapidocr", "lines": []}
        return {"text": item[0], "confidence": item[1], "engine": "rapidocr", "lines": []}


# ================================================================ 1) 依赖与引擎接入
def test_gate23a_requirements_dockerfile_and_device_wiring():
    req = (WEB / "requirements.txt").read_text(encoding="utf-8")
    assert "rapidocr-onnxruntime==1.4.4" in req
    req_pkgs = "\n".join(line for line in req.splitlines() if not line.strip().startswith("#"))
    assert "paddlepaddle" not in req_pkgs.lower() and "paddleocr" not in req_pkgs.lower()
    docker = (WEB / "Dockerfile").read_text(encoding="utf-8")
    assert "rapidocr-onnxruntime==1.4.4" in docker and "--no-deps" in docker
    assert "onnxruntime==" in docker
    device_src = (WEB / "adapter" / "device.py").read_text(encoding="utf-8")
    assert "def recognize_detailed(" in device_src
    assert "ocr_engine.recognize_detailed(" in device_src
    assert "def recognize(" in device_src and "self.recognize_detailed(" in device_src
    # tesseract 未安装不再阻断 Device 初始化（find_ocr 不再 raise）
    from sfa_web.adapter import device as device_mod

    find_src = device_src[device_src.index("def find_ocr("):device_src.index("class Device:")]
    assert "raise DeviceNotReady" not in find_src
    assert isinstance(device_mod.find_ocr("/definitely/missing/tesseract"), str)
    farm_src = (WEB / "farm_core" / "friend_harvest.py").read_text(encoding="utf-8")
    assert "ocr_engine.recognize_for_device(" in farm_src
    assert "ocr_engine.read_numeric(" in (WEB / "farm_core" / "garden_orders.py").read_text(encoding="utf-8")
    assert "ocr_engine.read_numeric(" in (WEB / "services" / "backpack_inventory.py").read_text(encoding="utf-8")


def test_gate23a_rapidocr_engine_live_measurement():
    if not ocr_engine.rapidocr_installed():
        pytest.skip("rapidocr-onnxruntime 未安装")
    font = _font(64)
    if font is None:
        pytest.skip("缺少可绘制数字的字体")
    img = Image.new("RGB", (360, 140), (255, 255, 255))
    ImageDraw.Draw(img).text((40, 30), "867", fill=(0, 0, 0), font=font)
    quota = Image.new("RGB", (420, 110), (30, 30, 30))
    ImageDraw.Draw(quota).text((30, 20), "120/200", fill=(255, 255, 255), font=font)
    started = time.perf_counter()
    first = ocr_engine.recognize_detailed(img, name="gate23a_867", single_line=True)
    elapsed = (time.perf_counter() - started) * 1000.0
    assert first["engine"] == ocr_engine.OCR_ENGINE_RAPID
    assert "867" in first["text"] and first["confidence"] >= 0.85, first
    second = ocr_engine.recognize_detailed(quota, name="gate23a_quota", single_line=True)
    assert "120/200" in second["text"] and second["confidence"] >= 0.85, second
    assert elapsed < 5000.0, f"RapidOCR 单行推理耗时异常：{elapsed:.0f}ms"
    status = ocr_engine.engine_status()
    assert status["active"] == ocr_engine.OCR_ENGINE_RAPID
    assert status["rapidocr_version"] == "1.4.4"
    assert status["rapidocr_loaded"] is True and status["rapidocr_ok"] is True
    assert status["calls"] >= 2 and status["avg_ms"] > 0
    # 整帧检测路径（tsv 兼容输出）也能识别同一数字
    full = ocr_engine.recognize_detailed(img, name="gate23a_full", tsv=True)
    assert full["engine"] == ocr_engine.OCR_ENGINE_RAPID
    lines = bp._parse_ocr_tsv_lines(full["text"])
    assert any("867" in line["text"] for line in lines), full["text"][:200]


def test_gate23a_engine_status_preference_and_health(monkeypatch):
    monkeypatch.setenv("SFA_OCR_ENGINE", "tesseract")
    assert ocr_engine.engine_preference() == "tesseract"
    status = ocr_engine.engine_status()
    assert status["active"] == ocr_engine.OCR_ENGINE_TESSERACT
    assert status["rapidocr_available"] is False
    info = ocr_engine.health_info()
    assert set(info) == {"ok", "version", "preference", "active"}
    assert info["preference"] == "tesseract"
    monkeypatch.setenv("SFA_OCR_ENGINE", "auto")
    assert ocr_engine.engine_preference() == "auto"


def test_gate23a_tsv_synthesis_and_result_parsing():
    lines = [
        {"text": "好友数量(296/500)", "confidence": 0.973, "box": [10, 20, 210, 52]},
        {"text": "修剪次数 154/200", "confidence": 0.91, "box": [12, 60, 180, 90]},
    ]
    tsv = ocr_engine._vs_tsv(lines, 630, 1422)
    parsed = sample_autolearn._parse_tsv(tsv)
    assert [item["text"] for item in parsed] == ["好友数量(296/500)", "修剪次数 154/200"]
    assert parsed[0]["box"] == [10, 20, 210, 52]
    parsed_bp = bp._parse_ocr_tsv_lines(tsv)
    assert len(parsed_bp) == 2 and parsed_bp[0]["text"] == "好友数量(296/500)"
    # RapidOCR 两种返回形态：[[box, text, score]] 与单行 [[text, score]]
    det = ocr_engine._parse_boxes([[[[1, 2], [50, 2], [50, 20], [1, 20]], " 867 ", 0.99]])
    assert det == [{"text": "867", "confidence": 0.99, "box": [1, 2, 50, 20]}]
    rec = ocr_engine._parse_boxes([["120/200", 0.95]])
    assert rec == [{"text": "120/200", "confidence": 0.95, "box": None}]


# ================================================================ 2) 置信度门控 / 兜底
def test_gate23a_numeric_confidence_threshold_and_skip():
    low = _DetailedDevice([("5", 0.62)])
    res = ocr_engine.read_numeric(low, Image.new("RGB", (10, 10)), "t")
    assert res["accepted"] is False and res["reason"] == "low_confidence"
    assert res["confidence"] == 0.62 and res["text"] == "5"
    high = _DetailedDevice([("867", 0.86)])
    res2 = ocr_engine.read_numeric(high, Image.new("RGB", (10, 10)), "t")
    assert res2["accepted"] is True and res2["text"] == "867"

    # 旧假设备只有 recognize（无置信度）→ 沿用历史行为（置信度 1.0）
    legacy = SimpleNamespace(recognize=lambda image, name, language="eng", psm="7",
                             whitelist=None: "154/200")
    res3 = ocr_engine.read_numeric(legacy, Image.new("RGB", (10, 10)), "t")
    assert res3["accepted"] is True and res3["text"] == "154/200"


def test_gate23a_tesseract_fallback_when_rapidocr_unavailable(monkeypatch):
    called = {}

    def fake_tess(image, *, name, lang, psm, whitelist, tsv, ocr_bin, data_dir=None,
                  env=None, timeout=30.0):
        called["name"] = name
        return "120/200"

    monkeypatch.setattr(ocr_engine, "engine_preference", lambda: "tesseract")
    monkeypatch.setattr(ocr_engine, "_run_tesseract", fake_tess)
    out = ocr_engine.recognize_detailed(Image.new("RGB", (20, 10)), name="fallback_case")
    assert out["engine"] == ocr_engine.OCR_ENGINE_TESSERACT
    assert out["text"] == "120/200" and out["confidence"] == 1.0
    assert called["name"] == "fallback_case"

    # RapidOCR 推理异常 → 自动降级 tesseract 并记录 fallback_reason
    monkeypatch.setattr(ocr_engine, "engine_preference", lambda: "auto")
    monkeypatch.setattr(ocr_engine, "rapidocr_installed", lambda: True)
    monkeypatch.setattr(ocr_engine, "_state", {"loaded": True, "ok": True, "error": "",
                                               "init_ms": 0.0, "calls": 0, "total_ms": 0.0,
                                               "last_error": "", "last_elapsed_ms": 0.0})

    def boom(*args, **kwargs):
        raise RuntimeError("onnx boom")

    monkeypatch.setattr(ocr_engine, "_run_rapidocr", boom)
    out2 = ocr_engine.recognize_detailed(Image.new("RGB", (20, 10)), name="fallback_case2")
    assert out2["engine"] == ocr_engine.OCR_ENGINE_TESSERACT
    assert "onnx boom" in out2["fallback_reason"]

    # 既无 RapidOCR 又无 tesseract → 明确报错，不静默返回错误数字
    def no_engine(*args, **kwargs):
        raise RuntimeError("OCR 引擎不可用：未安装 RapidOCR 且未找到 tesseract")

    monkeypatch.setattr(ocr_engine, "engine_preference", lambda: "tesseract")
    monkeypatch.setattr(ocr_engine, "_run_tesseract", no_engine)
    with pytest.raises(RuntimeError, match="OCR 引擎不可用"):
        ocr_engine.recognize_detailed(Image.new("RGB", (20, 10)), name="none_case")


def test_gate23a_backpack_low_confidence_wide_retry_and_anti_truncation():
    frame = Image.new("RGB", (630, 1422), (255, 255, 255))
    # 标准 ROI 四变体均低置信 "5"（模拟 867 被截断），扩宽 ROI 回读 "867" 高置信 → 采信 867
    seq = [("5", 0.55), ("5", 0.6), ("5", 0.58), ("5", 0.57)] + [("867", 0.97)] * 4
    dev = _DetailedDevice(seq)
    runner = SimpleNamespace(device=dev)
    cell = bp._read_stock_cell(runner, frame, 0, 0)
    assert cell["accepted"] is True and cell["value"] == 867
    assert cell["wide_retry"] is True and cell["confidence"] >= 0.85
    assert all(call["single_line"] is True for call in dev.calls)

    # 全部低置信 → 拒绝写回（value=None），不得把截断的 "5" 当成库存
    dev2 = _DetailedDevice([("5", 0.4)])
    cell2 = bp._read_stock_cell(SimpleNamespace(device=dev2), frame, 0, 0)
    assert cell2["accepted"] is False and cell2["value"] is None
    assert cell2["reason"] == "low_confidence"
    # 暴跌保护：867 → 5 判为疑似截断
    assert bp.is_stock_plunge(867, 5) is True
    assert bp.is_stock_plunge(5, 5) is False
    src = (WEB / "services" / "backpack_inventory.py").read_text(encoding="utf-8")
    assert "ocr_engine.DEFAULT_MIN_CONFIDENCE" in src and "扩宽 ROI 复读" in src


def test_gate23a_game_profile_low_confidence_numeric_field_skipped():
    runner = SimpleNamespace(device=_DetailedDevice([("1002", 0.5)]))
    crop = Image.new("RGB", (80, 24), (255, 255, 255))
    assert gp._extract(runner, crop, "energy", [("raw", crop)], gp.parse_int_text,
                       min_confidence=0.85) is None
    ok_runner = SimpleNamespace(device=_DetailedDevice([("1002", 0.96)]))
    assert gp._extract(ok_runner, crop, "energy", [("raw", crop)], gp.parse_int_text,
                       min_confidence=0.85) == 1002
    # 旧假设备（仅 recognize）仍可解析
    legacy = SimpleNamespace(device=SimpleNamespace(
        recognize=lambda image, name, language="eng", psm="7", whitelist=None: "1002"))
    assert gp._extract(legacy, crop, "energy", [("raw", crop)], gp.parse_int_text,
                       min_confidence=0.85) == 1002
    src = (WEB / "services" / "game_profile.py").read_text(encoding="utf-8")
    assert src.count("min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE") >= 7


def test_gate23a_garden_order_timer_confidence_gate():
    orders = go.GardenOrders.__new__(go.GardenOrders)
    logs: list[str] = []
    orders.runner = SimpleNamespace(device=_DetailedDevice([("00:12:34", 0.42)]),
                                    log=logs.append, owner_user_id=None)
    orders.vision = None
    crop = np.zeros((44, 200, 3), dtype=np.uint8)
    with pytest.raises(go.OrderViewUnavailable) as exc:
        orders.read_timer(crop)
    assert "0.42" in str(exc.value) and "0.85" in str(exc.value)
    good = go.GardenOrders.__new__(go.GardenOrders)
    good.runner = SimpleNamespace(device=_DetailedDevice([("01:02:03", 0.95)]),
                                  log=logs.append, owner_user_id=None)
    good.vision = None
    assert good.read_timer(crop) == 3723

    # 槽位倒计时：首次低置信不采信 → Otsu 兜底二次高置信 → 采信并返回
    slot = go.GardenOrders.__new__(go.GardenOrders)
    slot.runner = SimpleNamespace(
        device=_DetailedDevice([("00:10:00", 0.4), ("00:10:00", 0.97)]),
        log=logs.append, owner_user_id=None)
    slot.vision = None
    frame = np.zeros((2832, 1280, 3), dtype=np.uint8)
    seconds, text = slot.read_slot_timer(frame, [520, 852, 720, 896])
    assert (seconds, text) == (600, "00:10:00")

    bad_logs: list[str] = []
    bad = go.GardenOrders.__new__(go.GardenOrders)
    bad.runner = SimpleNamespace(device=_DetailedDevice([("00:10:00", 0.3), ("00:10:00", 0.4)]),
                                 log=bad_logs.append, owner_user_id=None)
    bad.vision = None
    with pytest.raises(go.OrderViewUnavailable):
        bad.read_slot_timer(frame, [520, 852, 720, 896])
    assert any("置信度 0.30" in line for line in bad_logs), bad_logs


def test_gate23a_friend_harvest_conf_low_confidence_widens_roi():
    frame = np.full((1422, 630, 3), 240, dtype=np.uint8)

    def route(name):
        if name.endswith("_wide") or name.endswith("wide"):
            return ("154/200", 0.96)
        if name == "friend_total_wide":
            return ("好友数量(296/500)", 0.97)
        return ("154/200", 0.5)

    dev = _DetailedDevice([route])
    engine = SimpleNamespace(runner=SimpleNamespace(device=dev))
    h = fh.FriendHarvester(engine, engine.runner, 1, config={"enabled": True})
    assert h._read_prune_quota(frame) == (154, 200)

    dev2 = _DetailedDevice([lambda name: (("好友数量(296/500)", 0.97) if name.endswith("wide")
                                         else ("296", 0.4))])
    engine2 = SimpleNamespace(runner=SimpleNamespace(device=dev2))
    h2 = fh.FriendHarvester(engine2, engine2.runner, 1, config={"enabled": True})
    assert h2._read_friend_total(frame) == 296
    assert all(call["single_line"] is True for call in dev.calls + dev2.calls)


# ================================================================ 3) 游戏业务默认不依赖云端 VLM
def test_gate23a_game_modules_do_not_depend_on_cloud_vlm(env, monkeypatch):
    from sfa_web import farm_config
    from sfa_web.adapter import runner as runner_mod

    assert farm_config.DEFAULTS["cloud_vlm_assist"] is False
    assert farm_config.runner_kwargs(farm_config.normalize({}))["cloud_vlm_assist"] is False
    assert runner_mod._cloud_vlm_assist_enabled({}) is False
    assert runner_mod._cloud_vlm_assist_enabled(None) is False
    # Gate 23A-fix：老库显式 True 也在运行时强制关闭
    assert runner_mod._cloud_vlm_assist_enabled({"cloud_vlm_assist": True}) is False
    assert farm_config.runner_kwargs(
        farm_config.normalize({"cloud_vlm_assist": True}))["cloud_vlm_assist"] is False

    class _FakeRunner:
        def live_setting(self, key, default=None):
            return default

        def _cloud_model_endpoint(self):
            return {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m"}

    blueprint = SimpleNamespace(cells=[])
    assert be._vlm_should_run(_FakeRunner(), blueprint, {}) is False
    assert be.BLUEPRINT_VLM_ENABLED is False
    src = (WEB / "farm_core" / "blueprint_engine.py").read_text(encoding="utf-8")
    gate = src[src.index("def _vlm_should_run"):]
    gate = gate[:gate.index("\n\ndef ")] if "\n\ndef " in gate else gate
    assert "return False" in gate
    assert "_post_vlm_json" not in gate and "_cloud_model_endpoint" not in gate

    # 样本自学习 VLM 兜底：默认关闭；无 live_setting 的旧替身也按关闭处理
    runner = _FakeRunner()
    logs: list[str] = []
    assert sample_autolearn.game_vlm_enabled(runner) is False
    assert sample_autolearn.locate_by_vlm(
        SimpleNamespace(_cloud_model_endpoint=lambda: {"base_url": "https://x", "api_key": "k",
                                                      "model": "m"}),
        Image.new("RGB", (10, 10)), "x", log=logs.append) is None
    assert any("默认不依赖云端 VLM" in line for line in logs), logs
    # Gate 23A-fix：显式开启（老库 cloud_vlm_assist=True）也强制关闭，仍不可走 VLM
    class _OnRunner(_FakeRunner):
        def live_setting(self, key, default=None):
            return True if key == "cloud_vlm_assist" else default
    assert sample_autolearn.game_vlm_enabled(_OnRunner()) is False
    assert sample_autolearn.locate_by_vlm(
        _OnRunner(), Image.new("RGB", (10, 10)), "x", log=logs.append) is None

    # 系统模型配置仍服务聊天机器人与敏感词/图片审核（未配置时优雅返回）
    assert system_settings.cloud_model_endpoint() is None
    for fname in ("services/chat_bot.py", "chat_guard.py", "anomaly.py"):
        text = (WEB / fname).read_text(encoding="utf-8")
        assert "cloud_vlm" in text and "cloud_model_endpoint" in text
    system_settings.update({
        "vlm_enabled": True, "vlm_provider": "deepseek",
        "vlm_base_url": "https://api.deepseek.com/v1", "vlm_model": "deepseek-chat",
        "vlm_api_key": "sk-model",
    })
    endpoint = system_settings.cloud_model_endpoint()
    assert endpoint and endpoint["model"] == "deepseek-chat" and endpoint["provider"] == "deepseek"
    # 即使管理员配置了模型，游戏业务门控仍默认关闭
    assert runner_mod._cloud_vlm_assist_enabled({}) is False


# ================================================================ 4) 保底接管修复与跳过日志
def _low_stock_user(email: str) -> int:
    uid = _insert_user(email)
    digital_twin.ensure_plots(uid)
    planting_policy.update_policy(uid, {
        "mode": "fast_leveling", "low_stock_action": "plant_first"})
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C05", "stock_qty": 5, "reserve_min_qty": 100,
        "reserve_action": "auto"})
    return uid


def test_gate23a_reserve_auto_takeover_even_when_friend_collect_available(env):
    from sfa_web.services import friend_collect

    uid = _low_stock_user("g23a-reserve@example.com")
    # 生产场景：好友采集 enabled=1 且今日剩余配额 > 0（探测 available=True）
    friend_collect.update_config(uid, {"enabled": True})
    probe = friend_collect.probe_for_user(uid)
    assert probe["available"] is True and probe["remaining"] > 0
    probe = {"available": True, "remaining": 164, "targets": ["C05"]}
    policy = planting_policy.get_policy(uid)
    plant, friend, actions = ps.effective_reserve_actions(
        policy, ps.low_stock_targets(planting_policy.crop_strategy_catalog()), probe=probe)
    assert [item["crop_code"] for item in plant] == ["C05"]
    assert friend == [] and actions == {"C05": "plant"}

    decision = planting_policy.decision_for_cycle(uid, "C01", plots=_plots(20), now=NOW)
    assert decision.mode == "single_crop"
    assert set(decision.plot_crop_plan.values()) == {"C05"}
    assert decision.reserve_counts == {"C05": 20}
    assert "低库存保底补种" in decision.summary_text
    override = planting_policy.get_policy(uid)["reserve_override"]
    assert override["active"] is True and override["crop_code"] == "C05"


def test_gate23a_reserve_skip_reason_and_blueprint_log(env):
    # 显式仅好友采集 → 跳过接管并给出原因
    crops = [_crop("C05", "粉色筑梦花", 30, stock=5, reserve=100, action="friend_harvest"),
             _crop("C01", "黄色向日葵", 1)]
    decision = ps.select_plot_crop_plan({"mode": "fast_leveling", "low_stock_action": "plant_first"},
                                        crops, _plots(3), "C01", NOW)
    assert decision.reserve_counts == {}
    reason = ps.reserve_skip_reason(decision)
    assert reason.startswith("保底方式为仅好友采集") and "粉色筑梦花" in reason
    assert "5/100" in reason
    assert [item["crop_code"] for item in decision.friend_harvest_targets] == ["C05"]

    # 有保底补种目标但无空地 → 原因「当前没有可补种的空地」
    crops2 = [_crop("C05", "粉色筑梦花", 30, stock=5, reserve=100, action="auto"),
              _crop("C01", "黄色向日葵", 1)]
    plots_full = [{"plot_no": no, "is_unlocked": True, "state": "growing", "crop_code": "C01"}
                  for no in range(1, 4)]
    d2 = ps.select_plot_crop_plan({"mode": "fast_leveling", "low_stock_action": "plant_first"},
                                  crops2, plots_full, "C01", NOW)
    assert d2.reserve_counts == {}
    assert ps.reserve_skip_reason(d2).startswith("当前没有可补种的空地")

    # 蓝图引擎在每个规划周期输出单行 [保底] 跳过接管：<原因>
    uid = _insert_user("g23a-reserve-log@example.com")
    digital_twin.ensure_plots(uid)
    planting_policy.update_policy(uid, {"mode": "fast_leveling", "low_stock_action": "plant_first"})
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C05", "stock_qty": 5, "reserve_min_qty": 100,
        "reserve_action": "friend_harvest"})
    engine = be.BlueprintEngine.__new__(be.BlueprintEngine)
    logs: list[str] = []
    engine._twin_uid = uid
    engine._twin_last_image = None
    engine._strategy_plan = {}
    engine._strategy_decision = None
    engine.runner = SimpleNamespace()
    engine._say = logs.append
    engine._default_twin_crop_code = lambda: "C01"
    engine._plan_strategy_for_rows([], time.time(), allow_backpack_recheck=False)
    assert any(line.startswith("[保底] 跳过接管：保底方式为仅好友采集") for line in logs), logs
    assert sum(1 for line in logs if line.startswith("[保底] 跳过接管：")) == 1


# ================================================================ 5) 模型配置默认空值 / 供应商 / 主备互换 / 清空
def test_gate23a_model_config_defaults_empty_and_provider_catalog(client, env):
    admin_id = _insert_user("g23a-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    body = admin.get("/api/v1/admin/settings").json()
    s = body["settings"]
    assert s["vlm_enabled"] is False
    assert s["vlm_provider"] == "" and s["vlm_base_url"] == "" and s["vlm_model"] == ""
    assert s["vlm_has_api_key"] is False
    assert s["vision_fallback_provider"] == "" and s["vision_fallback_base_url"] == ""
    assert s["vision_fallback_model"] == "" and s["vision_fallback_has_api_key"] is False
    providers = body["model_providers"]
    labels = {item["key"]: item["label"] for item in providers}
    assert labels == {
        "zhipu": "智谱开放平台（BigModel）",
        "deepseek": "深度求索（DeepSeek）",
        "moonshot": "Kimi 中国版（Moonshot）",
        "dashscope": "阿里云百炼（通义千问）",
        "volcengine": "火山方舟（豆包）",
        "minimax": "MiniMax 中国版",
        "hunyuan": "腾讯云 TokenHub / 混元",
        "siliconflow": "硅基流动（SiliconFlow）",
        "custom": "自定义（OpenAI 兼容）",
    }
    custom = next(item for item in providers if item["key"] == "custom")
    assert custom["group"] == "other" and custom["base_url"] == ""
    for item in providers:
        if item["key"] != "custom":
            assert item["base_url"].startswith("https://") and item["docs_url"].startswith("https://")
    # 模型配置默认空：不配置任何模型时端点解析为 None，不报错
    assert system_settings.cloud_model_endpoint() is None
    assert system_settings.vision_fallback_endpoint() is None


def test_gate23a_model_modal_html_static_contract():
    html = (WEB / "templates" / "settings.html").read_text(encoding="utf-8")
    js = (WEB / "static" / "settings.js").read_text(encoding="utf-8")
    modal = html[html.index('id="vlmModal"'):html.index('id="maintStartModal"')]
    # 默认无任何模型 / URL 预填
    for forbidden in ("glm-4v-flash", "gpt-4o-mini", "api.openai.com", "api.deepseek.com",
                      "data-vlm-preset", "vlmPrimaryPart", "vlmFallbackPart",
                      'id="a-vlm-base"', 'id="a-vlm-model"', 'id="a-vlm-key"'):
        assert forbidden not in html, f"设置页不应再包含默认模型/旧字段：{forbidden}"
    for tag in ('id="vlmBaseUrl"', 'id="vlmModelInput"', 'id="vlmApiKey"'):
        seg = modal[modal.index(tag):]
        seg = seg[:seg.index(">")]
        assert "value=" not in seg, f"{tag} 不得预填 value"
    for marker in ('id="vlmProviderSearch"', 'id="vlmProviderArrow"', 'id="vlmProviderMeta"',
                   'id="vlmProviderDocs"', 'id="vlmKeyEye"', 'id="vlmTestBtn"',
                   'id="vlmModelCombo"', 'id="vlmModelArrow"', 'id="vlmRefreshModels"',
                   'id="vlmTimeout"', 'id="vlmBaseRequired"', 'id="vlmTestResult"',
                   'id="btn-vlm-swap"', 'data-vlm-clear="primary"', 'data-vlm-clear="fallback"'):
        assert marker in modal or marker in html, f"缺少模型弹窗控件 {marker}"
    assert "查看文档 ↗" in modal
    assert 'class="vlm-eye-open"' in modal and 'class="vlm-eye-off"' in modal
    assert modal.count('id="vlmKeyEye"') == 1
    # 供应商下拉 / 模型下拉均为浮层挂 body 且不再用 mousedown preventDefault 阻断滚动条拖拽
    assert "document.body.appendChild(el)" in js
    assert "常用国内供应商" in js and "其他" in js and "手输模型 ID" in js
    assert "combo-search-row" in js and "vlmModelSearch" in js
    assert "el.addEventListener('mousedown'" not in js
    # 旧 Bug：任何 scroll 事件都关闭下拉（连滚动面板自身也关闭）→ 已移除
    assert "window.addEventListener('scroll', function () { if (comboState.open)" not in js
    assert "onViewportChange" in js
    for token in ("setKeyEye", "testModalConnection", "/api/v1/admin/settings/vision/swap",
                  "/api/v1/admin/settings/vision/clear", "selectProvider", "fetchModalModels",
                  "patch[prefix + 'enabled'] = true", "已保存 "):
        assert token in js, f"settings.js 缺少 {token}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    gate_css = css[css.index("Gate 23A · 模型配置弹窗重构"):]
    combo = gate_css[gate_css.index(".combo-list {"):]
    combo = combo[:combo.index("}")]
    assert "max-height: 240px" in combo and "overflow-y: auto" in combo
    assert "overscroll-behavior: contain" in combo
    assert ".combo-search-row" in gate_css and "position: sticky" in gate_css
    focus = gate_css[gate_css.index(".vlm-config-body .picker-input:focus"):]
    focus = focus[:focus.index("}")]
    assert "outline: none !important" in focus and "border: 1px solid var(--accent) !important" in focus
    assert "box-shadow: none !important" in focus


def test_gate23a_model_save_swap_clear_api(client, env, monkeypatch):
    admin_id = _insert_user("g23a-swap-admin@example.com", role="admin")
    user_id = _insert_user("g23a-swap-user@example.com")
    admin = _client_as(client.app, admin_id)
    viewer = _client_as(client.app, user_id)

    saved = admin.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4/",
        "vlm_model": "glm-test-primary", "vlm_api_key": "sk-primary-secret", "vlm_timeout": 45,
        "vision_fallback_enabled": True, "vision_fallback_provider": "deepseek",
        "vision_fallback_base_url": "https://api.deepseek.com/v1",
        "vision_fallback_model": "deepseek-chat", "vision_fallback_api_key": "sk-fallback-secret",
        "vision_fallback_timeout": 25,
    })
    assert saved.status_code == 200, saved.text
    s = saved.json()["settings"]
    assert s["vlm_ready"] is True and s["vision_fallback_ready"] is True
    assert s["vlm_base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert "sk-primary-secret" not in saved.text and "sk-fallback-secret" not in saved.text
    assert s["vlm_api_key_masked"].endswith("cret") and s["vision_fallback_api_key_masked"].endswith("cret")

    # 凭据变更会重置测试状态灯（避免旧状态误导）
    system_settings.record_vision_test("primary", True, 88)
    assert system_settings.public_safe()["vlm_last_status"] == "ok"
    admin.patch("/api/v1/admin/settings", json={"vlm_model": "glm-test-primary-2"})
    assert system_settings.public_safe()["vlm_last_status"] == ""

    # 一键互换主备（整组配置 / 密钥 / 启用状态互换）
    swapped = admin.post("/api/v1/admin/settings/vision/swap", json={})
    assert swapped.status_code == 200
    s2 = swapped.json()["settings"]
    assert s2["vlm_provider"] == "deepseek" and s2["vlm_model"] == "deepseek-chat"
    assert s2["vlm_base_url"] == "https://api.deepseek.com/v1" and s2["vlm_timeout"] == 25
    assert s2["vision_fallback_provider"] == "zhipu" and s2["vision_fallback_model"] == "glm-test-primary-2"
    assert s2["vision_fallback_base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert system_settings.cloud_model_endpoint()["api_key"] == "sk-fallback-secret"
    assert system_settings.vision_fallback_endpoint()["api_key"] == "sk-primary-secret"
    raw = db.q1("SELECT value FROM system_settings WHERE key = 'vlm_api_key'")
    assert str(raw["value"]).startswith("enc:v1:"), "互换后密钥仍必须加密存储"
    assert s2["vlm_last_status"] == "" and s2["vision_fallback_last_status"] == ""

    # 普通用户不可互换 / 清空
    assert viewer.post("/api/v1/admin/settings/vision/swap", json={}).status_code == 403
    assert viewer.post("/api/v1/admin/settings/vision/clear", json={"role": "primary"}).status_code == 403

    # 清空主模型：配置、密钥、启用状态与端点全部清空；备用保留
    cleared = admin.post("/api/v1/admin/settings/vision/clear", json={"role": "primary"})
    assert cleared.status_code == 200
    s3 = cleared.json()["settings"]
    assert s3["vlm_enabled"] is False and s3["vlm_provider"] == ""
    assert s3["vlm_base_url"] == "" and s3["vlm_model"] == "" and s3["vlm_has_api_key"] is False
    assert s3["vlm_ready"] is False
    assert system_settings.cloud_model_endpoint() is None
    assert system_settings.vision_fallback_endpoint()["model"] == "glm-test-primary-2"
    raw_key = db.q1("SELECT value FROM system_settings WHERE key = 'vlm_api_key'")
    assert raw_key["value"] == ""

    cleared_fb = admin.post("/api/v1/admin/settings/vision/clear", json={"role": "fallback"})
    s4 = cleared_fb.json()["settings"]
    assert s4["vision_fallback_enabled"] is False and s4["vision_fallback_model"] == ""
    assert s4["vision_fallback_has_api_key"] is False
    assert system_settings.vision_fallback_endpoint() is None
    assert admin.post("/api/v1/admin/settings/vision/swap", json={}).status_code == 200


def test_gate23a_model_test_endpoint_supports_draft_credentials(client, env, monkeypatch):
    from sfa_web import cloud_vlm

    admin_id = _insert_user("g23a-draft-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    probed: list[dict] = []

    def fake_test(endpoint, *, timeout=None):
        probed.append(dict(endpoint))
        return {"ok": True, "connected": True, "latency_ms": 37,
                "model": endpoint["model"], "msg": "连接成功"}

    monkeypatch.setattr(cloud_vlm, "test_connection", fake_test)
    resp = admin.post("/api/v1/admin/settings/vlm/test", json={
        "target": "primary", "base_url": "https://draft.example/v1/", "api_key": "sk-draft",
        "model": "draft-model", "timeout": 17, "provider": "custom",
    })
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert resp.json()["draft"] is True and resp.json()["latency_ms"] == 37
    assert probed[-1] == {"provider": "custom", "base_url": "https://draft.example/v1",
                          "api_key": "sk-draft", "model": "draft-model", "timeout": 17}
    # 草稿测试不污染已保存的测试状态灯
    assert system_settings.public_safe()["vlm_last_status"] == ""

    # 草稿缺少必填项：明确 400 中文提示
    missing_key = admin.post("/api/v1/admin/settings/vlm/test", json={
        "target": "primary", "base_url": "https://draft.example/v1"})
    assert missing_key.status_code == 400 and "API Key" in missing_key.json()["msg"]
    missing_model = admin.post("/api/v1/admin/settings/vlm/test", json={
        "target": "primary", "base_url": "https://draft.example/v1", "api_key": "sk-x"})
    assert missing_model.status_code == 400 and "模型名称" in missing_model.json()["msg"]
    bad_url = admin.post("/api/v1/admin/settings/vlm/test", json={
        "target": "primary", "base_url": "not-a-url", "api_key": "sk-x", "model": "m"})
    assert bad_url.status_code == 400 and "Base URL" in bad_url.json()["msg"]

    # 已保存主模型后：草稿 api_key 留空自动复用已存密钥
    admin.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://saved.example/v1", "vlm_model": "saved-model",
        "vlm_api_key": "sk-saved"})
    resp2 = admin.post("/api/v1/admin/settings/vlm/test", json={
        "target": "primary", "base_url": "https://saved.example/v1", "model": "saved-model"})
    assert resp2.status_code == 200 and resp2.json()["ok"] is True
    assert probed[-1]["api_key"] == "sk-saved"


# ================================================================ 6) Toast 胶囊与静态契约
def test_gate23a_toast_pill_and_page_wiring():
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    block = css[css.index("Gate 23A：/app/collect 与 /app/farm 自动保存提示"):]
    head = block[block.index(".collect-toast,"):block.index("}")]
    for token in ("position: fixed;", "top: 16px;", "left: 50%;", "width: fit-content;",
                  "max-width: 90vw;", "z-index: 9999;", "pointer-events: none;",
                  "border-radius: var(--r-pill);", "translateX(-50%) translateY(-8px);"):
        assert token in head, f"Toast 胶囊缺少样式 {token}"
    show = block[block.index(".collect-toast.show,"):]
    show = show[:show.index("}")]
    assert "opacity: 1;" in show and "translateX(-50%) translateY(0);" in show
    assert "rgba(" not in block and "rgb(" not in block
    collect_js = (WEB / "static" / "collect.js").read_text(encoding="utf-8")
    farm_js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    assert "}, 2500);" in collect_js and "}, 2500);" in farm_js
    # 采集页配置渲染需传入状态 d（修复 renderConfig 内 syncScheduleUi 引用未定义变量导致保存误报网络异常）
    assert "function renderConfig(cfg, d)" in collect_js and "renderConfig(cfg, d);" in collect_js
    settings_js = (WEB / "static" / "settings.js").read_text(encoding="utf-8")
    assert "function paintSmtpSummary(s)" in settings_js
    collect_html = (WEB / "templates" / "collect.html").read_text(encoding="utf-8")
    assert collect_html.index('id="collectToast"') < collect_html.index('class="collect-page"')
    farm_html = (WEB / "templates" / "farm.html").read_text(encoding="utf-8")
    assert farm_html.index('id="farmToast"') < farm_html.index('class="farm-page')
    assert 'id="farmToast"' in farm_html and "已自动保存" in collect_js and "已自动保存" in farm_js
