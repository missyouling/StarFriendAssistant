"""Gate 22A-fix2：对照 origin/main 修复好友采集实机链路 + 好友采集移回侧边栏独立页。

覆盖：
  1. 全仓库（sfa_web 非测试代码）无 `keyEvent "2"` 数字键码残留，退出路径符合 HDC 白名单；
  2. 等待窗刚唤醒先确认自己花园（延迟 2 秒重试），不再立即误判 entry_not_found；
  3. 「好友」入口点击后帧差 < 5 微调重试 1 次（上移 35px）；
  4. 好友列表白字高光掩码 OCR 兜底命中（模板与常规 OCR 全失败时）；
  5. 等待窗穿插失败退避冷却：error / entry_not_found / list_not_found / no_frame 结束后
     立即标记冷却 ≥ 10 分钟，request_start 与 runner 穿插循环均不再重醒重试；
  6. 侧边栏「好友采集」位于「自动种植」下方、`/app/collect` 独立渲染无「开始采集」按钮、
     高级设置位于页面底部、`/app/farm` 不再包含 `#collectSection`。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image
from sfa_web import db
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_collect_runner as fcr

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
ASSETS = WEB / "assets" / "friend"


def _insert_user(email: str) -> int:
    from sfa_web import config
    stamp = db.now()
    version = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, "user", f"用户-{email[:6]}", version, stamp, stamp, stamp)))
    return uid


# ================================================================ 1) 无 keyEvent "2" 残留
def test_gate22afix2_no_numeric_keyevent_in_source():
    offenders: list[str] = []
    for py in sorted(WEB.rglob("*.py")):
        if "/tests/" in py.as_posix() or py.as_posix().endswith("__pycache__.py"):
            continue
        text = py.read_text(encoding="utf-8")
        if 'keyEvent", "2"' in text or 'keyEvent", "2' in text:
            offenders.append(py.relative_to(ROOT).as_posix())
    assert offenders == [], f"仍存在数字键码 keyEvent 2：{offenders}"
    # 好友采集退出路径只允许 keyEvent Back（HDC 白名单 Back / Home / Power）
    harvest = (WEB / "farm_core" / "friend_harvest.py").read_text(encoding="utf-8")
    assert 'sender("keyEvent", "Back")' in harvest
    runner_js = (WEB / "services" / "friend_collect_runner.py").read_text(encoding="utf-8")
    assert 'self.device._input("keyEvent", "Back")' in runner_js


# ================================================================ 2) 引擎夹具（复用 22A 合成帧模式）
def _template(name: str) -> np.ndarray:
    return fh.load_template(ASSETS, name)


def _blank(color=(235, 240, 248), w: int = 630, h: int = 1422) -> np.ndarray:
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :] = color
    return frame


def _paste(frame: np.ndarray, template: np.ndarray, x: int, y: int) -> None:
    th, tw = template.shape[:2]
    frame[y:y + th, x:x + tw] = template


def _own_garden_frame() -> np.ndarray:
    frame = _blank((230, 240, 230))
    _paste(frame, _template("friends_button"), 540, 1300)
    return frame


def _list_frame(with_scissors: bool = True) -> np.ndarray:
    frame = _blank((240, 236, 228))
    _paste(frame, _template("list_title"), 40, 160)
    if with_scissors:
        _paste(frame, _template("list_scissors"), 90, 420)
    return frame


class _FakeEngine:
    def __init__(self, frames, ocr=None, wait_calls=None):
        self.frames = list(frames)
        self.index = 0
        self.clicks: list[tuple[int, int]] = []
        self.back_calls: list[tuple] = []
        self.ocr = dict(ocr or {})
        self.wait_calls = wait_calls if wait_calls is not None else []
        self.runner = SimpleNamespace(device=SimpleNamespace(
            recognize=self._recognize, _input=self._input))

    def _screenshot(self):
        idx = min(self.index, len(self.frames) - 1)
        self.index += 1
        return Image.fromarray(cv2.cvtColor(self.frames[idx], cv2.COLOR_BGR2RGB))

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _wait(self, seconds):
        self.wait_calls.append(round(float(seconds), 2))

    def _back(self):
        self.back_calls.append(("engine_back",))

    def _recognize(self, image, name, language="chi_sim+eng", psm="6", **kw):
        for key, value in self.ocr.items():
            if name.startswith(key):
                return value
        return ""

    def _input(self, *args):
        self.back_calls.append(args)
        return ""


def _harvester(uid: int, engine: _FakeEngine, logs: list[str]) -> fh.FriendHarvester:
    return fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid),
        service=SimpleNamespace(remaining_for=lambda user: 200,
                                record_visit=lambda *a, **k: {}),
        assets_dir=ASSETS, log=logs.append)


# ================================================================ 3) 唤醒加载确认 + 入口微调重试
def test_gate22afix2_entry_wake_confirm_and_delta_retry(env):
    uid = _insert_user("g22afix2-entry@example.com")
    # 第 1 帧空白（刚唤醒还在加载），第 2 帧自己花园，第 3 帧（点击后帧差过小，同花园帧），
    # 第 4 帧好友列表 → 微调重试后成功打开列表
    logs: list[str] = []
    garden = _own_garden_frame()
    frames = [_blank(), garden, garden.copy(), _list_frame(), _list_frame(),
              _list_frame(), _list_frame(), _list_frame(), _list_frame()]
    # 手动目标清零 & 无剪刀列表结束：列表帧全部无剪刀 → list_end（须在构造 FakeEngine 前赋值）
    for _idx in range(3, len(frames)):
        frames[_idx] = _list_frame(with_scissors=False)
    wait_calls: list[float] = []
    engine = _FakeEngine(frames, wait_calls=wait_calls)
    harvester = _harvester(uid, engine, logs)
    result = harvester.run()
    assert result.stop_reason == "list_end", logs
    # 唤醒确认：入口未命中后等待 2 秒重试
    assert 2.0 in wait_calls, wait_calls
    # 点击入口后帧差 < 5 → 上移 35px 微调重试一次
    assert any("面板未打开" in line and "微调重试" in line for line in logs), logs
    entry_clicks = engine.clicks[:2]
    assert entry_clicks[0][1] - entry_clicks[1][1] == 35, engine.clicks
    # 点击后等待面板稳定 1.4s（≥1.2s）
    assert 1.4 in wait_calls


def test_gate22afix2_wake_retry_still_no_entry_returns_entry_not_found(env):
    uid = _insert_user("g22afix2-noentry@example.com")
    logs: list[str] = []
    engine = _FakeEngine([_blank(), _blank()])
    harvester = _harvester(uid, engine, logs)
    result = harvester.run()
    assert result.stop_reason == "entry_not_found"
    # 等待 2 秒确认过一次（星空加载窗口），不立即放弃
    assert 2.0 in engine.wait_calls


# ================================================================ 4) 白字高光掩码 OCR 兜底
def test_gate22afix2_list_white_mask_ocr_fallback(env):
    uid = _insert_user("g22afix2-mask@example.com")
    logs: list[str] = []
    # 列表帧无模板（空白底）→ 模板不命中；OCR 兜底返回「我的好友」关键词
    engine = _FakeEngine([_own_garden_frame(), _blank(), _blank()],
                         ocr={"friend_list_title_mask": "我的好友"})
    harvester = _harvester(uid, engine, logs)
    frame = engine.frames[1]
    assert harvester._is_list(frame) is True
    # 掩码 OCR 无命中 → 不确认
    engine2 = _FakeEngine([_own_garden_frame(), _blank(), _blank()],
                          ocr={"friend_list_title_mask": ""})
    harvester2 = _harvester(uid, engine2, logs)
    assert harvester2._is_list(frame) is False


# ================================================================ 5) 穿插失败退避冷却
def test_gate22afix2_failure_cooldown_blocks_rewake(env):
    uid = _insert_user("g22afix2-cooldown@example.com")
    fcr.reset_runtime(uid)
    # entry_not_found 结果触发冷却
    summary = {"ok": True, "visits": 0, "harvested": 0,
               "stop_reason": "entry_not_found", "mode": "waiting_window"}
    assert fcr.classify_result_cooldown(summary) is True
    fcr.set_failure_cooldown(uid, seconds=fcr.FAILURE_COOLDOWN_SECONDS)
    assert fcr.cooldown_remaining(uid) >= fcr.FAILURE_COOLDOWN_SECONDS - 1
    # 冷却内 request_start 直接拒绝，不再排队/唤醒
    class _Manager:
        def get(self, user_id):
            return None

        hdc_bin = "hdc"
        data_root = "/tmp"
    result = fcr.request_start(_Manager(), uid)
    assert result["started"] is False and result["reason"] == "failure_cooldown"
    # 冷却过期后恢复
    fcr.set_failure_cooldown(uid, seconds=-1)
    assert fcr.cooldown_remaining(uid) == 0.0
    # 成功轮次（completed）不触发冷却
    assert fcr.classify_result_cooldown(
        {"ok": True, "stop_reason": "completed"}) is False
    assert fcr.classify_result_cooldown({"ok": False, "stop_reason": "error"}) is True
    assert fcr.classify_result_cooldown({"ok": True, "stop_reason": "no_frame"}) is True
    assert fcr.classify_result_cooldown({"ok": True, "stop_reason": "list_not_found"}) is True


def test_gate22afix2_run_once_sets_cooldown_on_failure(env):
    uid = _insert_user("g22afix2-runonce@example.com")
    fcr.reset_runtime(uid)
    logs: list[str] = []
    engine = _FakeEngine([_blank(), _blank()])
    summary = fcr.run_once(uid, engine, engine.runner, mode="direct", log=logs.append)
    assert summary["stop_reason"] == "entry_not_found"
    assert fcr.cooldown_remaining(uid) > 0, logs
    assert any("分钟内不再自动穿插重试" in line for line in logs), logs
    fcr.reset_runtime(uid)


# ================================================================ 6) 页面结构契约
def test_gate22afix2_collect_page_structure(client):
    from fastapi.testclient import TestClient

    uid = _insert_user("g22afix2-ui@example.com")
    from sfa_web import security

    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    login = TestClient(client.app)
    login.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    html = login.get("/app/collect").text
    farm = login.get("/app/farm").text

    # 侧边栏：好友采集位于自动种植正下方、添加好友上方，无 P2 徽标
    rail = html[html.index('<aside class="rail"'):html.index("</aside>")]
    farm_pos = rail.index('href="/app/farm"')
    collect_pos = rail.index('href="/app/collect"')
    friends_pos = rail.index('href="/app/friends"')
    assert farm_pos < collect_pos < friends_pos
    assert "好友采集<span" not in rail

    # 独立页面：无开始采集按钮、无冗余提示语；高级设置位于流水之后（页面最底部）
    assert 'id="collectToggle"' not in html and "开始采集" not in html
    assert "自动策略单选生效，手动与自动严格互斥" not in html
    assert html.index('id="collectKpiGrid"') < html.index('id="collectModeTypeSeg"') \
        < html.index('id="collectLogsBody"') < html.index('id="collectAdvanced"')
    # /app/farm 不再包含融合卡片
    assert 'id="collectSection"' not in farm
    assert 'id="collectToggle"' not in farm
