"""Gate 18D-Hotfix：Mate 80 调试文案同步 + 根治隐藏 custom_name 劫持 + 作物栏滑到底提前切 L2。"""
from __future__ import annotations

import base64
import io
import re
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from sfa_web import db, farm_config, udid_helper
from sfa_web.adapter.runner import TaskManager, seed_search_message
from sfa_web.farm_core import farm as farm_mod
from sfa_web.services import sample_autolearn, sample_registry

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


# ================================================================ 1) Mate 80 文案同步
def test_ui_text_and_bats_sync_mate80_steps_with_matching_keys():
    keys = {}
    for line in udid_helper.UI_TEXT_CONTENT.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        assert sep == "=" and key.isupper() and value, f"文案行不合法：{line}"
        keys[key] = value
    used = set(re.findall(r"!S_([A-Z0-9_]+)!",
                          udid_helper.BAT_CONTENT + udid_helper.INSTALL_BAT_CONTENT))
    assert used - set(keys) == set(), f"批处理引用了不存在的文案键：{used - set(keys)}"
    assert set(keys) - used == set(), f"文案键未被任何批处理使用：{set(keys) - used}"
    # .bat 必须继续纯 ASCII 无 BOM（中文仅在 ui-text.txt）
    for name, raw in (("udid", udid_helper.udid_bat_bytes()),
                      ("install", udid_helper.install_bat_bytes())):
        assert raw[:3] != b"\xef\xbb\xbf", f"{name} 脚本出现 BOM"
        assert all(byte < 128 for byte in raw), f"{name} 脚本出现非 ASCII 字符"
        assert "echo !S_WIFI_4!" in raw.decode("ascii")
    for key in ("USB_1", "USB_2", "USB_3", "WIFI_1", "WIFI_2", "WIFI_3", "WIFI_4"):
        value = keys[key]
        assert "点击设备名称" in value or "开发者选项" in value or "始终信任" in value \
            or "Wi-Fi" in value or "IP 地址和端口" in value, f"{key} 文案未同步：{value}"
    assert "点击设备名称" in keys["USB_1"] and "软件版本7次" in keys["USB_1"]
    assert "下滑屏幕--搜索关键词--“关于本机”" in keys["USB_1"]
    assert "设置--系统--开发者选项--开启USB调试" in keys["USB_2"]
    assert "下滑屏幕--搜索关键词--“USB调试”" in keys["USB_2"]
    assert "“始终信任”（没有弹窗重新插线）" in keys["USB_3"]
    assert keys["USB_HEAD"].endswith("（Mate80 为例）：")
    assert "点击设备名称" in keys["WIFI_1"] and "下滑屏幕--搜索关键词--“关于本机”" in keys["WIFI_1"]
    assert keys["WIFI_2"].strip().endswith("手机与电脑连接同一个 Wi-Fi")
    assert "设置--系统--开发者选项--开启「无线调试」" in keys["WIFI_3"]
    assert "下滑屏幕--搜索关键词--“无线调试”" in keys["WIFI_3"]
    assert "IP 地址和端口" in keys["WIFI_4"] and "192.168.1.5:42555" in keys["WIFI_4"]
    # 全仓不再残留旧版 Android 风格引导
    for old in ("关于手机", "系统和更新", "开发人员选项", "版本号 7 次", "版本号7次，"):
        assert old not in udid_helper.UI_TEXT_CONTENT, f"ui-text 残留旧文案：{old}"
    assert "关于手机" not in udid_helper.README_CONTENT
    assert "点击设备名称" in udid_helper.README_CONTENT
    assert "下滑屏幕--搜索关键词" in udid_helper.README_CONTENT


def test_frontend_docs_and_kb_sync_new_debug_steps():
    onboarding = _text(ROOT / "sfa_web" / "templates" / "onboarding.html")
    for token in ("点击设备名称", "软件版本7次", "下滑屏幕--搜索关键词",
                  "设置--系统--开发者选项--开启USB调试",
                  "设置--系统--开发者选项--开启「无线调试」"):
        assert token in onboarding, f"连接向导缺少 {token}"
    for old in ("关于本机」连点版本号 7 次", "系统和更新 → 开发人员选项"):
        assert old not in onboarding, f"连接向导残留旧文案：{old}"
    kb = _text(ROOT / "sfa_web" / "services" / "chat_bot_kb.py")
    assert "点击设备名称" in kb and "下滑屏幕--搜索关键词" in kb
    assert "关于本机连点版本号 7 次" not in kb and "系统和更新" not in kb
    for rel in ("docs/manual/01-连接与保活.md", "docs/manual/06-新手向导与备用接入.md"):
        doc = _text(ROOT / rel)
        for token in ("点击设备名称", "软件版本7次", "下滑屏幕--搜索关键词",
                      "设置--系统--开发者选项--开启USB调试",
                      "设置--系统--开发者选项--开启「无线调试」"):
            assert token in doc, f"{rel} 缺少 {token}"
        for old in ("关于手机", "系统和更新", "开发人员选项", "版本号 7 次"):
            assert old not in doc, f"{rel} 残留旧文案：{old}"


# ================================================================ 2) custom_name 护栏
def test_normalize_clears_stale_custom_name_for_preset_crop():
    cfg = farm_config.normalize({"crop": "紫色听海铃", "custom_name": "芋泥毛绒绒"})
    assert cfg["crop"] == "紫色听海铃"
    assert cfg["custom_name"] == "", "预设作物必须清空陈旧 custom_name"
    assert cfg["minutes"] == 60
    assert farm_config.effective_crop_name({"crop": "紫色听海铃",
                                            "custom_name": "芋泥毛绒绒"}) == "紫色听海铃"
    kwargs = farm_config.runner_kwargs(cfg)
    assert kwargs["crop_name"] == "紫色听海铃"
    # Gate 19B：历史「自定义作物 + custom_name」平滑归一为普通作物名（custom_name 恒清空）
    custom = farm_config.normalize({"crop": "自定义作物", "custom_name": "芋泥毛绒绒"})
    assert custom["crop"] == "芋泥毛绒绒"
    assert custom["custom_name"] == ""
    assert farm_config.effective_crop_name(custom) == "芋泥毛绒绒"
    assert farm_config.runner_kwargs(custom)["crop_name"] == "芋泥毛绒绒"
    # 其他预设同样不受残留值影响
    for preset in ("黄色向日葵", "珊瑚星云球", "草莓毛绒绒"):
        norm = farm_config.normalize({"crop": preset, "custom_name": "芋泥毛绒绒"})
        assert norm["custom_name"] == "" and norm["crop"] == preset


def _seed_device(env: Path, cfg: dict, *, email: str = "g18dh@example.com"):
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES (?, 0)", (email,))
    with db.tx() as conn:
        device_id = int(conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "Mate80", "harmony", f"th-{user_id}", f"sh-{user_id}",
             f"u{user_id}", 10980, 1)).lastrowid)
    from sfa_web import config_store

    config_store.put(device_id, "farm", cfg, expected_revision=0, source="test")
    return user_id, device_id


def test_task_start_and_runner_use_preset_not_stale_custom_name(env, tmp_path):
    """存量配置 crop='紫色听海铃' + custom_name='芋泥毛绒绒' 不得再被劫持。"""
    user_id, _device = _seed_device(env, {
        "crop": "紫色听海铃", "minutes": 60, "custom_name": "芋泥毛绒绒",
    })
    manager = TaskManager(data_root=tmp_path / "users")
    options = manager._farm_options(user_id)
    assert options["crop_name"] == "紫色听海铃"
    assert options["_farm_config"]["custom_name"] == ""
    assert str(options["seed_template"]).endswith("purple_tinghai.png"), options["seed_template"]
    assert "warning" not in options or "样本字典暂未收录" not in options["seed_template_warning"]
    # 页面徽章 / 任务启动 / runner 共用的 effective_crop_name 与 options 一致
    assert farm_config.effective_crop_name({"crop": "紫色听海铃",
                                            "custom_name": "芋泥毛绒绒"}) == options["crop_name"]


def test_config_api_web_save_clears_custom_name_for_preset(client, helpers):
    from sfa_web.farm_config import normalize

    helpers.register(client, "g18dh-api@example.com")
    ticket = helpers.ticket("g18dh-api@example.com")
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    headers = {"Authorization": f"Bearer {payload['device_token']}"}
    # 旧配置：预设 + 残留 custom_name
    client.put("/api/v1/config/farm", headers=headers,
               json={"value": {"crop": "紫色听海铃", "custom_name": "芋泥毛绒绒"},
                     "expected_revision": 0, "source": "web"})
    # Web 保存（readForm 已对非自定义态强制提交 custom_name=""）
    saved = client.put("/api/v1/config/farm", headers=headers,
                       json={"value": {"crop": "紫色听海铃", "custom_name": ""},
                             "expected_revision": 1, "source": "web"})
    assert saved.status_code == 200, saved.text
    value = client.get("/api/v1/config/farm", headers=headers).json()["config"]["value"]
    assert value["crop"] == "紫色听海铃" and value["custom_name"] == ""
    assert normalize(value)["custom_name"] == ""
    assert farm_config.runner_kwargs(normalize(value))["crop_name"] == "紫色听海铃"


def test_global_crop_seed_sample_is_explicit_option_and_resolves(env, client, helpers):
    from sfa_web.adapter import runner as runner_mod

    helpers.register(client, "g18dh-global@example.com")
    image = io.BytesIO()
    Image.new("RGBA", (80, 90), (200, 120, 60, 255)).save(image, format="PNG")
    b64 = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii")
    record = sample_registry.create_or_replace_sample(
        category="crop_seed", name="芋泥毛绒绒", scope="global", status="active",
        image_base64=b64, source="manual", threshold=0.95)
    assert record["scope"] == "global" and record["status"] == "active"
    # schema 下拉框显式包含内置预设 + 已转正全局作物
    schema = client.get("/api/v1/farm/schema").json()
    names = [item["name"] for item in schema["crops"]]
    assert "紫色听海铃" in names and "芋泥毛绒绒" in names
    extra = next(item for item in schema["crops"] if item["name"] == "芋泥毛绒绒")
    assert extra.get("extra") is True and extra["minutes"] == 60
    # 选中该显式作物后：custom_name 清空，实际 crop_name 精确指向全局样本
    cfg = farm_config.normalize({"crop": "芋泥毛绒绒", "custom_name": "旧的残留名"})
    assert cfg["crop"] == "芋泥毛绒绒" and cfg["custom_name"] == ""
    assert farm_config.effective_crop_name(cfg) == "芋泥毛绒绒"
    user_id = helpers.user_id("g18dh-global@example.com")
    existing = db.q1("SELECT id FROM devices WHERE user_id = ? ORDER BY id LIMIT 1",
                     (user_id,))
    if existing:
        device_id = int(existing["id"])
    else:
        with db.tx() as conn:
            device_id = int(conn.execute(
                "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
                " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (user_id, "Mate80", "harmony", f"th-gl-{user_id}", f"sh-gl-{user_id}",
                 f"ugl{user_id}", 10981, 1)).lastrowid)
    from sfa_web import config_store

    config_store.put(device_id, "farm", cfg, expected_revision=0, source="test")
    manager = TaskManager(data_root=env / "users")
    options = manager._farm_options(user_id)
    assert options["crop_name"] == "芋泥毛绒绒"
    assert options["seed_template"] == str(sample_registry.resolve_file_path(record["file_path"]))
    assert options["seed_template_source"] == "global_sample"
    # 未生效（candidate）的样本不得进入下拉框
    sample_registry.create_or_replace_sample(
        category="crop_seed", name="待审花", scope="global", status="candidate",
        image_base64=b64, source="ocr")
    assert "待审花" not in [item["name"] for item in client.get("/api/v1/farm/schema").json()["crops"]]
    assert runner_mod.seed_search_message("芋泥毛绒绒", "global_sample") == \
        "正在作物栏查找目标作物：芋泥毛绒绒（来源：global_sample）"


def test_farm_js_badge_and_save_follow_effective_crop():
    js = _static("farm.js")
    assert "function effectiveCropName(v)" in js
    # Gate 21M：推荐方案小标题行精简，移除右侧作物徽标 seed-state
    assert 'id="seed-state"' not in js and "$('seed-state')" not in js
    # Gate 19B：彻底移除「自定义作物」选项与隐藏 custom_name，提交时恒为空串
    assert "custom_name: ''," in js
    assert "custom_label" not in js and "customLabel" not in js
    assert "custom_name: $('f-custom').value.trim()" not in js
    assert "if (!el) { return; }" in js
    assert "c.extra" in js and "样本字典" in js


def test_task_start_logs_target_crop_and_template_source():
    source = _text(ROOT / "sfa_web" / "adapter" / "runner.py")
    assert "def seed_search_message(crop_name: str, source: str) -> str:" in source
    assert "session.log(seed_search_message(" in source
    assert "正在作物栏查找目标作物：" in source and "（来源：" in source
    assert seed_search_message("紫色听海铃", "builtin_preset") == \
        "正在作物栏查找目标作物：紫色听海铃（来源：builtin_preset）"


# ================================================================ 3) 作物栏滑到底提前切 L2
def _frame(color: int) -> Image.Image:
    return Image.new("RGB", (852, 1920), (color, color, color))


def test_seedbar_static_detects_identical_roi_and_changed_roi():
    base = Image.new("RGB", (852, 1920), (20, 20, 20))
    same = base.copy()
    changed = base.copy()
    changed.paste((240, 240, 240), (0, 1510, 852, 1840))
    assert farm_mod.seedbar_static(base, same) is True
    assert farm_mod.seedbar_static(base, changed) is False
    assert farm_mod.seedbar_static(None, base) is False


def _bare_runner(frames, *, logs, crop="芋泥毛绒绒"):
    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    runner.crop_name = crop
    runner.logs = logs
    runner.log = logs.append
    runner.settings_provider = None
    runner.seedbar_scroll_speed = 600
    runner._l2_attempts = 0
    runner._l2_seed_candidate = None
    runner.seedbar_before_slide = None
    runner.phase = "select_seed"
    runner.vision = SimpleNamespace(seedbar_visible=lambda image: True)
    swipes: list[tuple] = []

    def fake_swipe(start, end, speed, reference=None):
        swipes.append((start, end, speed))

    queue = list(frames)

    def fake_shot(*, focus=None):
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    runner.swipe = fake_swipe
    runner.wait = lambda seconds: None
    runner.transition_screenshot = fake_shot
    runner.selected_seed = lambda image: None
    return runner, swipes


def test_crop_position_stops_early_when_barrier_static_and_enters_l2(env, monkeypatch):
    """滑到尽头连续 2 帧静止 → 提前结束（远少于 24 轮），并进入 L2 OCR 兜底。"""
    calls: list[str] = []

    def fake_locate(runner, image, crop_name, log=None):
        calls.append(str(crop_name))
        return None

    monkeypatch.setattr(sample_autolearn, "locate_seed", fake_locate)
    # 初始帧 + 滑动后两帧不同 + 之后完全静止（已到最左/最右尽头）
    f0, f1, f2 = _frame(10), _frame(80), _frame(160)
    # 队列首元素即「第一次滑动后的画面」：f1 → f2 → 静止 x2
    runner, swipes = _bare_runner([f1, f2, f2, f2], logs=[])
    try:
        farm_mod.FarmRunner.crop_position(runner, f0)
    except farm_mod.SeedBarUnavailable:
        pass
    else:  # pragma: no cover - 必须抛 SeedBarUnavailable
        raise AssertionError("未命中时必须抛 SeedBarUnavailable")
    # Gate 19A-Hotfix：L2 只在 L1 双方向扫描全部结束后统一调用一次（不再每帧/中途触发）
    assert len(swipes) <= 8, f"未提前结束，滑动次数过多：{len(swipes)}"
    assert calls == ["芋泥毛绒绒"], f"L2 必须且只能调用一次：{calls}"
    assert any("作物栏已滑到底部（图标带连续 2 次滑动无变化" in line
               for line in runner.logs), runner.logs
    assert any("统一进入 L2 语义兜底" in line for line in runner.logs), runner.logs


def test_crop_position_l2_candidate_used_without_blind_scrolling(env, monkeypatch):
    """连续静止后由 L2 OCR 命中：返回候选坐标且滑动次数很少。"""
    target = {"crop": "芋泥毛绒绒", "point": (400, 1700),
              "box": (350, 1600, 450, 1740), "source": "ocr", "text": "芋泥毛绒绒",
              "similarity": 1.0}
    calls: list[int] = []

    def fake_locate(runner, image, crop_name, log=None):
        calls.append(len(swipes))
        return dict(target)

    monkeypatch.setattr(sample_autolearn, "locate_seed", fake_locate)
    f0, f1, f2 = _frame(10), _frame(90), _frame(170)
    runner, swipes = _bare_runner([f1, f2, f2, f2], logs=[])
    point, image = farm_mod.FarmRunner.crop_position(runner, f0)
    assert point == target["point"]
    assert image.size == f0.size
    assert len(swipes) <= 6, f"L2 命中前滑动次数过多：{len(swipes)}"
    assert len(calls) == 1 and calls[0] == len(swipes), \
        f"L2 只能在 L1 双方向扫描全部完成后调用一次：{calls} vs {len(swipes)}"
    assert runner._l2_seed_candidate is not None
    assert any("语义兜底定位作物栏" in line for line in runner.logs)
