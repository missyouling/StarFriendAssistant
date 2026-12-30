"""Gate 9C：更名「星空助手」+ Web 全站 UI 精修与设置页重构 + 自动保存 + 业务验证。

覆盖：
  1. 品牌更名「星空助手」与 favicon/侧栏 Logo 使用与 App 相同的 app_icon.png；
  2. 日志页复制按钮 + 移除诊断截图卡片；状态页心跳条加高 + 提示条置顶 + 并行上限展示；
     种植页提示条上移 + grid_model_beta / cloud_vlm_assist 两个新复选框；
  3. 设置页 3 标签（用户/系统/邀请码）+ 移除 DeepSeek 预设 + 去掉保存按钮改为自动保存 +
     输入框统一样式；自动保存接口（用户设置 + 管理员设置单字段 PATCH）；
  4. close_star_after_planting 严格语义：False 全程亮屏不关星空不熄屏（正反用例）；
  5. SMTP 业务链路：登录/注册验证码走数据库 system_settings 的 SMTP 配置；
  6. 云端视觉模型业务链路：cloud_vlm_assist 开关 + 智谱 glm-4v-flash 端到端 Mock 注入
     seedbar_calibration.propose_box；几何复核/新帧复核/未采纳不增补救护栏保留；
  7. grid_guard 快路径顺序与「原生定位出屏」不再刷屏；唤醒日志不重复打印；
  8. 手册同步。
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import numpy as np
import pytest
from PIL import Image
from sfa_web import db, farm_config, mailer, system_settings
from sfa_web.adapter import grid_guard
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
    return invite


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


# ================================================================ 1) 品牌与图标
def test_brand_renamed_to_xingkong_and_icon_synced(client, helpers):
    from sfa_web import config

    assert config.get().app_name == "星空助手"
    # 默认配置值（未设置 SFA_APP_NAME 环境变量）也必须是「星空助手」
    assert 'app_name: str = "星空助手"' in _text(ROOT / "sfa_web" / "config.py")
    assert '_str("SFA_APP_NAME", "星空助手")' in _text(ROOT / "sfa_web" / "config.py")
    # Gate 9E：Web 端为纯透明背景向日葵（512×512），App 端为半透明白底向日葵（1024×1024）
    web_path = ROOT / "sfa_web" / "static" / "app_icon.png"
    app_path = ROOT / "sfa_harmony" / "AppScope" / "resources" / "base" / "media" / "app_icon.png"
    web_icon = web_path.read_bytes()
    app_icon = app_path.read_bytes()
    assert len(web_icon) > 10000 and len(app_icon) > 10000
    with Image.open(web_path) as web_img, Image.open(app_path) as app_img:
        assert web_img.size == (512, 512) and web_img.mode == "RGBA"
        assert app_img.size == (1024, 1024) and app_img.mode == "RGBA"
        web_px = web_img.convert("RGBA")
        app_px = app_img.convert("RGBA")
        # Web 四角完全透明，主体不透明
        for xy in ((0, 0), (511, 0), (0, 511), (511, 511)):
            assert web_px.getpixel(xy)[3] == 0
        assert web_px.getpixel((256, 256))[3] > 200
        # App 四角为半透明白底 rgba(255,255,255,0.86) → alpha≈219
        for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
            r, g, b, a = app_px.getpixel(xy)
            assert (r, g, b) == (255, 255, 255) and 200 <= a <= 235
    # favicon 与侧栏 Logo 指向同一文件
    base = _template("base.html")
    assert '<link rel="icon" type="image/png" href="/static/app_icon.png' in base
    assert 'class="brand-logo" src="/static/app_icon.png' in base
    assert 'class="mark"' not in base
    css = _static("app.css")
    assert ".brand .brand-logo" in css and "linear-gradient(140deg, var(--gold), var(--accent))" not in css
    # 全站模板/脚本不再出现旧品牌名
    for path in list((ROOT / "sfa_web" / "templates").glob("*.html")) + [
            ROOT / "sfa_web" / "config.py", ROOT / "sfa_web" / "mailer.py",
            ROOT / "sfa_web" / "routes" / "console.py"]:
        assert "星友助手" not in path.read_text(encoding="utf-8"), f"{path.name} 仍含旧品牌名"
    # 登录页标题与侧栏品牌名
    login = client.get("/login").text
    assert "<title>登录 · 星空助手</title>" in login
    _register(client, helpers, "g9c-brand@example.com", bind=True)
    body = client.get("/app/status").text
    assert "星空助手" in body and "星友助手" not in body
    assert client.get("/static/app_icon.png").status_code == 200


# ================================================================ 2) 四页 UI 精修
def test_logs_page_copy_button_and_no_diag_card(client, helpers):
    _register(client, helpers, "g9c-logs@example.com", bind=True)
    body = client.get("/app/logs").text
    assert 'id="btn-log-copy"' in body and 'aria-label="复制全部日志"' in body
    assert 'id="log-copy-toast"' in body
    assert 'id="btn-log-pause"' in body and 'id="btn-log-clear"' in body
    assert 'id="diag-thumbs"' not in body and "诊断截图" not in body
    assert 'id="btn-diag-refresh"' not in body
    js = _static("logs.js")
    for token in ("copyAll", "plainText", "legacyCopy", "navigator.clipboard",
                  "execCommand('copy')", "已复制", "btn-log-copy"):
        assert token in js, f"logs.js 缺少 {token}"
    assert "diag-thumbs" not in js and "btn-diag-refresh" not in js
    css = _static("app.css")
    assert ".copy-toast" in css and ".log-copy-btn" in css
    # 后端诊断接口保留
    assert client.get("/api/v1/diagnostics").status_code == 200


def test_status_page_hb_height_strip_top_and_parallel_limit(client, helpers):
    _register(client, helpers, "g9c-status@example.com", bind=True)
    body = client.get("/app/status").text
    # Gate 10G：任务倒计时胶囊合并进顶部概览卡单行顶栏（位于监测面板之前）
    assert body.index('id="statusHero"') < body.index('id="taskStrip"')
    assert body.index('id="taskStrip"') < body.index('id="monitorPanel"')
    # 活动任务分母来自系统设置（默认 20）并带副文案位
    assert 'id="monParallel"' in body and "0 / 20<" in body
    assert 'id="monParallelSub"' in body
    css = _static("app.css")
    # Gate 10G：竖条栅栏废弃，改为并排双图 128px 平滑面积折线
    assert ".monitor-plots" in css and "height: 128px" in css
    assert ".hb-bars" not in css
    monitor = _static("monitor.js")
    # Gate 10B：废除水位限流，副文案改由三色负载 queue_state/queue_label 驱动
    assert "max_parallel_tasks" in monitor and "queue_state" in monitor
    assert "monParallelSub" in monitor and "queue_label" in monitor
    assert "水位限流中" not in monitor
    # 系统设置修改后状态页默认分母同步
    system_settings.update({"max_parallel_tasks": 35})
    body2 = client.get("/app/status").text
    assert "0 / 35<" in body2


def test_farm_page_strip_top_and_two_new_options(client, helpers):
    _register(client, helpers, "g9c-farm@example.com", bind=True)
    body = client.get("/app/farm").text
    # Gate 12B：实时倒计时条移到「自动种植」主控卡外部正下方
    bar = body[body.index('id="farmActionBar"'):]
    assert bar.index('</section>') < bar.index('id="live"')
    assert 'id="o-grid-beta"' in body and "地块视觉补识别（beta）" in body
    assert 'id="o-cloud-vlm"' in body and "云端视觉模型辅助定位" in body
    assert 'id="cloud-vlm-hint"' in body
    assert body.count('id="o-grid-beta"') == 1
    # 配置默认值与 runner_kwargs 双向绑定
    assert farm_config.DEFAULTS["grid_model_beta"] is True
    # Gate 23A：游戏业务默认关闭且不依赖云端 VLM（仅聊天机器人与敏感词审核保留模型配置）
    assert farm_config.DEFAULTS["cloud_vlm_assist"] is False
    # Gate 23A-fix：即使老库显式保存 True，组装任务参数时也强制关闭
    kwargs = farm_config.runner_kwargs(farm_config.normalize({"cloud_vlm_assist": True}))
    assert kwargs["cloud_vlm_assist"] is False
    assert farm_config.runner_kwargs(farm_config.normalize({}))["cloud_vlm_assist"] is False
    assert farm_config.normalize({"grid_model_beta": False})["grid_model_beta"] is False
    js = _static("farm.js")
    for token in ("o-grid-beta", "o-cloud-vlm", "grid_model_beta", "cloud_vlm_assist",
                  "cloud_vlm_ready", "cloud-vlm-hint", "已自动保存", "'blur'",
                  "farm-status-bar"):
        assert token in js, f"farm.js 缺少 {token}"


# ================================================================ 3) 设置页重构与自动保存
def test_settings_three_tabs_no_deepseek_no_save_button(client, helpers):
    _register(client, helpers, "g9c-set@example.com")
    _make_admin("g9c-set@example.com")
    html = client.get("/app/settings").text
    # Gate 17A：5 个职责一一对应的一级 Tab（邀请码管理升格为独立导航入口 /app/invites）
    tabs = re.findall(r'data-settings-tab="([a-z]+)"', html)
    assert tabs == ["account", "site", "capability", "data", "samples", "env"], tabs
    panels = re.findall(r'data-settings-panel="([a-z]+)"', html)
    assert panels == ["account", "site", "capability", "data", "samples", "env"], panels
    invites = client.get("/app/invites").text
    assert "邀请码管理" in invites and "④" not in html
    assert "invites-table" not in html
    # Gate 23A：供应商目录由接口下发（8 家国内 + 自定义），页面不写死预设按钮 / 不预填模型
    assert 'data-vlm-preset=' not in html
    assert [p["key"] for p in system_settings.MODEL_PROVIDERS] == [
        "zhipu", "deepseek", "moonshot", "dashscope", "volcengine",
        "minimax", "hunyuan", "siliconflow", "custom"]
    assert "glm-4v-flash" not in html and "gpt-4o-mini" not in html
    # 去掉保存按钮
    assert "btn-save-system" not in html and "保存系统设置" not in html
    js = _static("settings.js")
    for token in ("saveSystemField", "bindAutoField", "flashSaved", "已自动保存",
                  "'blur'", "'change'", "kind === 'secret' && !text",
                  "data-settings-tab", "data-settings-panel"):
        assert token in js, f"settings.js 缺少 {token}"
    assert "btn-save-system" not in js and "collectSystem" not in js
    # Gate 9E：文本输入框严格限定 input:not([type="checkbox"]):not([type="radio"])，高度 38px
    css = _static("app.css")
    assert 'input:not([type="checkbox"]):not([type="radio"])' in css
    assert "height: 38px" in css
    assert ".toggle" in css and ".setting-row" in css and ".settings-card" in css
    # 运行环境数据在进入「运行环境」Tab 首次加载
    assert "loadRuntimeEnv()" in js and "envLoaded" in js


def test_settings_autosave_single_field_patch_endpoints(client, helpers):
    _register(client, helpers, "g9c-auto@example.com")
    _make_admin("g9c-auto@example.com")
    # 管理员单字段自动保存：只改一个键不影响其他键
    r1 = client.patch("/api/v1/admin/settings", json={"max_parallel_tasks": 28})
    assert r1.status_code == 200 and r1.json()["settings"]["max_parallel_tasks"] == 28
    r2 = client.patch("/api/v1/admin/settings", json={"vlm_enabled": True})
    assert r2.json()["settings"]["max_parallel_tasks"] == 28
    assert r2.json()["settings"]["vlm_enabled"] is True
    # 密码留空（模拟失焦不提交密钥键）不覆盖原值
    secret = "sk-g9c-secret-key-0001"
    client.patch("/api/v1/admin/settings", json={"vlm_api_key": secret})
    r3 = client.patch("/api/v1/admin/settings", json={"vlm_model": "glm-4v-flash"})
    assert r3.json()["settings"]["vlm_has_api_key"] is True
    assert system_settings.effective()["vlm_api_key"] == secret
    # 用户设置单字段自动保存（字段级合并 + revision 递增）
    p1 = client.patch("/api/v1/settings/user", json={"keep_alive_audio": False, "source": "web"})
    assert p1.json()["settings"]["keep_alive_audio"] is False
    p2 = client.patch("/api/v1/settings/user", json={"adb_host": "192.168.1.9", "source": "web"})
    assert p2.json()["settings"]["adb_host"] == "192.168.1.9"
    assert p2.json()["settings"]["keep_alive_audio"] is False
    assert p2.json()["revision"] == p1.json()["revision"] + 1


# ================================================================ 4) close_star_after_planting 严格语义
def _farm_env(monkeypatch, *, cycle, next_check, options, device_cls=None):
    class _Device:
        instances: list = []

        def __init__(self, *args, **kwargs):
            self.stop = kwargs.get("stop")
            self.screen_size = (1280, 2832)
            self.device = "127.0.0.1:10002"
            self.calls: list[tuple] = []
            self.closed = False
            _Device.instances.append(self)

        def connect(self):
            return "127.0.0.1:10002"

        def command(self, *args, **kwargs):
            self.calls.append(tuple(args))
            if self.closed or (self.stop is not None and self.stop.is_set()):
                raise InterruptedError("停止")
            return ""

        def close(self):
            self.closed = True

        def page_positions(self, _page):
            return None

    class _Runner:
        def __init__(self, *args, **kwargs):
            self.data = Path(args[2])
            self.stop = args[6]
            self.log = args[7]
            self.vision = SimpleNamespace(seedbar_positions=None)
            self.observed_maturity_at = time.time() + 3600
            self.maturity_placeholder = False

        def set_phase_hook(self, _hook):
            pass

    class _Orders:
        def __init__(self, *args, **kwargs):
            self.due = 0.0

        def step(self, *args, **kwargs):
            return True

    awake_cfg: list[tuple] = []

    class _Awake:
        def configure(self, enabled, interval):
            awake_cfg.append((enabled, interval))

        def stop(self):
            pass

    fake_awake = SimpleNamespace(
        acquire=lambda *a, **k: _Awake(),
        release=lambda *a: None,
    )
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle, runner_next_check_seconds=next_check,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=_Orders)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=device_cls or _Device))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options",
                        lambda self, _uid: dict(options))
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    _Device.instances.clear()
    _Device.awake_cfg = awake_cfg
    return _Device


def test_close_star_false_keeps_screen_on_never_closes_star_or_suspends(tmp_path, monkeypatch):
    """未勾选「等待时关闭星空」：不关星空、不 suspend 熄屏，唤醒线程继续工作（一直亮屏）。"""
    _Device = _farm_env(monkeypatch, cycle=lambda runner: (0, 0), next_check=lambda r, p: 3600,
                        options={"crop_name": "粉色初心蕊", "minutes": 15,
                                 "close_star_after_planting": False})
    session = TaskSession(user_id=301, data_dir=tmp_path)
    threading.Timer(0.35, session.stop.set).start()
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = _Device.instances[-1]
    assert [c for c in device.calls if "force-stop" in c] == [], "未勾选时严禁关闭鸿蒙星空"
    assert [c for c in device.calls if "suspend" in c] == [], "未勾选时严禁 suspend 熄屏"
    # 唤醒线程在等待期间持续工作（从未被 configure(False) 暂停）
    assert all(enabled is True for enabled, _ in _Device.awake_cfg), _Device.awake_cfg
    assert not any(enabled is False for enabled, _ in _Device.awake_cfg)
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "保持亮屏等待" in logs and "不关闭星空也不熄屏" in logs
    assert "已熄屏等待" not in logs
    assert "保持亮屏" in session.message


def test_close_star_true_closes_star_and_suspends_before_wake(tmp_path, monkeypatch):
    """勾选「等待时关闭星空」：每轮结束关星空 + suspend 熄屏等待。"""
    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "0")

    def cycle(runner):
        return 0, 0

    _Device = _farm_env(monkeypatch, cycle=cycle, next_check=lambda r, p: 3600,
                        options={"crop_name": "粉色初心蕊", "minutes": 15,
                                 "close_star_after_planting": True})
    session = TaskSession(user_id=302, data_dir=tmp_path)

    from sfa_web.adapter import power as power_module

    original = power_module.PowerManager.enter_wait

    def fake_enter_wait(self, seconds, **kwargs):
        original(self, seconds, **kwargs)
        session.stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    device = _Device.instances[-1]
    stops = [c for c in device.calls if "force-stop" in c]
    suspends = [c for c in device.calls if "suspend" in c]
    assert len(stops) == 1 and len(suspends) == 1
    assert device.calls.index(stops[0]) < device.calls.index(suspends[0])
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "已关闭鸿蒙星空（等待期省电）" in logs
    assert "已熄屏等待" in logs
    # 唯一最终唤醒时间只打印一次（不再重复「计划约 X 秒后唤醒」）
    assert logs.count("秒后唤醒（约") == 1


# ================================================================ 5) SMTP 业务链路
def test_verification_code_uses_db_smtp_settings(env, client, helpers, monkeypatch):
    delivered: list[tuple] = []
    monkeypatch.setattr(mailer, "_deliver", lambda smtp, email, subject, body: delivered.append(
        (smtp, email, subject, body)))
    # 数据库显式启用 SMTP 后，即使 .env 是 console 模式也必须走数据库 SMTP
    system_settings.update({
        "smtp_enabled": True, "smtp_host": "smtp.db.example.com", "smtp_port": 587,
        "smtp_use_tls": False, "smtp_username": "db-user", "smtp_password": "db-pass",
        "smtp_from": "noreply@db.example.com",
    })
    assert mailer.ready() is True
    resp = client.post("/api/v1/email-code", json={"email": "g9c-smtp@example.com",
                                                   "purpose": "register"})
    assert resp.status_code == 200, resp.text
    assert delivered, "验证码必须走数据库 SMTP 投递"
    smtp, to, subject, body = delivered[-1]
    assert to == "g9c-smtp@example.com" and "星空助手" in subject
    assert smtp["host"] == "smtp.db.example.com" and smtp["port"] == 587
    assert smtp["username"] == "db-user" and smtp["source"] == "db"
    # 数据库关闭 SMTP 且 .env 为 console 时回落本地 mail.log
    system_settings.update({"smtp_enabled": False})
    delivered.clear()
    assert mailer.ready() is False
    with pytest.raises(RuntimeError):
        mailer.send("x@example.com", "s", "b")


# ================================================================ 6) 云端视觉模型业务链路
def test_cloud_vlm_assist_gates_runner_and_endpoint(env, monkeypatch):
    from sfa_web.adapter import runner as rm

    system_settings.update({"vlm_enabled": True, "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
                            "vlm_api_key": "{{SECRET_8p2p4p4s}}", "vlm_model": "glm-4v-flash",
                            "vlm_provider": "zhipu"})
    assert rm._cloud_vlm_ready() is True
    assert rm._cloud_vlm_assist_enabled({"cloud_vlm_assist": False}) is False
    # Gate 23A-fix：游戏业务运行时强制关闭，老库历史 True 也必须被忽略
    assert rm._cloud_vlm_assist_enabled({"cloud_vlm_assist": True}) is False
    assert rm._cloud_vlm_assist_enabled({}) is False
    assert rm._cloud_vlm_assist_enabled(None) is False
    src = _text(ROOT / "sfa_web" / "adapter" / "runner.py")
    assert "vlm_ready = _cloud_vlm_ready() and _cloud_vlm_assist_enabled(options)" in src

    # farm._cloud_model_endpoint 受 live_setting('cloud_vlm_assist') 门控
    from sfa_web.adapter import core

    farm = core.load("farm")
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.settings_provider = lambda: {"cloud_vlm_assist": False}
    assert runner._cloud_model_endpoint() is None
    runner.settings_provider = lambda: {"cloud_vlm_assist": True}
    endpoint = runner._cloud_model_endpoint()
    assert endpoint and endpoint["model"] == "glm-4v-flash"
    assert endpoint["base_url"] == "https://open.bigmodel.cn/api/paas/v4"


def test_calibrate_seedbar_injects_cloud_endpoint_into_propose_box(env, monkeypatch):
    """开启云端视觉辅助且已配置智谱 glm-4v-flash：原生作物栏失败分支调用 suggest_tray→propose_box。"""
    from sfa_web.adapter import core

    system_settings.update({"vlm_enabled": True, "vlm_provider": "zhipu",
                            "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
                            "vlm_model": "glm-4v-flash", "vlm_api_key": "{{SECRET_8p2p4p4s}}",
                            "vlm_timeout": 30})
    farm = core.load("farm")
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.data = env
    runner.stop = threading.Event()
    runner.log = lambda *_: None
    runner.settings_provider = lambda: {"cloud_vlm_assist": True, "local_seedbar_model": True,
                                        "local_model_diagnostics": False}
    runner.local_seedbar_model = True
    runner.seedbar_model_attempted = False
    image = Image.new("RGB", (852, 1920), (20, 30, 40))
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)

    class _Vision:
        seedbar_positions = None

        def bgr(self, _img):
            return frame

        def basket_position(self, _img):
            return None

        def countdown_popup_score(self, _img):
            return 0.0

    class _Positions:
        def save(self, **kwargs):
            self.saved = kwargs

    positions = _Positions()
    runner.vision = _Vision()
    runner.vision.seedbar_positions = positions
    runner.device = SimpleNamespace(screen_size=(852, 1920))
    runner.screenshot = lambda: image
    runner.record_decision = lambda *a, **k: None

    seen: dict = {}

    def fake_suggest(preview, **endpoint):
        seen["size"] = preview.size
        seen["endpoint"] = endpoint
        return (40, 1300, 820, 1500)

    monkeypatch.setattr(farm, "suggest_tray", fake_suggest)
    monkeypatch.setattr(farm, "verified_tray", lambda fr, box: tuple(box))
    monkeypatch.setattr(farm, "tray_has_icon_row", lambda fr, box: True)

    result = runner.calibrate_seedbar(image, fallback=True)
    assert result is image, "新帧复核通过后应返回 fresh 帧"
    assert positions.saved.get("tray") == (40, 1300, 820, 1500)
    endpoint = seen["endpoint"]
    assert endpoint["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert endpoint["model"] == "glm-4v-flash"
    assert endpoint["api_key"] == "{{SECRET_8p2p4p4s}}"
    assert endpoint["timeout"] == 20  # Gate 22A-fix3：VLM 超时 cap 收敛到 20s
    assert seen["size"] == (852, 1920)

    # 新帧复核不通过（边界偏移 > 12px）→ 不保存、不增加补救
    positions.saved = None
    calls = {"n": 0}

    def reject_verified(fr, box):
        calls["n"] += 1
        if calls["n"] == 1:
            return tuple(box)
        return (box[0] + 40, box[1], box[2], box[3])

    monkeypatch.setattr(farm, "verified_tray", reject_verified)
    runner.seedbar_model_attempted = False
    assert runner.calibrate_seedbar(image, fallback=True) is None
    assert positions.saved is None, "新帧复核未通过不得保存候选框"


def test_propose_box_cloud_uses_zhipu_endpoint_with_json_schema(env, monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    calls: list[dict] = []

    class _Resp:
        def __init__(self, payload):
            self._raw = json.dumps(payload).encode("utf-8")
            self.status = 200

        def read(self, _limit=0):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append({"url": request.full_url, "body": body, "timeout": timeout,
                      "auth": request.headers.get("Authorization")})
        return _Resp({"choices": [{"message": {"content": '{"box":[100,200,300,400]}'}}]})

    monkeypatch.setattr(cal, "urlopen", fake_urlopen)
    system_settings.update({"vlm_enabled": True, "vlm_provider": "zhipu",
                            "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
                            "vlm_model": "glm-4v-flash", "vlm_api_key": "{{SECRET_8p2p4p4s}}",
                            "vlm_timeout": 20})
    endpoint = system_settings.cloud_model_endpoint()
    assert endpoint["provider"] == "zhipu" and endpoint["model"] == "glm-4v-flash"
    box = cal.propose_box(Image.new("RGB", (400, 300), (90, 90, 90)), "seed_tray", "prompt",
                          base_url=endpoint["base_url"], api_key=endpoint["api_key"],
                          model=endpoint["model"], timeout=endpoint["timeout"])
    assert box == (40, 60, 120, 120)
    assert calls[0]["url"] == "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    assert calls[0]["auth"] == "Bearer {{SECRET_8p2p4p4s}}"
    assert calls[0]["body"]["model"] == "glm-4v-flash"
    assert "response_format" in calls[0]["body"]
    assert calls[0]["timeout"] == 20


def test_propose_box_cloud_degrades_on_http_error_and_auth(monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    def auth_fail(request, timeout=None):
        raise HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(cal, "urlopen", auth_fail)
    with pytest.raises(ValueError):
        cal.propose_box(Image.new("RGB", (100, 100)), "seed_tray", "p",
                        base_url="https://api.example.com/v1", api_key="k", model="m")

    calls = {"n": 0}

    class _Resp:
        def __init__(self, payload):
            self._raw = json.dumps(payload).encode("utf-8")
            self.status = 200

        def read(self, _limit=0):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def schema_reject_then_ok(request, timeout=None):
        calls["n"] += 1
        body = json.loads(request.data.decode("utf-8"))
        if "response_format" in body:
            raise HTTPError(request.full_url, 400, "Bad Request", {}, None)
        return _Resp({"choices": [{"message": {"content": '{"box":[10,10,900,900]}'}}]})

    monkeypatch.setattr(cal, "urlopen", schema_reject_then_ok)
    box = cal.propose_box(Image.new("RGB", (100, 100)), "seed_tray", "p",
                          base_url="https://api.example.com/v1", api_key="k", model="m")
    assert calls["n"] == 2 and box == (1, 1, 90, 90)


# ================================================================ 7) grid_guard 与唤醒日志细节
def test_grid_guard_fast_path_runs_before_native_and_logs_once(monkeypatch):
    from sfa_web.farm_core import farm_board

    board = [520.0, 1127.0, 90.0, 42.0]
    layout = farm_board.BoardLayout(*board, manual=True)
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    native_calls = {"n": 0}

    def native(image_, force=False, normalized_frame=None):
        native_calls["n"] += 1
        from sfa_web.adapter import core

        raise core.load("farm").GardenPositionUnavailable("原生定位出屏")

    class _Vision:
        verified_garden_frame = None

        def bgr(self, img):
            return frame

        def board_layout(self, img, force=False, normalized_frame=None):
            return native(img, force=force, normalized_frame=normalized_frame)

        def track_confirmed_layout(self, fr, prev):
            return None

        def remember_verified_frame(self, img, chosen):
            self.verified_garden_frame = (img, chosen)

    class _Positions:
        values = {"confirmed_board": board}

    vision = _Vision()
    runner = SimpleNamespace(vision=vision)
    logs: list[str] = []
    monkeypatch.setattr(grid_guard, "_board_module", lambda: SimpleNamespace(
        BoardLayout=farm_board.BoardLayout,
        board_centers_are_safe=farm_board.board_centers_are_safe,
        verify_open_layout=lambda fr, lay, confirmed=False: farm_board.verify_open_layout(
            fr, lay, confirmed=confirmed),
    ))
    assert grid_guard.apply(runner, _Positions(), logs.append) is True

    # 第一次：原生出屏 → 只打印一次「原生定位出屏」；当前帧校验未通过时不盲信标定布局
    # （Gate 20E-Hotfix2：抛 GardenViewportUnsafe 交由 main 复位视角）
    with pytest.raises(Exception) as caught:
        vision.board_layout(image)
    assert type(caught.value).__name__ == "GardenViewportUnsafe"
    assert native_calls["n"] == 1
    assert sum("原生定位结果出屏" in line for line in logs) == 1

    # 第二次：快路径先于原生执行（verify 通过 → 不再调用原生），日志只打印一次
    verify = {"n": 0}
    monkeypatch.setattr(farm_board, "verify_open_layout",
                        lambda fr, lay, confirmed=False: verify.__setitem__("n", verify["n"] + 1) or True)
    for _ in range(3):
        assert vision.board_layout(image) == layout
    assert native_calls["n"] == 1, "快路径命中后不得再调用原生全量重算"
    assert verify["n"] == 3
    assert sum("静态对齐校验通过" in line for line in logs) == 1, "快路径日志不应每帧重复打印"
    assert sum("原生定位结果出屏" in line for line in logs) == 1


def test_runner_wait_log_prints_single_final_wake_line(tmp_path, monkeypatch):
    """非错峰场景：熄屏日志只打印一条最终唤醒时间，不再重复「计划约 X 秒后唤醒」。"""
    monkeypatch.setenv("SFA_WAKE_JITTER_SECONDS", "0")
    _farm_env(monkeypatch, cycle=lambda runner: (0, 0), next_check=lambda r, p: 600,
              options={"crop_name": "粉色初心蕊", "minutes": 15,
                       "close_star_after_planting": True})
    session = TaskSession(user_id=303, data_dir=tmp_path)

    from sfa_web.adapter import power as power_module

    original = power_module.PowerManager.enter_wait

    def fake_enter_wait(self, seconds, **kwargs):
        original(self, seconds, **kwargs)
        session.stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    logs = [line["text"] for line in session.tail(0)["lines"]]
    wake_lines = [line for line in logs if "秒后唤醒" in line]
    assert len(wake_lines) == 1, wake_lines
    assert "已熄屏等待，计划 575 秒后唤醒" in wake_lines[0]
    assert not any(line.startswith("计划约") for line in logs)


# ================================================================ 8) 手册同步
def test_manuals_synced_for_gate9c():
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 9C", "星空助手", "app_icon.png", "三个独立标签页", "自动保存",
                  "一键复制", "0 / 20", "cloud_vlm_assist", "DeepSeek 预设已移除"):
        assert token in readme, f"手册 README 缺少 {token}"
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 9C", "星空助手", "app_icon.png", "三个独立标签页", "自动保存",
                  "system_settings"):
        assert token in doc1, f"手册 01 缺少 {token}"
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 9C", "保持亮屏等待", "严禁关闭星空", "cloud_vlm_assist",
                  "自动保存", "唤醒日志去重"):
        assert token in doc2, f"手册 02 缺少 {token}"
    doc5 = _text(ROOT / "docs" / "manual" / "05-运行日志与排障.md")
    for token in ("Gate 9C", "一键复制", "保持亮屏等待", "水位限流中", "verify_open_layout"):
        assert token in doc5, f"手册 05 缺少 {token}"
