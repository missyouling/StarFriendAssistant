"""Gate 17B：设置页 5 处视觉与交互精修 + farm_core 4 项 P0 提质 + tconn E000004 短退避重试。

覆盖：
  Part A
    1. 设置页账号 Tab 4 张卡片 DOM 闭合（修复三卡粘连重叠）；
    2. 「邮件通知」发信通道真实状态（普通用户 / 管理员都能拿到，不再卡在读取中）+ 行内管理员链接；
    3. html / body 统一 --canvas 背景，消除短页面底部双色断层；「注册与邀请」摘要删除残留并发；
    4. 运行环境可编辑表单去重（并发/避让/站点名等只在「生效来源对照」只读展示）、
       徽章做减法（无满屏「即时生效」绿标）、长说明收成 ? 悬浮提示 + 单行变量名、
       空白橙色警示框默认隐藏且仅在拿到可复制片段时展示；
  Part B
    P0-1 导航快判短路（verify_open_layout 通过即返回 garden）与失败自动回退原全屏匹配；
    P0-2 已校准网格快路径不再依赖 native_out_streak，原生偶发成功后仍直接复用；
    P0-3 save_detected_grid 指纹幂等跳过重复写盘 + 集合一致时不再 force=True 二次全检；
    P0-4 截图分段耗时（拍照/传回/解码）写入运行日志；
    P0-5 tconn 成功后 echo ok 首次报 E000004 / need connect-key 经 0.8s→1.5s 短退避复检通过。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from sfa_web import config, db, notifier, security, system_settings
from sfa_web.adapter import core, grid_guard
from sfa_web.adapter import device as device_module
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.device import Device
from sfa_web.farm_core import farm_board
from sfa_web.services import runtime_env

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _insert_user(email: str = "g17b-user@example.com", *, role: str = "user",
                 initial_admin: int = 0) -> int:
    stamp = db.now()
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, ?, 'active', '花花', ?, ?, ?, '', 'any', '', ?)",
        (email, role, initial_admin, config.get().disclaimer_version, stamp, stamp, stamp)))


def _client_as(app, user_id: int):
    from fastapi.testclient import TestClient

    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return client


# ================================================================ Part A：设置页静态契约
def test_account_tab_cards_are_closed_independently():
    """Gate 17B：账号 Tab 三张抽屉卡片不得相互嵌套（粘连重叠的根因是 debugCard 少闭合一层）。"""
    html = _text(TEMPLATES / "settings.html")
    pairs = (('id="accountCard"', 'id="debugCard"'),
             ('id="debugCard"', 'id="displayCard"'),
             ('id="displayCard"', 'id="notifyCard"'))
    for start, end in pairs:
        segment = html[html.index(start):html.index(end)]
        assert segment.count("<div") == segment.count("</div>"), f"{start} 卡片 DOM 未闭合"


def test_notify_channel_inline_link_and_no_reading_placeholder():
    html = _text(TEMPLATES / "settings.html")
    js = _text(STATIC / "settings.js")
    segment = html[html.index('id="notifyChannelState"'):html.index("notify-smtp-hint")]
    assert 'id="notifySmtpLink"' in segment and "inline-pill" in segment
    assert "{% if is_admin %}" in segment, "配置发信通道入口必须仅管理员可见"
    assert "settings-action-row" not in segment, "配置发信通道按钮必须收进同一行，不再单独占一行"
    assert "读取中" not in segment
    # 普通用户与管理员共用一套渲染逻辑
    assert "function paintNotifyChannel" in js
    assert "paintNotifyChannel(d.smtp" in js
    assert "paintNotifyChannel({" in js
    assert "已配置" in js and "未配置" in js


def test_canvas_background_unified_and_policy_summary_cleaned():
    css = _text(STATIC / "app.css")
    js = _text(STATIC / "settings.js")
    assert "html { background: var(--canvas); }" in css
    assert "min-height: 100vh" in css and "background: var(--canvas)" in css
    assert "· 并发 " not in js, "「注册与邀请」摘要必须删除残留的并发信息"
    # 并发摘要仍只归属「并发与调度」卡片
    assert "并发与调度" in _text(TEMPLATES / "settings.html")
    assert "'并发 ' + (s.max_parallel_tasks || 20)" in js


def test_env_form_badge_slimming_and_hidden_warn_box():
    js = _text(STATIC / "settings.js")
    css = _text(STATIC / "app.css")
    # 徽章做减法：即时生效不再贴绿色药丸，仅保留特殊/高风险轻量标签
    assert "'即时生效'" not in js
    assert "需重启容器" not in js
    assert "需同步 frps" in js and "谨慎" in js
    # 长说明收敛为 ? 悬浮提示 + 单行变量名
    assert "env-q" in js and "env-key" in js
    assert "esc(it.hint) : '')" not in js
    # 空白橙色警示框：默认隐藏 + 仅在拿到可复制片段时展示
    assert ".foot-warn[hidden] { display: none; }" in css
    assert "if (!info || info.consistent || !snippet)" in js
    assert "ENV_FRP_POOL_KEYS" in js and "scheduleEnvFrpsCheck" in js


# ================================================================ Part A：运行环境去重（后端）
def test_runtime_env_editable_form_deduped(env, monkeypatch, tmp_path):
    monkeypatch.setenv("SFA_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("SFA_FRPS_TOML", str(tmp_path / "frps.toml"))
    (tmp_path / "frps.toml").write_text("allowPorts = [{ start = 10150, end = 10152 }]\n",
                                        encoding="utf-8")
    data = runtime_env.snapshot()
    editable = {item["key"] for group in data["groups"] for item in group["items"]}
    removed = ("SFA_APP_NAME", "SFA_PUBLIC_URL", "SFA_MAX_TASKS", "SFA_MAX_PARALLEL",
               "SFA_MIN_PARALLEL", "SFA_WAKE_JITTER_SECONDS", "SFA_USER_BUSY_DEFER_SECONDS")
    for key in removed:
        assert key not in editable, f"{key} 已在专属卡片配置，不得出现在可热改表单"
    for key in ("SFA_FRP_SERVER", "SFA_FRP_SERVER_PORT", "SFA_FRP_PORT_START", "SFA_FRP_PORT_END",
                "SFA_FRP_TLS_FORCE", "SFA_FRP_PROBE_TIMEOUT", "SFA_FRP_HELPER_URL",
                "SFA_TICKET_TTL", "SFA_CODE_TTL", "SFA_CODE_COOLDOWN", "SFA_SESSION_MAX_AGE",
                "SFA_DISCLAIMER_VERSION", "SFA_UDID_WHITELIST"):
        assert key in editable, f"{key} 属于底层专属项，应保留在可热改表单"
    # 去重项仅在「生效来源对照」只读展示
    sources = {row["env"] for row in data["sources"]}
    for key in removed:
        assert key in sources, f"{key} 必须在生效来源对照中只读展示"
    basis = {item["key"] for group in data["baseline"] for item in group["items"]}
    for key in removed:
        assert key not in basis
    # 环境未显式设置时回显默认值，整表预检/保存不会因空字符串被判必填失败
    items = {item["key"]: item for group in data["groups"] for item in group["items"]}
    assert items["SFA_FRP_PROBE_TIMEOUT"]["value"] == "1.0"
    # 重复写入口已关闭：这些键不再接受 PATCH / 预检
    with pytest.raises(runtime_env.RuntimeEnvError) as err:
        runtime_env.precheck({"SFA_APP_NAME": "重复入口"})
    assert err.value.status == 400 and "未注册" in str(err.value)
    with pytest.raises(runtime_env.RuntimeEnvError):
        runtime_env.precheck({"SFA_MAX_PARALLEL": "30"})


def test_deprecated_env_rows_disappear_once_cleaned(env, monkeypatch, tmp_path):
    """Part C：3 个废弃 .env 键清理后，只读基线不再出现标红废弃项；仍有残留时继续提醒。"""
    monkeypatch.setenv("SFA_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("SFA_FRPS_TOML", str(tmp_path / "frps.toml"))
    for key in ("SFA_ADMIN_EMAILS", "SFA_DEV_FIXED_CODE", "SFA_DEV_FIXED_CODE_EMAILS"):
        monkeypatch.delenv(key, raising=False)

    def baseline_keys() -> set[str]:
        return {item["key"] for group in runtime_env.snapshot()["baseline"] for item in group["items"]}

    assert not ({"SFA_ADMIN_EMAILS", "SFA_DEV_FIXED_CODE", "SFA_DEV_FIXED_CODE_EMAILS"}
                & baseline_keys())
    monkeypatch.setenv("SFA_ADMIN_EMAILS", "legacy@example.com")
    assert "SFA_ADMIN_EMAILS" in baseline_keys()


def test_user_settings_returns_smtp_channel_state(env, client, monkeypatch):
    """普通用户展开「邮件通知」必须看到真实发信通道状态，而不是卡在「读取中…」。"""
    user_id = _insert_user()
    normal_c = _client_as(client.app, user_id)
    # 未配置
    monkeypatch.setattr(notifier, "smtp_ready", lambda: False)
    body = normal_c.get("/api/v1/settings/user").json()
    assert body["ok"] is True
    assert body["smtp"] == {"ready": False, "host": "", "port": 0}
    assert body["smtp_ready"] is False

    # 已配置（DB 系统设置）→ 回显主机与端口（绝不含凭据）
    monkeypatch.setattr(notifier, "smtp_ready", lambda: True)
    monkeypatch.setattr(system_settings, "smtp_settings",
                        lambda: {"host": "smtp.tinkmail.me", "port": 465, "enabled": True})
    body2 = normal_c.get("/api/v1/settings/user").json()
    assert body2["smtp"] == {"ready": True, "host": "smtp.tinkmail.me", "port": 465}
    assert set(body2["smtp"]) == {"ready", "host", "port"}, "发信通道状态绝不含任何凭据字段"
    dumped = json.dumps(body2, ensure_ascii=False)
    assert "smtp_password" not in body2 and "smtp_pass" not in dumped


# ================================================================ Part B P0-1：导航快判短路
class _StaticDevice:
    device = "127.0.0.1:10002"
    screen_size = (1280, 2832)
    last_screenshot_timing = None

    def __init__(self, image):
        self.image = image

    def screenshot(self, *args, **kwargs):
        return self.image

    def foreground_bundles(self):
        return {"com.atomicservice.6917586830203553346"}

    def page_positions(self, page):
        return SimpleNamespace(values={})

    def farm_outfit_positions(self):
        return None


def _garden_runner(tmp_path: Path, image: Image.Image, logs: list[str]):
    farm = core.load("farm")
    runner = farm.FarmRunner(
        _StaticDevice(image), core.farm_assets(), tmp_path, "黄色向日葵", 1, "",
        threading.Event(), logs.append, click_interval=0.6, auto_open=False,
        device_batch=True, settings_provider=lambda: {"slow_mode": False, "grid_model_beta": False},
    )
    runner.last_image = image
    runner.vision._normalization_image = image
    return runner


def _layout():
    return farm_board.BoardLayout(520.0, 1127.0, 90.0, 42.0)


def test_garden_page_shortcut_skips_navigation_matching(monkeypatch, tmp_path):
    farm_mod = core.load("farm")
    image = Image.new("RGB", (852, 1920), (12, 34, 56))
    logs: list[str] = []
    runner = _garden_runner(tmp_path, image, logs)
    runner.vision.verified_garden_frame = (image, _layout())

    checked = {"n": 0}

    def fake_verify(frame, candidate, confirmed=False):
        checked["n"] += 1
        return True

    monkeypatch.setattr(farm_mod, "verify_open_layout", fake_verify)
    nav_calls: list[str] = []
    runner.navigation = lambda frame, name: (nav_calls.append(name), (0.0, None))[1]

    page, score, point = runner.garden_page(image)
    assert page == "garden" and score == 1.0 and point is None
    assert checked["n"] == 1, "快判应只调用一次 verify_open_layout"
    assert nav_calls == [], "快判通过时不得再执行任何全屏多尺度导航模板匹配"


def test_garden_page_uses_calibrated_grid_for_shortcut(monkeypatch, tmp_path):
    farm_mod = core.load("farm")
    image = Image.new("RGB", (852, 1920), (12, 34, 56))
    logs: list[str] = []
    runner = _garden_runner(tmp_path, image, logs)
    runner.vision.verified_garden_frame = None
    runner.vision.calibrated_board = farm_board.CalibratedBoard(_layout(), 0, 0, 100, 40)
    monkeypatch.setattr(farm_mod, "verify_open_layout", lambda *a, **k: True)
    nav_calls: list[str] = []
    runner.navigation = lambda frame, name: (nav_calls.append(name), (0.0, None))[1]

    page, _score, _point = runner.garden_page(image)
    assert page == "garden"
    assert nav_calls == []


def test_garden_page_falls_back_to_full_navigation_when_shortcut_fails(monkeypatch, tmp_path):
    farm_mod = core.load("farm")
    image = Image.new("RGB", (852, 1920), (12, 34, 56))
    logs: list[str] = []
    runner = _garden_runner(tmp_path, image, logs)
    runner.vision.verified_garden_frame = (image, _layout())
    monkeypatch.setattr(farm_mod, "verify_open_layout", lambda *a, **k: False)
    nav_calls: list[str] = []

    def fake_nav(frame, name):
        nav_calls.append(name)
        return (0.93, (10, 10)) if name == "go_space" else (0.10, None)

    runner.navigation = fake_nav
    page, score, point = runner.garden_page(image)
    assert page == "garden" and score == pytest.approx(0.93) and point == (10, 10)
    assert nav_calls == ["go_space", "return_garden"], "快判失败必须无缝回退原全屏匹配路径"


# ================================================================ Part B P0-2：已校准网格快路径
def _guard_runner(monkeypatch, board, *, native_result):
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    calls = {"native": 0}

    class _Vision:
        verified_garden_frame = None

        def bgr(self, img):
            return frame

        def board_layout(self, img, force=False, normalized_frame=None):
            calls["native"] += 1
            return native_result(img)

        def track_confirmed_layout(self, fr, prev):
            return None

        def remember_verified_frame(self, img, chosen):
            self.verified_garden_frame = (img, chosen)

    vision = _Vision()
    runner = SimpleNamespace(vision=vision)
    logs: list[str] = []
    state = {"verified": False}
    monkeypatch.setattr(grid_guard, "_board_module", lambda: SimpleNamespace(
        BoardLayout=farm_board.BoardLayout,
        board_centers_are_safe=farm_board.board_centers_are_safe,
        verify_open_layout=lambda fr, lay, confirmed=False: state["verified"],
    ))
    positions = SimpleNamespace(values={"confirmed_board": list(board)})
    assert grid_guard.apply(runner, positions, logs.append) is True
    return vision, image, calls, logs, state


def test_grid_guard_fast_path_reused_after_native_success(monkeypatch):
    board = [520.0, 1127.0, 90.0, 42.0]
    layout = farm_board.BoardLayout(*board, manual=True)

    def native(img):
        return layout

    vision, image, calls, logs, state = _guard_runner(monkeypatch, board, native_result=native)
    # 首次快判未通过 → 原生全量定位（成功一次，旧实现会把 native_out_streak 清零）
    assert vision.board_layout(image) == layout
    assert calls["native"] == 1
    # 之后当前帧 verify_open_layout 通过 → 直接复用已校准网格，不再反复先跑原生
    state["verified"] = True
    assert vision.board_layout(image) == layout
    assert calls["native"] == 1, "已校准网格校验通过时必须直接复用，不得再调用原生全量重算"
    # 校验失配 → 自动回退原生
    state["verified"] = False
    assert vision.board_layout(image) == layout
    assert calls["native"] == 2
    assert any("已校准网格静态对齐校验通过" in line for line in logs)


def test_grid_guard_fast_path_falls_back_to_calibrated_when_native_fails(monkeypatch):
    board = [520.0, 1127.0, 90.0, 42.0]
    layout = farm_board.BoardLayout(*board, manual=True)
    farm_mod = core.load("farm")

    def native(img):
        raise farm_mod.GardenPositionUnavailable("原生定位出屏")

    vision, image, calls, logs, state = _guard_runner(monkeypatch, board, native_result=native)
    # Gate 20E-Hotfix2：当前帧接缝/露土校验未通过时，已校准网格不再被盲信（防点击落空），
    # 改为抛 GardenViewportUnsafe 交由 main 复位视角（前往星空→返回花园）。
    with pytest.raises(Exception) as caught:
        vision.board_layout(image)
    assert type(caught.value).__name__ == "GardenViewportUnsafe"
    assert calls["native"] == 1
    assert any("已校准网格未通过当前帧接缝/露土校验" in line for line in logs)
    # 快判通过后直接复用已校准网格，不再走原生
    state["verified"] = True
    assert vision.board_layout(image) == layout
    assert calls["native"] == 1


# ================================================================ Part B P0-3：编号图幂等 + 去 force 重检
def _grid_saver(tmp_path: Path):
    farm = core.load("farm")
    saver = object.__new__(farm.FarmRunner)
    saver.data = tmp_path
    logs: list[str] = []
    saver.log = logs.append
    saver.device = SimpleNamespace(device="127.0.0.1:10002")
    layout_calls = {"n": 0}

    def board_layout(image):
        layout_calls["n"] += 1
        return _layout()

    saver.vision = SimpleNamespace(board_layout=board_layout)
    return saver, logs, layout_calls


def test_save_detected_grid_fingerprint_skips_repeated_writes(tmp_path):
    saver, logs, layout_calls = _grid_saver(tmp_path)
    image = Image.new("RGB", (1279, 2831), (20, 30, 40))
    plots = [(row, column) for row in range(4) for column in range(6)]

    first = saver.save_detected_grid(image, plots)
    assert first == [list(p) for p in plots]
    marked = tmp_path / "farm_grid_detected.png"
    assert marked.is_file()
    assert layout_calls["n"] == 1
    logs_after_first = len(logs)

    # 同一 (identity, plots) → 指纹命中，跳过 LANCZOS 缩放与 PNG 写入
    second = saver.save_detected_grid(image, plots)
    assert second == first
    assert layout_calls["n"] == 1, "幂等命中不得再解析布局/重绘编号图"
    assert len(logs) == logs_after_first, "幂等命中不应重复刷「已检测并保存」日志"
    assert marked.is_file()

    # 地块集合变化 → 必须重新落盘
    saver.save_detected_grid(image, plots[:-1])
    assert layout_calls["n"] == 2
    assert len(logs) > logs_after_first


def test_resume_equal_daily_grid_skips_force_recheck(monkeypatch, tmp_path):
    image = Image.new("RGB", (852, 1920), (1, 2, 3))
    vision = SimpleNamespace(grid=None)
    calls: dict[str, object] = {}

    def save_detected_grid(img, plots, layout=None):
        calls["plots"] = [tuple(p) for p in plots]
        calls["image"] = img
        return [list(p) for p in plots]

    runner = SimpleNamespace(save_detected_grid=save_detected_grid)
    logs: list[str] = []
    old_set = {(0, 0), (0, 1), (1, 0)}
    result = runner_module.resume_equal_daily_grid(runner, vision, image, old_set, logs.append)
    assert result is image
    assert calls["plots"] == sorted(old_set)
    assert calls["image"] is image
    assert vision.grid == sorted(old_set)
    assert any("集合一致" in line for line in logs)

    # 静态契约：集合一致分支直接 return，不再走到 raw_detect_daily(force=True)
    src = _text(WEB / "adapter" / "runner.py")
    equal_idx = src.index("return resume_equal_daily_grid(")
    force_idx = src.index("return raw_detect_daily(image, force=True)")
    assert equal_idx < force_idx
    # 子集（被作物遮挡）分支仍保留 force 重检兜底
    assert src.count("return raw_detect_daily(image, force=True)") == 1


# ================================================================ Part B P0-4：截图耗时观测日志
def test_screenshot_logs_device_timing_breakdown(tmp_path):
    image = Image.new("RGB", (1280, 2832), (30, 40, 50))
    logs: list[str] = []
    runner = _garden_runner(tmp_path, image, logs)
    runner.device.last_screenshot_timing = "手机截图 120、传回 340、解码 210 毫秒"
    shot = runner.screenshot()
    assert shot.size == (1280, 2832)
    assert any("截图分段耗时：手机截图 120、传回 340、解码 210 毫秒" in line for line in logs)
    # 源码契约：观测日志必须引用设备层的 last_screenshot_timing
    assert "last_screenshot_timing" in _text(WEB / "farm_core" / "farm.py")


# ================================================================ Part B P0-5：tconn 后瞬态 E000004 短退避
class _ProbeDevice(Device):
    """只替换 command 的假设备：验证 tconn 成功后的通道探针短退避复检。"""

    def __init__(self, script):
        self.address = "127.0.0.1:10002"
        self.target = None
        self.screen_size = None
        self._page_positions = {}
        self.script = list(script)
        self.calls: list[tuple] = []
        self.notes: list[str] = []

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def _note(self, text: str) -> None:
        self.notes.append(text)

    def _interrupted(self) -> bool:
        return False


def test_channel_short_backoff_constants():
    assert device_module.CHANNEL_SHORT_BACKOFF == (0.8, 1.5)
    assert len(device_module.CHANNEL_SHORT_BACKOFF) == 2
    assert device_module._needs_connect_key("ExecuteCommand need connect-key?")
    assert not device_module._needs_connect_key("ok")


def test_connect_recovers_from_transient_e000004_after_tconn(monkeypatch):
    monkeypatch.setattr(device_module, "CHANNEL_SHORT_BACKOFF", (0.0, 0.0))
    err = RuntimeError("hdc 命令失败（rc=0，cmd=shell echo ok，"
                       "stdout=[E000004]:The communication channel is being established，"
                       "stderr=<空>）")
    device = _ProbeDevice([
        "",             # tconn 成功
        err,            # 紧跟的 echo ok 首次 E000004
        "ok",           # 短退避复检通过 → 平滑放行
        "127.0.0.1:10002",
    ])
    assert device.connect(verify_screenshot=False) == "127.0.0.1:10002"
    kinds = [call[0] for call in device.calls]
    assert kinds.count("tconn") == 1, "短退避复检不得反复重打 tconn"
    probes = [call for call in device.calls if call[:3] == ("shell", "echo", "ok")]
    assert len(probes) == 2
    assert any("tconn 已成功但通道瞬态未就绪" in note for note in device.notes)


def test_connect_recovers_from_transient_need_connect_key_after_tconn(monkeypatch):
    monkeypatch.setattr(device_module, "CHANNEL_SHORT_BACKOFF", (0.0, 0.0))
    err = RuntimeError("hdc 命令失败（rc=0，cmd=shell echo ok，"
                       "stdout=[Fail]ExecuteCommand need connect-key?，stderr=<空>）")
    device = _ProbeDevice([
        "[Info]Connect OK",
        err,            # 第一次探针 need connect-key
        err,            # 第二次仍 transient
        "ok",           # 复检通过
        "127.0.0.1:10002",
    ])
    assert device.connect(verify_screenshot=False) == "127.0.0.1:10002"
    kinds = [call[0] for call in device.calls]
    assert kinds.count("tconn") == 1
    probes = [call for call in device.calls if call[:3] == ("shell", "echo", "ok")]
    assert len(probes) == 3
    assert any("need connect-key" in note for note in device.notes)
