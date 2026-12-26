"""Gate 20J：「样本与识别」Tab 瘦身去伪 + 打通蓝图模式自进化真闭环。

覆盖：
  1. 蓝图引擎 sow_empty 确认成功回执后触发 commit_verified_seed（写设备模板 + crop_seed 候选）；
     关闭 auto_collect 时不提交；
  2. promote_to_global 后原候选行状态置为 promoted，待审候选 KPI 立刻下降；
  3. icon_patches 支持按 params_json.key 匹配（中文展示名 + 英文 key）；
  4. 手动采集播种图标（/api/v1/calibrate/seed/save）立即登记 user active 样本并热命中；
  5. 蓝图持久化路径规范单层 + 旧双重嵌套路径自动读取并迁移；
  6. 前端静态契约：死开关/自动转正/预览入口已移除，文案诚实化，零硬编码 hex。
"""
from __future__ import annotations

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw
from sfa_web import calibration, db
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
LAYOUT = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
GRID_20 = [(row, col) for row in range(5) for col in range(4)]
LOCKED_4 = [(5, col) for col in range(4)]
NOW = 1_800_000_000.0


def _png(size=(80, 90), color=(120, 60, 200)) -> str:
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _seed_user(email: str) -> int:
    return int(db.ex(
        "INSERT INTO users(email, role, status, nickname, created_at)"
        " VALUES (?, 'admin', 'active', '测试用户', ?)", (email, db.now())))


class _Vision:
    def __init__(self, frame, tmp_path):
        self._frame = frame
        self.grid = [tuple(cell) for cell in GRID_20]
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None
        self.seedbar = True
        self.seedbar_positions = SimpleNamespace(path=Path(tmp_path) / "positions.json")

    def bgr(self, image):
        return self._frame

    def seedbar_visible(self, image, normalized_frame=None):
        return bool(self.seedbar)

    def overlay_scores(self, image, normalized_frame=None):
        return (0.0, 0.9 if self.seedbar else 0.0)


class _BlueprintRunner:
    """只驱动 Stage 3 的最小替身：已开栏 → crop_position（挂 L2 候选）→ 连播至收起。"""

    def __init__(self, tmp_path, *, user_id=0, crop_name="新作物测试", close_after=20):
        self.data = Path(tmp_path)
        self.owner_user_id = user_id
        self.crop_name = crop_name
        self.minutes = 10
        self.logs = []
        self.log = self.logs.append
        self.phase = "idle"
        self.observed_maturity_at = None
        self._blueprint_remaining_seconds = None
        self._last_probe_remaining = None
        self._l2_seed_candidate = None
        self._ui_heal = {}
        self.sent = 0
        self.close_after = close_after
        self.device = SimpleNamespace(device="dev-1", verified_fingerprint="fp-20j",
                                      screen_size=(852, 1920))
        frame = np.zeros((1920, 852, 3), np.uint8)
        frame[:, :] = (15, 130, 130)
        self.vision = _Vision(frame, tmp_path)
        self.last_image = Image.new("RGB", (852, 1920), (30, 60, 30))
        self._seq = 0
        self._quiet_at = None

    def transition_screenshot(self, *args, **kwargs):
        self._seq += 1
        self.last_image = Image.new("RGB", (852, 1920), (30, 60, (30 + self._seq) % 200))
        return self.last_image

    screenshot = transition_screenshot

    def wait(self, seconds):
        return None

    def confirm_seed(self, image):
        return None

    def crop_position(self, image):
        point = (430, 1700)
        self._l2_seed_candidate = {
            "crop": self.crop_name, "point": point,
            "box": (390, 1655, 470, 1745), "source": "ocr",
            "text": self.crop_name, "similarity": 1.0,
        }
        self.vision.seedbar = True
        return point, image

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        self.sent += int(count)
        if self.sent >= self.close_after:
            self.vision.seedbar = False
        self.last_image = self.transition_screenshot()
        return int(count)

    def live_setting(self, key, default=None):
        return default

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}

    def _say(self, *args, **kwargs):
        pass


def _blueprint_all_empty():
    cells = []
    for index in range(24):
        row, col = divmod(index, 4)
        center = LAYOUT.point(row, col)
        cells.append(be.BlueprintCell(index=index, row=row, col=col,
                                      center=(int(center[0]), int(center[1])),
                                      state="locked" if (row, col) in LOCKED_4 else "empty"))
    return be.Blueprint(cells=cells, identity="fp-20j", updated_at=NOW, source="local")


# ================================================================ 1) 蓝图 L2 种子提交
def test_blueprint_sow_success_commits_l2_candidate(env, tmp_path):
    uid = _seed_user("g20j-bp@example.com")
    sample_registry.update_policy({"sample_auto_collect_enabled": True,
                                   "farm_engine_mode": "blueprint"})
    runner = _BlueprintRunner(tmp_path, user_id=uid, crop_name="蓝色新星测试")
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    blueprint = _blueprint_all_empty()
    engine.sow_empty(runner.last_image, blueprint, image_is_fresh=True)

    assert runner.sent == 20
    row = db.q1("SELECT * FROM sample_assets WHERE category='crop_seed' AND name=? AND scope='user'",
                ("蓝色新星测试",))
    assert row is not None, "蓝图 sow 成功回执后必须登记 crop_seed 候选"
    assert row["status"] == "candidate" and row["source"] == "ocr"
    assert row["owner_user_id"] == uid
    assert sample_registry.resolve_file_path(row["file_path"]).is_file()
    assert runner._l2_seed_candidate is None, "提交后必须清空待提交候选避免下一轮重复"
    # 设备级模板已落盘，下一轮 L1 可直接命中
    assert (Path(tmp_path) / "positions-fp-20j.png").exists() or list(
        Path(tmp_path).glob("positions-*.png")), "设备级模板应已写入"
    assert any("自动采集" in line or "待审候选" in line for line in runner.logs), runner.logs


def test_blueprint_sow_skips_commit_when_auto_collect_off(env, tmp_path):
    uid = _seed_user("g20j-bp2@example.com")
    sample_registry.update_policy({"sample_auto_collect_enabled": False})
    runner = _BlueprintRunner(tmp_path, user_id=uid, crop_name="禁用采集作物")
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    engine.sow_empty(runner.last_image, _blueprint_all_empty(), image_is_fresh=True)
    assert runner.sent == 20
    assert db.q1("SELECT id FROM sample_assets WHERE name=?", ("禁用采集作物",)) is None
    assert runner._l2_seed_candidate is None


# ================================================================ 2) 转正自动归档原候选
def test_promote_to_global_marks_original_candidate_promoted(env):
    uid = _seed_user("g20j-promote@example.com")
    record = sample_registry.register_auto_candidate(
        category="crop_seed", name="待转正候选", image_base64=_png(), source="ocr",
        user_id=uid, threshold=0.95)
    assert record["status"] == "candidate"
    assert sample_registry.kpi_counts()["candidates"] >= 1

    promoted = sample_registry.promote_to_global(int(record["id"]), actor_id=1)
    assert promoted["scope"] == "global" and promoted["status"] == "active"
    original = sample_registry.get_sample(int(record["id"]))
    assert original is not None and original["status"] == "promoted"
    assert sample_registry.kpi_counts()["candidates"] == 0
    # 再次查询候选列表不再包含原候选
    rows = sample_registry.list_samples(status="candidate")
    assert all(item["id"] != int(record["id"]) for item in rows)


# ================================================================ 3) 控件补丁按 key 匹配
def test_icon_patches_matches_params_key_with_chinese_name(env):
    record = sample_registry.create_or_replace_sample(
        category="global_ui", name="花园 · 前往星空", image_base64=_png((60, 160), (20, 200, 40)),
        scope="global", status="active", source="capture", threshold=0.88,
        params={"key": "go_space", "label": "花园 · 前往星空"})
    assert record["id"]
    patches = sample_registry.icon_patches("global_ui", "go_space")
    assert len(patches) == 1 and patches[0].shape[0] == 160
    # 内置样本仍不进入补丁列表
    sample_registry.sync_catalog()
    assert sample_registry.icon_patches("global_ui", "basket") == []


# ================================================================ 4) 手动采集热生效
def test_manual_seed_capture_registers_user_sample_hot(env, client, helpers):
    helpers.register(client, "g20j-seed@example.com")
    db.ex("UPDATE users SET role='admin' WHERE email=?", ("g20j-seed@example.com",))
    uid = helpers.user_id("g20j-seed@example.com")
    helpers.login_as(client, "g20j-seed@example.com")

    sample_registry.sync_catalog()
    overlay = Image.new("RGB", (852, 1920), (240, 240, 240))
    draw = ImageDraw.Draw(overlay)
    draw.rectangle((350, 1630, 450, 1740), fill=(200, 30, 30))
    session = calibration.create(uid, "seed", overlay)

    response = client.post("/api/v1/calibrate/seed/save",
                           json={"session_id": session.id, "x": 400, "y": 1685,
                                 "crop": "黄色时光珀"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"], body
    assert body.get("sample") and body["sample"]["scope"] == "user"
    assert body["sample"]["status"] == "active"

    info = sample_registry.resolve_seed_template_info(uid, "黄色时光珀", "黄色时光珀")
    assert info["source"] == "user_sample", info
    assert "samples" in info["path"] and Path(info["path"]).is_file()
    assert body["sample"]["id"] == info["sample_id"]


# ================================================================ 5) 蓝图路径单层化 + 迁移
def test_blueprint_path_single_layer_and_legacy_migration(env, tmp_path):
    base = tmp_path / "users" / "7"
    canonical = be.blueprint_path(base, 7, "fp-20j")
    assert canonical == base / "farm_blueprint_fp-20j.json"
    # 非用户目录调用的旧契约仍成立（不破坏既有单测）
    assert be.blueprint_path(tmp_path, 7, "fp-20j") == (
        tmp_path / "users" / "7" / "farm_blueprint_fp-20j.json")

    blueprint = _blueprint_all_empty()
    legacy = base / "users" / "7" / "farm_blueprint_fp-20j.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    blueprint.save(legacy)
    assert legacy.is_file()

    loaded = be.load_blueprint(base, 7, "fp-20j")
    assert loaded is not None and len(loaded.cells) == 24
    assert canonical.is_file(), "旧嵌套路径读取后应平滑迁移到规范单层路径"
    assert not legacy.exists()
    # 规范路径再次保存直接命中
    saved = blueprint.save(be.blueprint_path(base, 7, "fp-20j"))
    assert saved == canonical and canonical.is_file()


# ================================================================ 6) 前端静态契约
def test_frontend_cleanup_contracts():
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(encoding="utf-8")
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")

    # 死开关 / 自动转正 / 旧预览入口全部移除
    for gone in ("s-grid-model-default", "s-promote-manual", "s-promote-auto",
                 "s-auto-promote-hits", "btnSamplePreviews", "连续验证命中",
                 "默认开启地块视觉补识别"):
        assert gone not in template, f"_settings_samples.html 仍残留 {gone}"
    for gone in ("s-grid-model-default", "s-promote-manual", "s-promote-auto",
                 "s-auto-promote-hits", "btnSamplePreviews", "farm_grid_model_beta_default",
                 "sample_auto_promote_mode", "sample_auto_promote_hits"):
        assert gone not in js, f"samples.js 仍残留 {gone}"
    assert "同时支持只读旧字段" in template or "管理员人工审核" in template

    # 文案诚实化：重新检测地块 → 地块识别诊断（只读）+ 需任务运行中
    assert 'id="btnSampleRedetect"' in template and "地块识别诊断" in template
    assert "重新检测地块" not in template
    assert "未修改标定" in js
    assert "地块位置已更新" not in js
    assert "需任务运行中" in template or "任务运行中" in template

    # 样本详情生效范围徽章
    assert "运行期生效" in js and "仅归档参考" in js
    match = css[css.rfind(".badge.live"):]
    assert ".badge.live" in css and ".badge.archive" in css
    assert "#" not in match.split("}")[0], "徽章样式不得硬编码 hex"
    assert "var(--" in match.split("}")[0]
