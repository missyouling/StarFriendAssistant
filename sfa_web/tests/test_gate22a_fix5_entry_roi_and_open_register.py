"""Gate 22A-fix5：好友入口硬 ROI/物理像素修复 + 开放注册三规则（免邀请码/FRP助手/归属初始管理员）。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
from sfa_web import admin, db, system_settings, user_admin
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.farm_core import page_positions
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_collect_runner as fcr

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
ASSETS = WEB / "assets" / "friend"
PHYSICAL = (1280, 2832)


def _insert_user(email: str, *, role: str = "user", is_initial_admin: int = 0,
                 allowed_channel: str = "any") -> int:
    from sfa_web import config

    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, '', ?, '', ?)",
        (email, role, int(is_initial_admin), f"用户-{email[:6]}", version, stamp, stamp,
         allowed_channel, stamp)))


def _template(name: str) -> np.ndarray:
    return fh.load_template(ASSETS, name)


def _blank(w: int = 630, h: int = 1422) -> np.ndarray:
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :] = (235, 240, 248)
    return frame


def _paste(frame: np.ndarray, template: np.ndarray, x: int, y: int) -> None:
    th, tw = template.shape[:2]
    frame[y:y + th, x:x + tw] = template


class _FakeEngine:
    def __init__(self):
        self.clicks: list[tuple[int, int]] = []
        self.runner = SimpleNamespace(device=SimpleNamespace(
            recognize=lambda *a, **k: "", _input=lambda *a, **k: ""))

    def _screenshot(self):
        return None

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _wait(self, seconds):
        return None

    def _back(self):
        return None


def _harvester(uid: int, engine=None) -> fh.FriendHarvester:
    engine = engine or _FakeEngine()
    return fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid),
        service=SimpleNamespace(remaining_for=fc.remaining_for,
                                record_visit=fc.record_visit),
        assets_dir=ASSETS)


# ================================================================ 一、好友入口硬 ROI 与物理像素
def test_gate22afix5_entry_roi_constants_and_physical_mapping(env):
    uid = _insert_user("g22afix5-roi@example.com")
    # 硬 ROI 归一化常量与参考系像素框一致
    assert fh.ENTRY_ROI_NORM == (0.80, 0.84, 0.99, 0.97)
    assert fh.entry_roi_box() == (504, 1194, 624, 1379) == fh.ENTRY_REGION
    # 1280×2832 实机物理 ROI ≈ x∈[1024,1267], y∈[2379,2747]
    phys_box = page_positions.map_point((504, 1194), fh.FRIEND_SIZE, PHYSICAL) + \
        page_positions.map_point((624, 1379), fh.FRIEND_SIZE, PHYSICAL)
    assert abs(phys_box[0] - 1024) <= 2 and abs(phys_box[1] - 2379) <= 2, phys_box
    assert abs(phys_box[2] - 1267) <= 2 and abs(phys_box[3] - 2747) <= 2, phys_box
    # 参考系内：锚点在 ROI 内，屏幕正中央 (315,711) 不在 ROI 内
    assert fh.in_entry_roi(fh._px_point(fh.FRIEND_ENTRY_ANCHOR)) is True
    assert fh.in_entry_roi((315, 711)) is False
    assert fh.in_entry_roi((561, 1286)) is True
    # 日志里被误读为物理点击的 (561,1286)：在 1280×2832 物理画面中正好≈屏幕中央（44%/45%）
    assert 0.42 <= 561 / PHYSICAL[0] <= 0.46
    assert 0.43 <= 1286 / PHYSICAL[1] <= 0.47
    # 锚点换算到物理像素 ≈ (1139, 2563)
    anchor_phys = page_positions.map_point(fh._px_point(fh.FRIEND_ENTRY_ANCHOR),
                                           fh.FRIEND_SIZE, PHYSICAL)
    assert abs(anchor_phys[0] - 1139) <= 3 and abs(anchor_phys[1] - 2563) <= 3, anchor_phys
    assert 1024 <= anchor_phys[0] <= 1267 and 2379 <= anchor_phys[1] <= 2747
    assert _harvester(uid) is not None


def test_gate22afix5_locate_friend_entry_rejects_center_decoy(env):
    uid = _insert_user("g22afix5-decoy@example.com")
    harvester = _harvester(uid)
    button = _template("friends_button")
    # 屏幕中心放高分干扰「好友」图样，ROI 内无真实入口
    decoy = _blank()
    _paste(decoy, button, 290, 680)
    locate = harvester.locate_friend_entry(decoy)
    assert locate["found"] is True
    assert locate["rejected_out_of_roi"] is True
    assert locate["method"] == "anchor_fallback"
    assert locate["center"] == fh._px_point(fh.FRIEND_ENTRY_ANCHOR) == (561, 1287)
    assert fh.in_entry_roi(locate["center"]) is True
    # 中心干扰点不在 ROI 内（若误用会落到 (315,711) 附近）
    assert not fh.in_entry_roi((290 + button.shape[1] // 2, 680 + button.shape[0] // 2))
    # 中心干扰 + 底栏右侧真实入口 → 选中 ROI 内的真实模板命中
    mixed = _blank()
    _paste(mixed, button, 290, 680)
    _paste(mixed, button, 540, 1300)
    hit = harvester.locate_friend_entry(mixed)
    assert hit["found"] is True and hit["method"] == "template"
    assert fh.in_entry_roi(hit["center"]) is True
    assert abs(hit["center"][0] - (540 + button.shape[1] // 2)) <= 4
    assert abs(hit["center"][1] - (1300 + button.shape[0] // 2)) <= 4
    # 空白帧：无可确认入口（不点击）
    none = harvester.locate_friend_entry(_blank())
    assert none["found"] is False and none["method"] == "anchor_fallback"


class _FakeDevice:
    def __init__(self, screen_size=PHYSICAL):
        self.screen_size = screen_size
        self.clicks: list[tuple[int, int]] = []
        self.inputs: list[tuple] = []

    def click(self, x, y):
        self.clicks.append((int(x), int(y)))
        return ""

    def _input(self, *args):
        self.inputs.append(args)
        return ""


def test_gate22afix5_click_and_swipe_use_physical_pixels(env):
    uid = _insert_user("g22afix5-click@example.com")
    device = _FakeDevice(PHYSICAL)
    engine = fcr._DirectEngine(device)
    # 参考系锚点 (561,1287) → 物理像素 ≈ (1139,2563)（旧实现只换算到 852×1920 → (759,1738) 屏幕中央）
    engine._click((561, 1287))
    assert len(device.clicks) == 1
    px, py = device.clicks[0]
    assert abs(px - 1139) <= 3 and abs(py - 2563) <= 3, device.clicks
    assert 1024 <= px <= 1267 and 2379 <= py <= 2747
    # 旧错误坐标 (759,1738) 不得再出现
    assert (px, py) != (759, 1738)
    # 滑动坐标同样换算物理像素（真机 hdc swipe 要求 5 个独立参数：x1 y1 x2 y2 时长）
    engine._swipe((315, 1180), (315, 420))
    assert device.inputs and device.inputs[-1][0] == "swipe"
    parts = [int(v) for v in device.inputs[-1][1:]]
    assert len(parts) == 5, device.inputs[-1]
    assert abs(parts[0] - 640) <= 2 and abs(parts[1] - 2350) <= 3, parts
    assert abs(parts[3] - 837) <= 3, parts
    assert parts[4] == 600
    # 设备屏幕尺寸缺失时回退默认 1280×2832
    device2 = _FakeDevice(None)
    engine2 = fcr._DirectEngine(device2)
    engine2._click((561, 1287))
    assert abs(device2.clicks[0][0] - 1139) <= 3 and abs(device2.clicks[0][1] - 2563) <= 3
    # FriendHarvester 直连回退路径（engine 无 _click）同样换算物理像素
    device3 = _FakeDevice(PHYSICAL)
    noop_engine = SimpleNamespace()
    harvester = fh.FriendHarvester(
        noop_engine, SimpleNamespace(device=device3), uid,
        config=fc.get_config(uid), assets_dir=ASSETS)
    harvester._click((561, 1287))
    assert device3.clicks and abs(device3.clicks[0][0] - 1139) <= 3
    assert abs(device3.clicks[0][1] - 2563) <= 3
    # 源码不再把 852×1920 虚拟坐标直接交给 device.click
    runner_src = (WEB / "services" / "friend_collect_runner.py").read_text(encoding="utf-8")
    assert "physical_screen_size" in runner_src
    assert "(852, 1920)" not in runner_src


# ================================================================ 二、开放注册三规则
def test_gate22afix5_open_registration_no_invite_frp_and_parent(client, helpers):
    init_id = _insert_user("g22afix5-init-admin@example.com", role="admin",
                           is_initial_admin=1)
    assert admin.initial_admin_id() == init_id
    system_settings.update({"registration_enabled": True})
    policy = system_settings.registration_policy()
    assert policy["registration_enabled"] is True and policy["invite_required"] is False
    page = client.get("/register").text
    assert 'id="openRegisterNote"' in page and "无需邀请码" in page
    assert 'name="invite"' not in page

    email = "g22afix5-open@example.com"
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={"email": email, "code": code, "agree": "on"},
                       follow_redirects=False)
    assert resp.status_code == 303, resp.text
    row = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    assert row is not None and row["role"] == "user"
    # 规则 2：仅限 FRP 助手渠道
    assert row["allowed_channel"] == "frp"
    # 规则 3：归属初始管理员下级（invite_codes 归属标记行 owner=初始管理员）
    attr = db.q1("SELECT * FROM invite_codes WHERE used_by_user_id = ? AND source = ?",
                 (int(row["id"]), admin.OPEN_REGISTRATION_SOURCE))
    assert attr is not None
    assert int(attr["owner_user_id"]) == init_id
    assert attr["allowed_channel"] == "frp" and int(attr["used_count"]) == 1
    # 用户管理列表可见该下级：初始管理员下游裂变人数 +1，详情children含新用户
    listing = user_admin.list_users(q="g22afix5-open@example.com")
    mine = [it for it in listing["items"] if int(it["id"]) == int(row["id"])]
    assert mine and mine[0]["allowed_channel"] == "frp"
    down = user_admin.downstream_overview(init_id)
    assert down["direct_count"] >= 1
    assert any(int(c["user_id"]) == int(row["id"]) for c in down["children"])
    tree = admin.invite_tree()
    root = [r for r in tree if int(r["owner_id"]) == init_id]
    assert root and any(int(c["user_id"]) == int(row["id"]) for c in root[0]["invitees"])
    # 后端渠道拦截：非 FRP 渠道（通道 A UDID 登记）被明确中文提示拒绝
    udid_resp = client.post("/api/v1/onboarding/udid", json={"udid": "a" * 64})
    assert udid_resp.status_code == 403
    assert "仅限 FRP 通道" in udid_resp.json().get("msg", "")
    # 连接向导页仅展示/允许 FRP 助手渠道（通道 A 隐藏）
    onboard = client.get("/app/onboarding").text
    assert 'data-show-channel-a="0"' in onboard
    assert "仅限 FRP 通道" in onboard
    # 状态接口同步给 allowed_message
    st = client.get("/api/v1/onboarding/status").json()
    assert st.get("allowed_channel") == "frp"
    assert "仅限 FRP 通道" in str(st.get("allowed_message") or "")


def test_gate22afix5_open_registration_valid_invite_keeps_invite_logic(client, helpers):
    _insert_user("g22afix5-admin2@example.com", role="admin", is_initial_admin=1)
    system_settings.update({"registration_enabled": True})
    # 开放注册下填了有效邀请码 → 按原邀请码逻辑（通道取邀请码、核销次数、非开放归属）
    invite = admin.new_invite(allowed_channel="any")
    email = "g22afix5-inv@example.com"
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={
        "email": email, "code": code, "invite": invite, "agree": "on"},
        follow_redirects=False)
    assert resp.status_code == 303, resp.text
    row = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    assert row is not None and row["allowed_channel"] == "any"
    inv_row = db.q1("SELECT * FROM invite_codes WHERE code = ?", (invite,))
    assert int(inv_row["used_count"]) == 1 and int(inv_row["used_by_user_id"]) == int(row["id"])
    assert inv_row["source"] != admin.OPEN_REGISTRATION_SOURCE
    # 无开放归属标记行残留
    attr = db.q1("SELECT * FROM invite_codes WHERE used_by_user_id = ? AND source = ?",
                 (int(row["id"]), admin.OPEN_REGISTRATION_SOURCE))
    assert attr is None
    # 开放注册下填了无效邀请码 → 明确报错不静默忽略
    email2 = "g22afix5-badinv@example.com"
    code2 = helpers.code(client, email2, "register")
    bad = client.post("/register", data={
        "email": email2, "code": code2, "invite": "NO-SUCH-CODE", "agree": "on"},
        follow_redirects=False)
    assert bad.status_code == 400 and "邀请码无效" in bad.text
    assert db.q1("SELECT 1 FROM users WHERE email = ?", (email2,)) is None


def test_gate22afix5_open_registration_off_requires_invite(client, helpers):
    _insert_user("g22afix5-admin3@example.com", role="admin", is_initial_admin=1)
    system_settings.update({"registration_enabled": False})
    policy = system_settings.registration_policy()
    assert policy["registration_enabled"] is False and policy["invite_required"] is True
    page = client.get("/register").text
    assert 'name="invite"' in page and 'id="openRegisterNote"' not in page
    login = client.get("/login").text
    assert "开放注册已关闭" in login and "邀请码" in login
    # 无邀请码被拒
    email = "g22afix5-off@example.com"
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={"email": email, "code": code, "agree": "on"},
                       follow_redirects=False)
    assert resp.status_code == 400 and "请输入邀请码" in resp.text
    assert db.q1("SELECT 1 FROM users WHERE email = ?", (email,)) is None
    # 有效邀请码可注册（沿用邀请码通道）
    invite = admin.new_invite(allowed_channel="app")
    code2 = helpers.code(client, email, "register")
    ok_resp = client.post("/register", data={
        "email": email, "code": code2, "invite": invite, "agree": "on"},
        follow_redirects=False)
    assert ok_resp.status_code == 303, ok_resp.text
    row = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    assert row is not None and row["allowed_channel"] == "app"
    assert db.q1("SELECT 1 FROM invite_codes WHERE used_by_user_id = ? AND source = ?",
                 (int(row["id"]), admin.OPEN_REGISTRATION_SOURCE)) is None


def test_gate22afix5_open_attribution_hidden_from_invite_management(client, helpers):
    init_id = _insert_user("g22afix5-admin4@example.com", role="admin", is_initial_admin=1)
    system_settings.update({"registration_enabled": True})
    # 只有归属标记行，无真实邀请码
    email = "g22afix5-hide@example.com"
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={"email": email, "code": code, "agree": "on"},
                       follow_redirects=False)
    assert resp.status_code == 303, resp.text
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", (email,))["id"])
    attr = db.q1("SELECT * FROM invite_codes WHERE used_by_user_id = ? AND source = ?",
                 (uid, admin.OPEN_REGISTRATION_SOURCE))
    assert attr is not None
    # 邀请码管理列表/汇总不含归属标记行（仅新用户专属邀请码 1 条可见）
    items = admin.list_invites()
    assert all(it["source"] != admin.OPEN_REGISTRATION_SOURCE for it in items)
    assert all(it["code"] != attr["code"] for it in items)
    assert len(items) == 1 and items[0]["source"] == "user_personal"
    assert admin.invite_summary()["total"] == len(items)
    # 归属标记行不可删除/不可被一键清除
    assert admin.delete_invite(attr["code"]) == (False, "not_found")
    assert admin.purge_invites()["deleted"] == 0
    assert db.q1("SELECT 1 FROM invite_codes WHERE id = ?", (attr["id"],)) is not None
    # 裂变树仍能看到该下级（归属关系完整）
    tree = admin.invite_tree()
    root = [r for r in tree if int(r["owner_id"]) == init_id]
    assert root and any(int(c["user_id"]) == uid for c in root[0]["invitees"])


def test_gate22afix5_settings_policy_ui_and_meta(client):
    system_settings.update({"registration_enabled": True})
    p_open = system_settings.registration_policy()
    assert p_open["registration_enabled"] is True and p_open["invite_required"] is False
    system_settings.update({"registration_enabled": False})
    p_closed = system_settings.registration_policy()
    assert p_closed["registration_enabled"] is False and p_closed["invite_required"] is True
    # 设置页：邀请码开关由开放注册派生（只读 disabled）
    system_settings.update({"registration_enabled": True})
    html = client.get("/register").text  # 确保页面渲染正常
    assert "注册并进入" in html
    settings_src = (WEB / "templates" / "settings.html").read_text(encoding="utf-8")
    assert "注册需要邀请码（随开放注册自动派生）" in settings_src
    assert 'id="a-invite-required" disabled' in settings_src
    js = (WEB / "static" / "settings.js").read_text(encoding="utf-8")
    assert "开放注册 · 免邀请码 · 仅限 FRP 助手" in js
    assert "bindAutoField('a-invite-required', 'invite_required', 'bool');" not in js
    # /api/v1/meta 暴露派生后的 policy
    meta = client.get("/api/v1/meta").json()
    assert meta["registration_enabled"] is True and meta["invite_required"] is False
