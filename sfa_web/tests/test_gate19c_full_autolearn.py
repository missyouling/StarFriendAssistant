"""Gate 19C：全品类缺失自动采集闭环（5 大类端到端）+ 样本详情弹窗精修验证。

覆盖：
  1. crop_seed：库中无新作物模板 → L2 OCR 定位 + 播种回执 → candidate + 非空 PNG；
  2. crop_stage：一轮完整种植周期（播后 ≥75% / 中期 40% / 收获篮成熟）→ 幼苗/花苞/成熟
     3 条 candidate 与裁剪图，同阶段二次运行去重不重复写入；
  3. global_ui：go_space / basket 模板失配 → OCR/VLM 定位 + 复核通过 → candidate；
     未通过回执 / 双帧不一致时绝不入库；独立冷却与配额、策略开关优雅降级；
  4. order_ui：entry OCR + panel VLM 失配 → 复核通过 → order_ui candidate；
  5. board：GardenCalibrationRequired → auto_heal_board → board candidate；
  6. 样本详情弹窗：底部无「关闭」按钮、保存后自动关闭并刷新、Esc/遮罩可关、
     成长阶段 Tab/接口正常展示候选卡片与审核按钮。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image
from sfa_web import db
from sfa_web.services import sample_autolearn, sample_registry

ROOT = Path(__file__).resolve().parents[2]
UID_CROP = "星光蓝莓"


# ---------------------------------------------------------------- 测试夹具
def _textured_image(width=852, height=1920, seed=7) -> Image.Image:
    noise = np.random.default_rng(seed).integers(0, 255, size=(height, width, 3), dtype=np.uint8)
    return Image.fromarray(noise, mode="RGB")


def _tsv(*lines) -> str:
    out = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for index, (word, left, top, width, height, conf) in enumerate(lines, start=1):
        out.append(f"5\t1\t1\t1\t{index}\t1\t{left}\t{top}\t{width}\t{height}\t{conf}\t{word}")
    return "\n".join(out) + "\n"


def _seed_user(email="g19c@example.com") -> int:
    return int(db.ex("INSERT INTO users(email, created_at) VALUES (?, ?)", (email, db.now())))


class _Runner:
    """最小 FarmRunner 替身：只提供自动采集/自愈用到的属性与回调。"""

    def __init__(self, *, image=None, recognized="", endpoint=None, user_id=7,
                 fingerprint="c" * 64, minutes=10, crop_name=UID_CROP):
        self.image = image or _textured_image()
        self.crop_name = crop_name
        self.minutes = minutes
        self.owner_user_id = user_id
        self.device = SimpleNamespace(verified_fingerprint=fingerprint,
                                      recognize=self._recognize)
        self.logs: list[str] = []
        self.log = self.logs.append
        self._cloud = endpoint
        self._recognized = recognized
        self._l2_vlm_at = 0.0
        self._ui_vlm_at = 0.0
        self._ui_heal = {}
        self.seed_template = None
        self.device_seed = (None, None, None)

    def _recognize(self, region, name, language="eng", psm="6", whitelist=None, *, tsv=False):
        return self._recognized if tsv else str(self._recognized).replace("\t", " ")

    def _cloud_model_endpoint(self):
        return self._cloud

    def live_setting(self, key, default=None):
        # Gate 23A：游戏业务默认关闭云端 VLM；本文件显式开启以覆盖 VLM 兜底分支
        return True if key == "cloud_vlm_assist" else default


def _stage_points():
    return (426, 960)


# ================================================================ 1) crop_seed 缺失自动采集
def test_crop_seed_missing_collects_candidate_after_sow_receipt(env, tmp_path):
    uid = _seed_user("g19c-seed@example.com")
    frame_bgr = cv2.cvtColor(np.asarray(_textured_image()), cv2.COLOR_RGB2BGR)
    tray = (120, 1622, 760, 1796)
    bar = (120, 1617, 760, 1747)
    vision = SimpleNamespace()
    vision.seedbar_positions = SimpleNamespace(path=tmp_path / "farm_seedbar.json", box=lambda name: tray)
    vision.bgr = lambda image: frame_bgr
    vision.saved_seedbar = lambda fr, **kw: tray
    vision.tray_icon_area = staticmethod(lambda t: bar)
    runner = _Runner(user_id=uid, recognized=_tsv((UID_CROP, 420, 40, 140, 26, 88.0)))
    runner.vision = vision
    runner.data = tmp_path
    assert db.q("SELECT id FROM sample_assets WHERE name = ?", (UID_CROP,)) == []
    candidate = sample_autolearn.locate_seed(runner, runner.image, UID_CROP, log=runner.log)
    assert candidate is not None and candidate["source"] == "ocr", runner.logs
    record = sample_autolearn.commit_verified_seed(runner, runner.image, candidate, log=runner.log)
    assert record is not None, runner.logs
    assert record["status"] == "candidate" and record["category"] == "crop_seed"
    row = db.q1("SELECT file_path FROM sample_assets WHERE id = ?", (record["id"],))
    path = sample_registry.resolve_file_path(row["file_path"])
    assert path.is_file() and path.stat().st_size > 0
    with Image.open(path) as crop:
        assert crop.size == (80, 90)


# ================================================================ 2) crop_stage 完整周期
def test_crop_stage_full_cycle_collects_three_stages_and_dedupes(env):
    uid = _seed_user("g19c-stage@example.com")
    runner = _Runner(user_id=uid, minutes=10)
    image = runner.image
    point = _stage_points()
    total = 10 * 60
    # 播后抽查：剩余 90% → 幼苗
    seedling = sample_autolearn.observe_crop_stage(
        runner, image, point, state="growing", remaining_seconds=int(total * 0.90), log=runner.log)
    assert seedling is not None, runner.logs
    assert seedling["name"] == f"{UID_CROP}·幼苗" and seedling["status"] == "candidate"
    assert seedling["params"]["stage"] == "seedling"
    assert any(f"已自动采集成长阶段样本『{UID_CROP}·幼苗』（candidate #{seedling['id']}）" in line
               for line in runner.logs), runner.logs
    # 巡检中期：剩余 40% → 花苞
    bud = sample_autolearn.observe_crop_stage(
        runner, image, point, state="growing", remaining_seconds=int(total * 0.40), log=runner.log)
    assert bud is not None and bud["name"] == f"{UID_CROP}·花苞"
    assert bud["params"]["stage"] == "bud" and bud["params"]["total_minutes"] == 10
    # 巡检点击弹出收获篮确认成熟 → 成熟（用点击前干净帧裁剪，无收获篮遮挡）
    mature = sample_autolearn.observe_crop_stage(runner, image, point, state="mature", log=runner.log)
    assert mature is not None and mature["name"] == f"{UID_CROP}·成熟"
    assert mature["params"]["stage"] == "mature"

    rows = db.q("SELECT id, name, status, source, file_path, params_json FROM sample_assets"
                " WHERE category = 'crop_stage' AND name LIKE ? ORDER BY id", (f"{UID_CROP}·%",))
    assert [row["name"] for row in rows] == [f"{UID_CROP}·幼苗", f"{UID_CROP}·花苞", f"{UID_CROP}·成熟"]
    assert all(row["status"] == "candidate" and row["source"] == "auto_learn" for row in rows)
    for row in rows:
        path = sample_registry.resolve_file_path(row["file_path"])
        assert path.is_file() and path.stat().st_size > 0
        with Image.open(path) as crop:
            assert crop.size == (48, 48)

    # 二次同阶段运行：去重不重复写入
    before = db.q1("SELECT COUNT(*) AS n FROM sample_assets WHERE category = 'crop_stage'")["n"]
    for state, remaining in (("growing", int(total * 0.80)), ("growing", int(total * 0.30)),
                             ("mature", None)):
        assert sample_autolearn.observe_crop_stage(
            runner, image, point, state=state, remaining_seconds=remaining, log=runner.log) is None
    after = db.q1("SELECT COUNT(*) AS n FROM sample_assets WHERE category = 'crop_stage'")["n"]
    assert after == before == 3
    assert any("跳过重复采集" in line for line in runner.logs)


def test_crop_stage_skips_mid_gap_and_respects_policy(env):
    uid = _seed_user("g19c-stage2@example.com")
    runner = _Runner(user_id=uid, minutes=10)
    total = 10 * 60
    # 70% 落在 65%~75% 空档：不采集
    assert sample_autolearn.observe_crop_stage(
        runner, runner.image, _stage_points(), state="growing",
        remaining_seconds=int(total * 0.70), log=runner.log) is None
    # 状态为空地不采集
    assert sample_autolearn.observe_crop_stage(
        runner, runner.image, _stage_points(), state="empty", log=runner.log) is None
    # 关闭自动采集策略 → 不写库
    sample_registry.update_policy({"sample_auto_collect_enabled": False})
    assert sample_autolearn.observe_crop_stage(
        runner, runner.image, _stage_points(), state="mature", log=runner.log) is None
    assert db.q("SELECT id FROM sample_assets WHERE category = 'crop_stage'") == []


# ================================================================ 3) global_ui 缺失自愈
def test_global_ui_go_space_ocr_locate_not_written_without_receipt(env):
    uid = _seed_user("g19c-ui@example.com")
    runner = _Runner(user_id=uid, recognized=_tsv(("前往星空", 200, 100, 180, 48, 91.0)))
    result = sample_autolearn.heal_missing_control(runner, runner.image, "global_ui", "go_space",
                                                   log=runner.log)
    assert result is not None and result["source"] == "ocr", runner.logs
    assert result["verified"] is False and result["committed"] is None
    # 期望框：ROI(80,265) + (200,100)-(380,148)
    left, top, right, bottom = result["box"]
    assert (left, top, right, bottom) == (280, 365, 460, 413)
    assert result["point"] == (370, 389)
    # 未通过回执 → 绝不入库
    assert db.q("SELECT id FROM sample_assets WHERE category = 'global_ui'") == []
    assert any("暂不入库" in line for line in runner.logs)


def test_global_ui_go_space_commits_after_dual_frame_or_receipt_and_bridges(env):
    uid = _seed_user("g19c-ui2@example.com")
    tsv = _tsv(("前往星空", 200, 100, 180, 48, 91.0))
    runner = _Runner(user_id=uid, recognized=tsv)
    second = _textured_image(seed=19)
    result = sample_autolearn.heal_missing_control(
        runner, runner.image, "global_ui", "go_space", second_frame=second, log=runner.log)
    assert result is not None and result["verified"] is True and result["committed"], runner.logs
    row = db.q1("SELECT id, category, name, status, source, file_path, params_json FROM sample_assets WHERE id = ?",
                (result["committed"],))
    assert row["category"] == "global_ui" and row["name"] == "go_space"
    assert row["status"] == "candidate" and row["source"] == "ocr"
    path = sample_registry.resolve_file_path(row["file_path"])
    assert path.is_file() and path.stat().st_size > 0
    # 二次同控件：已存在 candidate → 去重跳过
    again = sample_autolearn.heal_missing_control(
        runner, runner.image, "global_ui", "go_space", verified=True, log=runner.log)
    assert again is not None and again["committed"] is None
    assert db.q1("SELECT COUNT(*) AS n FROM sample_assets WHERE category='global_ui' AND name='go_space'")["n"] == 1

    # 审核转正为全局生效后桥接至 IconLibrary（friend_icons.versions 可见自定义 patch）
    from sfa_web.farm_core import friend_icons as icons_api

    promoted = sample_registry.review_candidate(int(result["committed"]), "promote", actor_id=1)
    assert promoted["scope"] == "global" and promoted["status"] == "active"
    patches = sample_registry.icon_patches("global_ui", "go_space", user_id=uid,
                                           device_fp="c" * 64, screen_size="852x1920")
    assert len(patches) == 1 and patches[0].shape[:2] == (48, 180)
    device = SimpleNamespace(user_id=uid, verified_fingerprint="c" * 64,
                             screen_size=(852, 1920), farm_view_identity=None)
    assert icons_api.IconLibrary(env, device).versions("go_space")


def test_global_ui_dual_frame_mismatch_never_writes(env):
    uid = _seed_user("g19c-ui3@example.com")
    runner = _Runner(user_id=uid, recognized=_tsv(("前往星空", 200, 100, 180, 48, 91.0)))
    calls = {"n": 0}
    original = sample_autolearn.locate_control

    def drifting(r, image, category, name, **kwargs):
        calls["n"] += 1
        out = original(r, image, category, name, **kwargs)
        if out is not None and calls["n"] >= 2:
            left, top, right, bottom = out["box"]
            out = dict(out, box=(left + 120, top + 160, right + 120, bottom + 160))
        return out

    sample_autolearn.locate_control = drifting
    try:
        result = sample_autolearn.heal_missing_control(
            runner, runner.image, "global_ui", "go_space",
            second_frame=_textured_image(seed=23), log=runner.log)
    finally:
        sample_autolearn.locate_control = original
    assert result is not None and result["verified"] is False and result["committed"] is None
    assert db.q("SELECT id FROM sample_assets WHERE category = 'global_ui'") == []
    assert any("双帧位置不一致" in line for line in runner.logs)


def test_global_ui_basket_vlm_fallback_quota_cooldown_and_degrade(env, monkeypatch):
    uid = _seed_user("g19c-ui4@example.com")
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 10}
    sample_autolearn.reset_vlm_budget()
    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box",
                        lambda *a, **k: (100, 40, 220, 120))
    # OCR 未命中（只读到其它文字）→ 走 VLM 兜底
    runner = _Runner(user_id=uid, endpoint=endpoint, recognized=_tsv(("其它", 10, 10, 30, 20, 80.0)))
    result = sample_autolearn.heal_missing_control(runner, runner.image, "global_ui", "basket",
                                                   verified=True, log=runner.log)
    assert result is not None and result["source"] == "vlm" and result["committed"], runner.logs
    row = db.q1("SELECT category, name, source, status FROM sample_assets WHERE id = ?",
                (result["committed"],))
    assert (row["category"], row["name"], row["source"], row["status"]) == (
        "global_ui", "basket", "vlm", "candidate")
    assert any("已自动采集控件样本『收获 · 篮子』" in line for line in runner.logs)

    # 冷却中：同一 runner 再次定位直接被拦截（独立 `_ui_vlm_at`，不影响种子栏 `_l2_vlm_at`）
    runner._ui_heal.clear()
    cooled = sample_autolearn.locate_control(runner, runner.image, "global_ui", "basket", log=runner.log)
    assert cooled is None
    assert any("冷却中" in line for line in runner.logs)
    assert runner._l2_vlm_at == 0.0

    # 无 VLM Key / 断网异常 → 优雅降级
    sample_autolearn.reset_vlm_budget()
    no_key = _Runner(user_id=uid, endpoint=None)
    assert sample_autolearn.locate_control(no_key, no_key.image, "global_ui", "basket",
                                           log=no_key.log) is None
    assert any("未触发 VLM" in line for line in no_key.logs)

    def boom(*args, **kwargs):
        raise ValueError("云端视觉模型响应超时")

    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box", boom)
    broken = _Runner(user_id=uid, endpoint=endpoint, fingerprint="d" * 64)
    assert sample_autolearn.locate_control(broken, broken.image, "global_ui", "basket",
                                           log=broken.log) is None
    assert any("已降级" in line for line in broken.logs)


def test_global_ui_heal_respects_policy_and_unknown_control(env):
    uid = _seed_user("g19c-ui5@example.com")
    runner = _Runner(user_id=uid, recognized=_tsv(("前往星空", 200, 100, 180, 48, 91.0)))
    assert sample_autolearn.heal_missing_control(
        runner, runner.image, "global_ui", "not_a_control", verified=True, log=runner.log) is None
    sample_registry.update_policy({"sample_auto_collect_enabled": False})
    assert sample_autolearn.heal_missing_control(
        runner, runner.image, "global_ui", "go_space", verified=True, log=runner.log) is None
    assert db.q("SELECT id FROM sample_assets WHERE category = 'global_ui'") == []
    assert any("自动采集策略已关闭" in line for line in runner.logs)


# ================================================================ 4) order_ui 缺失自愈
def test_order_ui_entry_ocr_and_panel_vlm_collect_candidates(env, monkeypatch):
    uid = _seed_user("g19c-order@example.com")
    frame = _textured_image(1260, 2844, seed=11)
    # entry：OCR 命中「花园订单」文字
    runner = _Runner(image=frame, user_id=uid, recognized=_tsv(("花园订单", 300, 200, 220, 50, 90.0)))
    result = sample_autolearn.heal_missing_control(runner, frame, "order_ui", "entry",
                                                   verified=True, log=runner.log)
    assert result is not None and result["source"] == "ocr" and result["committed"], runner.logs
    left, top, right, bottom = result["box"]
    assert (left, top, right, bottom) == (400, 1700, 620, 1750)

    # panel：OCR 未命中 → VLM 定位（参照系 1260×2844）
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 10}
    sample_autolearn.reset_vlm_budget()
    monkeypatch.setattr(sample_autolearn.seedbar_calibration, "propose_box",
                        lambda *a, **k: (300, 120, 700, 240))
    panel_runner = _Runner(image=frame, user_id=uid, endpoint=endpoint,
                           recognized=_tsv(("无关", 20, 20, 40, 20, 70.0)), fingerprint="e" * 64)
    panel = sample_autolearn.heal_missing_control(panel_runner, frame, "order_ui", "panel",
                                                  verified=True, log=panel_runner.log)
    assert panel is not None and panel["source"] == "vlm" and panel["committed"], panel_runner.logs
    rows = db.q("SELECT category, name, source, status FROM sample_assets"
                " WHERE category = 'order_ui' ORDER BY name")
    assert [(r["category"], r["name"], r["source"], r["status"]) for r in rows] == [
        ("order_ui", "entry", "ocr", "candidate"),
        ("order_ui", "panel", "vlm", "candidate"),
    ]
    # 文件落盘非空
    for row in db.q("SELECT file_path FROM sample_assets WHERE category = 'order_ui'"):
        path = sample_registry.resolve_file_path(row["file_path"])
        assert path.is_file() and path.stat().st_size > 0


# ================================================================ 5) board 缺失自愈
class _Session:
    def __init__(self, user_id=3):
        self.user_id = user_id
        self.logs: list[str] = []

    def log(self, text):
        self.logs.append(text)


class _BoardRunner:
    def __init__(self, preview):
        self.preview = preview
        self.calls = 0

    def calibrate_decorated_board(self, image, use_model, confirm):
        self.calls += 1
        assert use_model is True
        assert confirm([self.preview]) == 0
        return True


def test_board_auto_heal_collects_candidate_with_dual_frame_review(env, monkeypatch):
    from sfa_web.adapter import runner as runner_mod

    monkeypatch.setattr(runner_mod, "_cloud_vlm_ready", lambda: True)
    preview = Image.fromarray(np.random.default_rng(5).integers(0, 255, (240, 360, 3), dtype=np.uint8))
    fake_runner = _BoardRunner(preview)
    device = SimpleNamespace(screenshot=lambda name: _textured_image(852, 1920, seed=3),
                             verified_fingerprint="b" * 64)
    session = _Session(user_id=8)
    assert runner_mod.auto_heal_board(session, fake_runner, device, {"cloud_vlm_assist": True}) is True
    assert fake_runner.calls == 1
    row = db.q1("SELECT category, name, source, status, file_path FROM sample_assets WHERE category = 'board'")
    assert row is not None and row["source"] == "vlm" and row["status"] == "candidate"
    path = sample_registry.resolve_file_path(row["file_path"])
    assert path.is_file() and path.stat().st_size > 0
    with Image.open(path) as image:
        assert image.size == (360, 240)
    assert any("已自动落盘新的地块位置" in line for line in session.logs)


# ================================================================ 6) 样本详情弹窗精修
def test_sample_detail_modal_removes_close_button_and_auto_closes_after_save(env):
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(encoding="utf-8")
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    assert 'id="btnSampleDetailCancel"' not in template
    assert "btnSampleDetailCancel" not in js
    # 底部操作栏：只剩保存按钮，不含「关闭」按钮
    actions = template[template.index('class="sample-detail-actions"'):]
    actions = actions[:actions.index("</div>")]
    assert 'id="btnSampleDetailSave"' in actions
    assert "关闭</button>" not in actions
    # 保留右上角 × 按钮与点击遮罩关闭
    assert 'id="sampleDetailClose"' in template
    assert "ev.target === modal" in js
    # Esc 键关闭
    assert "ev.key !== 'Escape'" in js and "sampleDetailModal" in js
    # 保存成功 → 隐藏弹窗 + 刷新列表（load）
    start = js.index("function saveDetail()")
    block = js[start:js.index("function replaceDetailImage", start)]
    success = block[block.index("state.detailSample = d.sample;"):]
    assert "sampleDetailModal" in success and "hidden = true" in success
    assert "load()" in success
    assert "fillDetail(d.sample)" not in success  # 弹窗已关，不再回填


def test_crop_stage_candidates_exposed_through_admin_api_and_chip(client, helpers):
    helpers.register(client, "g19c-admin@example.com")
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("g19c-admin@example.com",))
    helpers.login_as(client, "g19c-admin@example.com")
    uid = helpers.user_id("g19c-admin@example.com")
    runner = _Runner(user_id=uid, minutes=10)
    total = 10 * 60
    for state, remaining in (("growing", int(total * 0.9)), ("growing", int(total * 0.4)),
                             ("mature", None)):
        assert sample_autolearn.observe_crop_stage(
            runner, runner.image, _stage_points(), state=state, remaining_seconds=remaining) is not None
    response = client.get("/api/v1/admin/samples?category=crop_stage")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    names = [item["name"] for item in body["samples"] if item["name"].startswith(f"{UID_CROP}·")]
    assert sorted(names) == sorted([f"{UID_CROP}·幼苗", f"{UID_CROP}·花苞", f"{UID_CROP}·成熟"])
    assert all(item["status"] == "candidate" for item in body["samples"]
               if item["name"].startswith(f"{UID_CROP}·"))
    assert body["kpi"]["candidates"] >= 3
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(encoding="utf-8")
    assert 'data-sample-cat="crop_stage"' in template
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    for token in ('data-sample-act="promote"', 'data-sample-act="device"', 'data-sample-act="reject"'):
        assert token in js
