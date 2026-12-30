"""Gate 18B：VLM/OCR 自愈兜底、实证自动采集闭环与空土计数校准。

覆盖：
  1. 种子模板 .95 失配 → OCR 找字兜底命中「芋泥毛绒绒」→ 播种正向回执后才写候选样本；
  2. 只做 L2 定位（未通过正向回执）时绝不写入样本字典 / 不生成设备模板；
  3. OCR 未命中 → 云端 VLM 兜底（mock）+ 配额限制 + 断网/无 Key 优雅降级；
  4. 连续失配 ≥3 次自动降级为 deprecated 并清理失效设备模板；
  5. calibrate_decorated_board 在 GardenCalibrationRequired 时自动触发 + 冷却保护；
  6. plot_census 对 17 块纯棕土（含明暗高光）+ 3 块橙花/绿苗判出 17 空地 / 3 生长中；
  7. 样本字典 → IconLibrary 运行时桥接（上传替换全局 UI 图标即热生效）；
  8. 候选审核动作（promote / device / reject）与「样本与识别」前端入口。
"""
from __future__ import annotations

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from sfa_web import db
from sfa_web.farm_core import farm as farm_mod
from sfa_web.services import sample_autolearn, sample_registry

ROOT = Path(__file__).resolve().parents[2]
UID_CROP = "芋泥毛绒绒"


# ---------------------------------------------------------------- 测试夹具
def _bgr_frame(width=852, height=1920, *, soil=(15, 130, 130)):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = cv2.cvtColor(np.uint8([[[*soil]]]), cv2.COLOR_HSV2BGR)[0, 0]
    return frame


def _hsv_bgr(h, s, v):
    return cv2.cvtColor(np.uint8([[[h, s, v]]]), cv2.COLOR_HSV2BGR)[0, 0]


TRAY = (120, 1622, 760, 1796)
BAR = (120, 1617, 760, 1747)


def _fake_vision(frame, path: Path):
    vision = SimpleNamespace()
    vision.seedbar_positions = SimpleNamespace(path=path, box=lambda name: TRAY)
    vision.bgr = lambda image: frame
    vision.saved_seedbar = lambda fr, **kw: TRAY
    vision.tray_icon_area = staticmethod(lambda tray: BAR)
    return vision


def _png_base64(frame_bgr, size=(852, 1920)) -> str:
    image = Image.fromarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)).resize(size)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _tsv(*lines) -> str:
    """构造 tesseract tsv 输出：每行 (text, left, top, width, height, conf)。"""
    out = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for index, (word, left, top, width, height, conf) in enumerate(lines, start=1):
        out.append(f"5\t1\t1\t1\t{index}\t1\t{left}\t{top}\t{width}\t{height}\t{conf}\t{word}")
    return "\n".join(out) + "\n"


class _Runner:
    """最小 FarmRunner 替身：只提供 L2/L3 用到的属性与回调。"""

    def __init__(self, tmp_path, *, frame, recognized="", endpoint=None, user_id=None,
                 fingerprint="f" * 64):
        self.vision = _fake_vision(frame, tmp_path / "farm_seedbar.json")
        self.data = tmp_path
        self.crop_name = UID_CROP
        self.owner_user_id = user_id if user_id is not None else 7
        self.device = SimpleNamespace(verified_fingerprint=fingerprint,
                                      recognize=self._recognize)
        self.logs: list[str] = []
        self.log = self.logs.append
        self.device_seed = (None, None, None)
        self.seed_template = None
        self._cloud = endpoint
        self._recognized = recognized
        self._l2_vlm_at = 0.0
        self.image = Image.new("RGB", (852, 1920))

    def _recognize(self, region, name, language="eng", psm="6", whitelist=None, *, tsv=False):
        return self._recognized if tsv else self._recognized.replace("\t", " ")

    def _cloud_model_endpoint(self):
        return self._cloud

    def live_setting(self, key, default=None):
        # Gate 23A：游戏业务默认关闭云端 VLM；本文件显式开启以覆盖 VLM 兜底分支
        return True if key == "cloud_vlm_assist" else default


def _seed_user(email="g18b@example.com") -> int:
    return int(db.ex("INSERT INTO users(email, created_at) VALUES (?, ?)", (email, db.now())))


def _ocr_tsv_for_crop(name="芋泥毛绒绒", left=420, top=40, width=140, height=26):
    return _tsv((name, left, top, width, height, 88.0))


# ================================================================ 1) L2 OCR 定位
def test_ocr_fallback_locates_target_crop_and_maps_icon_center(env, tmp_path):
    frame = _bgr_frame()
    runner = _Runner(tmp_path, frame=frame, recognized=_ocr_tsv_for_crop())
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    assert candidate is not None, runner.logs
    assert candidate["source"] == "ocr"
    assert candidate["text"].strip() == UID_CROP
    x, y = candidate["point"]
    # 标签中心 x 换算回 VIRTUAL 坐标（裁剪起点 TRAY.left，文字区放大 2 倍）
    expected_x = TRAY[0] + (420 + 140 / 2) / 2
    assert abs(x - expected_x) <= 2
    assert abs(y - (BAR[1] + BAR[3]) // 2) <= 1
    assert candidate["box"] == (x - 40, y - 45, x + 40, y + 45)


def test_l2_locate_alone_never_writes_sample_or_device_template(env, tmp_path):
    """未通过正向回执（只做了语义定位）时，样本字典与设备模板必须保持干净。"""
    frame = _bgr_frame()
    runner = _Runner(tmp_path, frame=frame, recognized=_ocr_tsv_for_crop())
    assert sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    assert db.q("SELECT id FROM sample_assets WHERE name = ?", (UID_CROP,)) == []
    device_template = sample_autolearn._device_icon_path(runner, UID_CROP)
    assert device_template is not None and not device_template.exists()


# ================================================================ 2) L3 实证入库
def test_commit_after_positive_receipt_registers_candidate_and_device_template(env, tmp_path):
    uid = _seed_user()
    frame = _bgr_frame()
    runner = _Runner(tmp_path, frame=frame, recognized=_ocr_tsv_for_crop(), user_id=uid)
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    record = sample_autolearn.commit_verified_seed(runner, runner.image, candidate, log=runner.log)
    assert record is not None, runner.logs
    assert record["status"] == "candidate" and record["source"] == "ocr"
    assert record["scope"] == "user" and record["owner_user_id"] == uid
    assert record["category"] == "crop_seed" and record["name"] == UID_CROP
    assert runner.logs and "待审候选" in runner.logs[-1]
    # 影子目录 candidates/ 落盘
    row = db.q1("SELECT file_path FROM sample_assets WHERE id = ?", (record["id"],))
    assert row["file_path"].startswith("data:samples/candidates/")
    assert sample_registry.resolve_file_path(row["file_path"]).is_file()
    # 设备级模板已写入，下一轮 L1 直接命中（不再触发 L2）
    device_template = sample_autolearn._device_icon_path(runner, UID_CROP)
    assert device_template.is_file()
    image = Image.open(device_template)
    assert image.size == (80, 90)


def test_commit_respects_auto_collect_policy_switch(env, tmp_path):
    uid = _seed_user("g18b-policy@example.com")
    sample_registry.update_policy({"sample_auto_collect_enabled": False})
    frame = _bgr_frame()
    runner = _Runner(tmp_path, frame=frame, recognized=_ocr_tsv_for_crop(), user_id=uid)
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    assert sample_autolearn.commit_verified_seed(runner, runner.image, candidate, log=runner.log) is None
    assert db.q("SELECT id FROM sample_assets WHERE name = ?", (UID_CROP,)) == []


def test_auto_promote_policy_shifts_candidate_to_global(env, tmp_path):
    uid = _seed_user("g18b-promote@example.com")
    sample_registry.update_policy({"sample_auto_promote_mode": "auto", "sample_auto_promote_hits": 1})
    frame = _bgr_frame()
    runner = _Runner(tmp_path, frame=frame, recognized=_ocr_tsv_for_crop(), user_id=uid)
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    record = sample_autolearn.commit_verified_seed(runner, runner.image, candidate, log=runner.log)
    assert record is not None
    assert any("已晋升为全局共享样本" in line for line in runner.logs)
    rows = db.q("SELECT scope, status FROM sample_assets WHERE name = ? AND scope = 'global'", (UID_CROP,))
    assert rows and rows[0]["status"] == "active"


# ================================================================ 3) L2 VLM 兜底（Gate 23A-fix 强制关闭）
def test_vlm_fallback_forced_off_when_ocr_misses(env, tmp_path, monkeypatch):
    frame = _bgr_frame()
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 10}
    # 老库显式 cloud_vlm_assist=True（_Runner.live_setting 返回 True）也不得触发云端调用
    runner = _Runner(tmp_path, frame=frame, recognized=_tsv(("其它作物", 30, 40, 90, 24, 90.0)),
                     endpoint=endpoint)
    sample_autolearn.reset_vlm_budget()
    called: list[tuple] = []

    def fake_propose_box(image, subject, prompt, **kwargs):
        called.append((subject, prompt, kwargs.get("model")))
        return (10, 10, 60, 70)

    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box", fake_propose_box)
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    assert candidate is None, runner.logs
    assert called == [], "Gate 23A-fix：游戏业务 0 次云端 VLM 调用"
    assert sample_autolearn.game_vlm_enabled(runner) is False
    assert sample_autolearn.vlm_quota_state()["used"] == 0
    assert any("默认不依赖云端 VLM" in line for line in runner.logs), runner.logs


def test_vlm_fallback_forced_off_consumes_no_quota_and_degrades_gracefully(env, tmp_path,
                                                                          monkeypatch):
    frame = _bgr_frame()
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 10}
    sample_autolearn.reset_vlm_budget()
    calls = []

    def fake_propose(*a, **k):
        calls.append(1)
        return (10, 10, 60, 70)

    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box", fake_propose)
    results = []
    for _ in range(3):
        runner = _Runner(tmp_path, frame=frame, recognized=_tsv(),
                         endpoint=endpoint, user_id=None, fingerprint="e" * 64)
        results.append(sample_autolearn.locate_by_vlm(runner, runner.image, UID_CROP,
                                                      log=runner.logs.append))
    assert results == [None, None, None]
    assert calls == []
    state = sample_autolearn.vlm_quota_state()
    assert state["used"] == 0 and state["remaining"] == 2
    assert any("默认不依赖云端 VLM" in line for line in runner.logs), runner.logs

    # 断网 / 无 Key / 抛异常 → 仍优雅返回 None，不抛给主循环
    sample_autolearn.reset_vlm_budget()
    runner = _Runner(tmp_path, frame=frame, recognized=_tsv(), endpoint=None)
    assert sample_autolearn.locate_by_vlm(runner, runner.image, UID_CROP, log=runner.logs.append) is None

    def boom(*args, **kwargs):
        raise ValueError("无法读取云端视觉模型响应")

    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box", boom)
    runner2 = _Runner(tmp_path, frame=frame, recognized=_tsv(), endpoint=endpoint,
                      fingerprint="d" * 64)
    assert sample_autolearn.locate_by_vlm(runner2, runner2.image, UID_CROP, log=runner2.logs.append) is None
    assert any("默认不依赖云端 VLM" in line for line in runner2.logs), runner2.logs
    assert sample_autolearn.locate_seed(runner2, runner2.image, UID_CROP, log=runner2.logs.append) is None


# ================================================================ 4) 连续失配降级
def test_three_consecutive_misses_deprecate_sample_and_drop_device_template(env, tmp_path):
    uid = _seed_user("g18b-miss@example.com")
    frame = _bgr_frame()
    runner = _Runner(tmp_path, frame=frame, recognized=_ocr_tsv_for_crop(), user_id=uid)
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    record = sample_autolearn.commit_verified_seed(runner, runner.image, candidate, log=runner.log)
    assert record is not None
    sample_registry.update_sample(int(record["id"]), {"status": "active"})
    device_template = sample_autolearn._device_icon_path(runner, UID_CROP)
    assert device_template.is_file()

    assert sample_autolearn.note_seed_miss(runner, UID_CROP, log=runner.log) is False
    assert sample_autolearn.note_seed_miss(runner, UID_CROP, log=runner.log) is False
    assert sample_autolearn.note_seed_miss(runner, UID_CROP, log=runner.log) is True
    rows = db.q("SELECT status FROM sample_assets WHERE name = ? AND scope = 'user'", (UID_CROP,))
    assert rows and rows[0]["status"] == "deprecated"
    assert any("样本连续失配已降级" in line for line in runner.logs)
    assert not device_template.exists(), "降级后必须删除失效设备模板，下一次重新走 L2 采集"


# ================================================================ 5) 底板自愈
class _Session:
    def __init__(self, user_id=3):
        self.user_id = user_id
        self.logs: list[str] = []

    def log(self, text):
        self.logs.append(text)


class _BoardRunner:
    def __init__(self, preview, *, ok=True):
        self.preview = preview
        self.ok = ok
        self.calls = 0

    def calibrate_decorated_board(self, image, use_model, confirm):
        self.calls += 1
        assert use_model is True
        assert confirm([self.preview]) == 0
        return self.ok


def test_auto_heal_board_forced_off_never_calls_model_or_commits(env, monkeypatch):
    from sfa_web.adapter import runner as runner_mod

    monkeypatch.setattr(runner_mod, "_cloud_vlm_ready", lambda: True)
    preview = Image.new("RGB", (400, 300), (120, 90, 60))
    fake_runner = _BoardRunner(preview)
    device = SimpleNamespace(screenshot=lambda name: Image.new("RGB", (852, 1920)),
                             verified_fingerprint="a" * 64)
    session = _Session(user_id=5)
    # Gate 23A-fix：即使云端模型就绪且老库/调用方传入 cloud_vlm_assist=True 也强制跳过
    assert runner_mod.auto_heal_board(session, fake_runner, device, {"cloud_vlm_assist": True}) is False
    assert fake_runner.calls == 0, "底板自愈不得调用云端视觉模型"
    assert db.q("SELECT id FROM sample_assets WHERE category = 'board'") == []
    assert any("云端视觉模型未就绪" in line for line in session.logs), session.logs
    # 重复调用同样直接跳过，不进入冷却/调用路径
    assert runner_mod.auto_heal_board(session, fake_runner, device, {"cloud_vlm_assist": True}) is False
    assert fake_runner.calls == 0


def test_auto_heal_board_forced_off_even_with_ambiguous_preview(env, monkeypatch):
    from sfa_web.adapter import runner as runner_mod

    monkeypatch.setattr(runner_mod, "_cloud_vlm_ready", lambda: False)
    session = _Session()
    device = SimpleNamespace(screenshot=lambda name: Image.new("RGB", (852, 1920)))
    assert runner_mod.auto_heal_board(session, _BoardRunner(Image.new("RGB", (10, 10))), device, {}) is False
    assert any("云端视觉模型未就绪" in line for line in session.logs)

    monkeypatch.setattr(runner_mod, "_cloud_vlm_ready", lambda: True)

    class _Ambiguous:
        def calibrate_decorated_board(self, image, use_model, confirm):
            raise AssertionError("Gate 23A-fix：强制关闭后不得进入底板校准/VLM 提案")

    session2 = _Session()
    assert runner_mod.auto_heal_board(session2, _Ambiguous(), device, {"cloud_vlm_assist": True}) is False
    assert any("云端视觉模型未就绪" in line for line in session2.logs), session2.logs


# ================================================================ 6) 空土计数校准
def _census_frame(points, *, flower_cells, sprout_cells, highlight_cells):
    frame = _bgr_frame()
    soil_hi = _hsv_bgr(18, 150, 215)
    petal = _hsv_bgr(18, 210, 235)
    leaf = _hsv_bgr(60, 190, 170)
    for cell, (x, y) in points.items():
        # 纯棕土上的小片高光（现场仅把占比抬到 0.02 以上，远小于真正花苗）
        if cell in highlight_cells:
            frame[y - 10:y - 2, x - 5:x + 7] = soil_hi
        if cell in flower_cells:
            frame[y - 14:y + 4, x - 12:x + 12] = petal
        if cell in sprout_cells:
            frame[y - 14:y + 4, x - 12:x + 12] = leaf
    return frame


def _census_vision(points, frame):
    grid = list(points)
    vision = farm_mod.FarmVision.__new__(farm_mod.FarmVision)
    vision.grid = grid
    vision.bgr = lambda image: frame
    vision.plot_points = lambda image, g=None: [points[cell] for cell in (g or grid)]
    vision.classify_plots = lambda fr, pts: [("empty", pt) for pt in pts]
    return vision


def test_plot_census_counts_17_bare_soil_and_3_flowers_exactly(env):
    cells = [(r, c) for r in range(4) for c in range(5)]
    points = {cell: (110 + cell[1] * 180, 380 + cell[0] * 190) for cell in cells}
    flower_cells = {cells[0], cells[1]}
    sprout_cells = {cells[2]}
    highlight_cells = set(cells[3:12])   # 9 块纯棕土带高光（现场被误判的 9 格）
    frame = _census_frame(points, flower_cells=flower_cells, sprout_cells=sprout_cells,
                          highlight_cells=highlight_cells)
    vision = _census_vision(points, frame)
    runner = SimpleNamespace(vision=vision, log=lambda *_: None)
    census = farm_mod.FarmRunner.plot_census(runner, Image.new("RGB", (852, 1920)))
    assert census["total"] == 20
    assert census["growing"] == 3, census
    assert census["empty"] == 17, census
    for cell in highlight_cells:
        assert census["empty_scores"][cell] < farm_mod.PLOT_FOREGROUND_PLANT_SCORE, cell
        assert cell in census["empty_cells"]


def test_plot_foreground_score_still_detects_single_sprout(env):
    soil = _hsv_bgr(15, 130, 130)
    sprout = _hsv_bgr(15, 200, 230)
    frame = np.zeros((200, 200, 3), dtype=np.uint8)
    frame[:, :] = soil
    assert farm_mod.plot_foreground_score(frame, (100, 120)) < farm_mod.PLOT_FOREGROUND_PLANT_SCORE
    frame[110:128, 88:112] = sprout
    assert farm_mod.plot_foreground_score(frame, (100, 120)) >= farm_mod.PLOT_FOREGROUND_PLANT_SCORE


def test_plot_census_all_flower_scene_keeps_absolute_baseline(env):
    """整盘都带橙色花苗时，中位数偏高也必须全部判为生长中（不能被离群度判据吃掉）。"""
    cells = [(0, c) for c in range(4)]
    points = {cell: (140 + cell[1] * 180, 420) for cell in cells}
    frame = _census_frame(points, flower_cells=set(cells), sprout_cells=set(),
                          highlight_cells=set())
    vision = _census_vision(points, frame)
    runner = SimpleNamespace(vision=vision, log=lambda *_: None)
    census = farm_mod.FarmRunner.plot_census(runner, Image.new("RGB", (852, 1920)))
    assert census["growing"] == 4 and census["empty"] == 0, census


# ================================================================ 7) IconStore 桥接
def _upload_ui_icon(name: str, size=(80, 80)):
    noise = np.random.default_rng(7).integers(30, 220, size=(size[1], size[0], 3), dtype=np.uint8)
    buffer = io.BytesIO()
    Image.fromarray(cv2.cvtColor(noise, cv2.COLOR_BGR2RGB)).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def test_icon_library_bridges_global_ui_samples_and_skips_invalid(env, tmp_path):
    from sfa_web.farm_core import friend_icons as icons_api

    record = sample_registry.create_or_replace_sample(
        category="global_ui", name="basket", image_base64=_upload_ui_icon("basket"),
        scope="global", status="active", source="manual", threshold=0.80)
    assert record["id"]
    device = SimpleNamespace(user_id=9, verified_fingerprint="", screen_size=(1260, 2842),
                             farm_view_identity=None)
    library = icons_api.IconLibrary(tmp_path, device)
    versions = library.versions("basket")
    assert len(versions) == 1 and versions[0].shape[:2] == (80, 80)

    # 尺寸不合法的样本（远小于 LIMITS 下限）不会进入版本列表，避免破坏原生匹配
    sample_registry.create_or_replace_sample(
        category="global_ui", name="countdown_clock", image_base64=_upload_ui_icon("clock", (8, 8)),
        scope="global", status="active", source="manual", threshold=0.80)
    assert library.versions("countdown_clock") == []


# ================================================================ 8) 候选审核与前端入口
def test_review_candidate_promote_device_reject_flow(env, tmp_path):
    uid = _seed_user("g18b-review@example.com")
    record = sample_registry.register_auto_candidate(
        category="crop_seed", name="测试候选", image_base64=_upload_ui_icon("cand", (80, 90)),
        source="ocr", user_id=uid, threshold=0.95)
    assert record["status"] == "candidate"

    promoted = sample_registry.review_candidate(int(record["id"]), "promote", actor_id=1)
    assert promoted["scope"] == "global" and promoted["status"] == "active"

    other = sample_registry.register_auto_candidate(
        category="crop_seed", name="设备候选", image_base64=_upload_ui_icon("cand2", (80, 90)),
        source="vlm", user_id=uid, threshold=0.95)
    device_only = sample_registry.review_candidate(int(other["id"]), "device", actor_id=1)
    assert device_only["scope"] == "user" and device_only["status"] == "active"
    assert device_only["owner_user_id"] == uid

    rejected = sample_registry.register_auto_candidate(
        category="crop_seed", name="驳回候选", image_base64=_upload_ui_icon("cand3", (80, 90)),
        source="ocr", user_id=uid, threshold=0.95)
    sample_registry.review_candidate(int(rejected["id"]), "reject", actor_id=1)
    assert sample_registry.get_sample(int(rejected["id"])) is None
    with pytest.raises(ValueError):
        sample_registry.review_candidate(int(record["id"]), "bogus")


def test_purge_candidates_cleans_expired_rejected_rows(env, tmp_path):
    uid = _seed_user("g18b-purge@example.com")
    record = sample_registry.register_auto_candidate(
        category="crop_seed", name="过期候选", image_base64=_upload_ui_icon("old", (80, 90)),
        source="ocr", user_id=uid, threshold=0.95)
    path = sample_registry.resolve_file_path(
        db.q1("SELECT file_path FROM sample_assets WHERE id = ?", (record["id"],))["file_path"])
    db.ex("UPDATE sample_assets SET status = 'rejected', updated_at = ? WHERE id = ?",
          (db.now() - 30 * 86400, int(record["id"])))
    assert sample_registry.purge_candidates() >= 1
    assert sample_registry.get_sample(int(record["id"])) is None
    assert not path.exists()


def test_samples_ui_exposes_candidate_review_entrypoints(client, helpers):
    helpers.register(client, "g18b-admin@example.com")
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("g18b-admin@example.com",))
    helpers.login_as(client, "g18b-admin@example.com")
    html = client.get("/app/settings").text
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(encoding="utf-8")
    assert 'data-sample-status="candidate"' in template
    assert 'id="btnSampleDeviceOnly"' in template and 'id="btnSampleReject"' in template
    for token in ("/review", "reviewSample", "sample-act", "data-sample-act", "sample-actions",
                  "quota.remaining", "vlm.quota"):
        assert token in js, f"samples.js 缺少 {token}"
    assert html.count("panelSamples") >= 1


# ================================================================ 9) 种植主循环接线
def _bare_runner(tmp_path, frame, *, candidate=None, recognized="", logs=None):
    """构造只够跑 confirm_seed / semantic_seed_position 的 FarmRunner 替身。"""
    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    runner.vision = _fake_vision(frame, tmp_path / "farm_seedbar.json")
    runner.vision.seedbar_visible = lambda image: True
    runner.data = tmp_path
    runner.log = (logs.append if logs is not None else (lambda *_: None))
    runner.logs = logs if logs is not None else []
    runner.crop_name = UID_CROP
    runner.device = SimpleNamespace(verified_fingerprint="c" * 64,
                                    recognize=lambda *a, **k: recognized)
    runner.device_seed = (None, None, None)
    runner.seed_template = None
    runner.seed_template_path = ""
    runner.owner_user_id = 11
    runner._l2_seed_candidate = candidate
    runner._l2_attempts = 0
    runner._l2_vlm_at = 0.0
    runner.phase = "select_seed"
    runner.stop = SimpleNamespace(is_set=lambda: False)
    return runner


def test_confirm_seed_rechecks_semantics_when_template_is_missing(env, tmp_path):
    frame = _bgr_frame()
    logs: list[str] = []
    runner = _bare_runner(tmp_path, frame, recognized=_ocr_tsv_for_crop(), logs=logs)
    first = sample_autolearn.locate_seed(runner, Image.new("RGB", (852, 1920)), UID_CROP, log=runner.log)
    assert first is not None
    sample_autolearn.selection_track(runner, first)
    point = farm_mod.FarmRunner.confirm_seed(runner, Image.new("RGB", (852, 1920)))
    assert point is not None and point == first["point"], logs
    assert runner._l2_seed_candidate["point"] == first["point"]

    # 新截图上语义位置漂移 > 8 像素 → 拒绝播种（不允许盲点）
    def drifted(*args, **kwargs):
        return {"crop": UID_CROP, "point": (first["point"][0] + 40, first["point"][1]),
                "box": first["box"], "source": "ocr", "text": UID_CROP, "similarity": 1.0}

    monkeypatch_runner = _bare_runner(tmp_path, frame, recognized=_ocr_tsv_for_crop(), logs=logs)
    sample_autolearn.selection_track(monkeypatch_runner, first)
    original = sample_autolearn.locate_seed
    try:
        sample_autolearn.locate_seed = drifted
        assert farm_mod.FarmRunner.confirm_seed(monkeypatch_runner,
                                                Image.new("RGB", (852, 1920))) is None
    finally:
        sample_autolearn.locate_seed = original
    assert any("不一致" in line for line in logs)


def test_semantic_seed_position_budget_is_capped(env, tmp_path):
    frame = _bgr_frame()
    logs: list[str] = []
    runner = _bare_runner(tmp_path, frame, recognized=_ocr_tsv_for_crop(), logs=logs)
    runner._l2_seed_candidate = None
    hits = [farm_mod.FarmRunner.semantic_seed_position(runner, Image.new("RGB", (852, 1920)))
            for _ in range(7)]
    assert any(h is not None for h in hits[:6])
    assert hits[6] is None and runner._l2_attempts == 6, "L2 语义兜底每轮最多尝试 6 页"


def test_sow_receipt_gate_only_commits_after_verified_batch(env):
    """L3 铁律：只有「触摸全部回执 + 画面确认」后才提交样本，失败分支绝不入库。"""
    source = (ROOT / "sfa_web" / "farm_core" / "farm.py").read_text(encoding="utf-8")
    gate = "if l2_candidate is not None and planted == sow_count:"
    assert gate in source, "缺少播种正向回执门控"
    verify_index = source.index("verified', batch='播种'")
    commit_index = source.index("_learn.commit_verified_seed(self, seed_image, l2_candidate")
    confirm_index = source.index("self.record_planting(confirmed=True)")
    assert verify_index < commit_index and commit_index > confirm_index


def test_forced_off_vlm_entries_never_touch_budget_or_cooldown(env, tmp_path, monkeypatch):
    """Gate 23A-fix：无论冷却/配额时间戳为何值（含 0 哨兵），游戏业务 VLM 入口恒关闭。"""
    from sfa_web.adapter import runner as runner_mod

    sample_autolearn.reset_vlm_budget()
    monkeypatch.setattr(sample_autolearn.time, "monotonic", lambda: 30.0)
    called = []

    def fake_propose(*a, **k):
        called.append(1)
        return (10, 10, 60, 70)

    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box", fake_propose)
    frame = _bgr_frame()
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 10}
    runner = _Runner(tmp_path, frame=frame, recognized=_tsv(), endpoint=endpoint)
    assert sample_autolearn.locate_by_vlm(runner, runner.image, UID_CROP) is None
    state = sample_autolearn.vlm_quota_state()
    assert state["used"] == 0 and state["remaining"] == 2
    assert called == []

    monkeypatch.setattr(runner_mod, "_cloud_vlm_ready", lambda: True)
    fake = _BoardRunner(Image.new("RGB", (64, 48), (90, 70, 50)))
    device = SimpleNamespace(screenshot=lambda name: Image.new("RGB", (852, 1920)),
                             verified_fingerprint="b" * 64)
    session = _Session(user_id=6)
    assert runner_mod.auto_heal_board(session, fake, device, {"cloud_vlm_assist": True}) is False
    assert fake.calls == 0 and called == []
    assert any("云端视觉模型未就绪" in line for line in session.logs), session.logs
