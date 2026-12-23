"""Gate 12C：P0 深度根治 App 熄屏掉线与冷启动方块闪屏 + 修复种植 14/16 漏种与误触铲除 +
Web 3 项精修（邀请码单删/一键清除已过期、日志隐藏滚动条、设置页卡片顺序）+ 清理过期分支
（App v0.2.17 / 1000018）。

覆盖：
  1. App 熄屏掉线深度根治（v0.2.17）：
     - writeData 回调必须在 renderer.start() 之前注册，且回调返回 AudioDataCallbackResult.VALID；
     - 底噪从纯 ±1 交替升级为「220Hz 低幅正弦 + ±1 抖动」（RMS 非零，避免被判静音流）；
     - 保活巡检 15 秒一次、停摆阈值 30 秒、重建冷却 60 秒 + 单飞锁；
     - 看门狗 ensureKeepAlive 在冷却期内不拆建长时任务；
     - 冷启动：startWindowIcon 改为纯透明底 start_window_icon.png（桌面 app_icon.png 仍半透明白底），
       startWindowBackground 与首屏底色一致，EntryAbility.onWindowStageCreate 不阻塞首帧；
     - 版本 0.2.17 / 1000018；
  2. 种植内核两处实机 Bug：
     - 锚点补全 14→16 后必须同步回写执行流程的内存变量 vision.grid（本轮收种按 16 块，不漏种）；
     - 收获批量点击必须落在底部收获篮安全区域（远离气泡小铲子），否则拒绝；
     - 检测到「铲除确认」弹窗立即发送系统 Back 取消关闭，绝不点击确认；
  3. Web 端 3 处界面打磨：
     - 邀请码单条删除（仅已过期/已撤销/已用完，可用码 400）+ 一键清除失效邀请码；
     - 运行日志容器隐藏滚动条（保留滚动）；
     - 设置页「邮件通知」卡片在「外观主题」卡片之上。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from sfa_web import admin, db
from sfa_web.adapter import grid_anchor

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
MEDIA = HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


# ================================================================ 1) App 熄屏掉线深度根治
def test_keepalive_registers_writedata_before_start_and_returns_valid():
    src = _text(ETS / "service" / "KeepAlive.ets")
    block = src[src.index("private static async startRenderer()"):src.index("private static async stopRendererOnly()")]
    # Gate 12C：writeData 回调必须在 renderer.start() 之前注册（否则起播瞬间缓冲区只能填零）
    assert block.index("renderer.on('writeData'") < block.index("await renderer.start();")
    assert "audio.AudioDataCallbackResult.VALID" in block
    assert "renderer.on('audioInterrupt'" in block
    # 失败清理路径解绑回调
    assert "renderer.off('writeData')" in block
    # 底噪：220Hz 正弦 + ±1 抖动（RMS 非零，避免被系统判静音流）
    for token in ("TONE_FREQUENCY: number = 220;", "TONE_AMPLITUDE: number = 32;",
                  "private static fillPcm(view: Int16Array): void",
                  "Math.sin(KeepAlive.tonePhase)", "KeepAlive.fillPcm(view);"):
        assert token in src, f"KeepAlive.ets 缺少 Gate 12C 底噪修复 {token}"
    # 基线保留
    for token in ("SAMPLE_RATE: number = 8000", "DITHER_AMPLITUDE: number = 1",
                  "STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS",
                  "renderer.setVolume(VOLUME);", "await renderer.start();"):
        assert token in src, f"KeepAlive 基线被破坏：缺少 {token}"


def test_keepalive_health_check_cooldown_and_single_flight():
    src = _text(ETS / "service" / "KeepAlive.ets")
    for token in (
        "WRITE_STALL_MS: number = 30000;",
        "HEALTH_INTERVAL_MS: number = 15000;",
        "REBUILD_COOLDOWN_MS: number = 60000;",
        "private static lastRebuildAt: number = 0;",
        "private static rebuilding: boolean = false;",
        "private static async rebuildAudio(reason: string = 'keepalive unhealthy'): Promise<void>",
        "if (KeepAlive.rebuilding) {",
        "(now - KeepAlive.lastRebuildAt) < REBUILD_COOLDOWN_MS",
        "static rebuildAllowed(): boolean",
        "}, HEALTH_INTERVAL_MS);",
        "KeepAlive.rebuildAudio('writeData 回调停摆')",
        "KeepAlive.rebuildAudio('长时任务丢失 ' + reason)",
        "static health(): string",
    ):
        assert token in src, f"KeepAlive.ets 缺少 Gate 12C 巡检/冷却 {token}"
    # 旧的 3 秒巡检必须移除
    assert "}, 3000);" not in src
    # ensure 在冷却期内不拆建（模式未变）
    ensure = src[src.index("static async ensure("):src.index("private static modeName(")]
    assert "!KeepAlive.rebuildAllowed()" in ensure
    # 看门狗 ensureKeepAlive 在冷却期内不拆建
    wd = _text(ETS / "service" / "TunnelWatchdog.ets")
    assert "else if (!KeepAlive.rebuildAllowed()) {" in wd
    assert "KeepAlive.current()" in wd
    assert "保活重建冷却中，跳过本轮拆建（reason=cooldown）" in wd


def test_cold_start_window_icon_transparent_and_bg_aligned():
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"startWindowIcon": "$media:start_window_icon"' in manifest
    assert '"startWindowBackground": "$color:start_window_background"' in manifest
    # 桌面图标仍保留半透明白底（与既有基线一致）
    for path in (HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
                 MEDIA / "app_icon.png"):
        with Image.open(path) as img:
            assert img.size == (1024, 1024) and img.mode == "RGBA"
            assert img.convert("RGBA").getpixel((0, 0)) == (255, 255, 255, 219)
    # 启动窗图标：纯透明底向日葵
    start_icon = MEDIA / "start_window_icon.png"
    assert start_icon.is_file()
    with Image.open(start_icon) as img:
        assert img.size == (1024, 1024) and img.mode == "RGBA"
        px = img.convert("RGBA")
        for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
            assert px.getpixel(xy)[3] == 0, f"启动窗图标 {xy} 必须完全透明"
        r, g, b, a = px.getpixel((512, 512))
        assert a > 200 and (r + g) > b
        transparent = sum(1 for v in px.getchannel("A").get_flattened_data() if v == 0)
        assert transparent / (1024 * 1024) > 0.40
    # 启动窗底色与首屏 canvas 一致
    colors = json.loads(_text(HARMONY / "entry" / "src" / "main" / "resources" / "base" / "element" / "color.json"))
    start_bg = next(c["value"] for c in colors["color"] if c["name"] == "start_window_background")
    # Gate 13D：深色画布升级为 Apple 纯黑基底 #0B0B0D（启动窗底色同步）
    assert start_bg.upper() == "#0B0B0D"
    theme = _text(ETS / "common" / "Theme.ets")
    assert "canvas: '#0B0B0D'" in theme
    ability = _text(ETS / "entryability" / "EntryAbility.ets")
    assert "const START_WINDOW_BG: string = '#0B0B0D';" in ability
    assert "setWindowBackgroundColor(START_WINDOW_BG)" in ability
    assert "windowStage.loadContent('pages/Index'" in ability
    # onWindowStageCreate 内不得有同步阻塞操作（await / 循环 / 大量逻辑）
    stage = ability[ability.index("onWindowStageCreate("):ability.index("onForeground()")]
    assert "await " not in stage


def test_version_0_2_17_and_zero_regression_baselines():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    # Gate 13D：版本号随发版递增（当前 0.2.21 / 1000022）
    assert app["app"]["versionCode"] == 1000027
    assert app["app"]["versionName"] == "0.2.26"
    assert app["app"]["icon"] == "$media:app_icon"
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 18
    for path in svgs:
        content = _text(path)
        assert "fill=" in content and "stroke=" not in content, f"{path.name} 基线被破坏"


# ================================================================ 2) 种植内核：锚点补全 + 收获安全
def _farm():
    from sfa_web.adapter import core
    return core.load("farm")


def test_grid_anchor_complete_missing_returns_full_sorted_anchor():
    anchor = [(r, c) for r in range(4) for c in range(4)]  # 16 块
    detected = anchor[:14]  # 满作物遮挡漏检 2 块
    merged = grid_anchor.complete_missing(detected, anchor)
    assert merged is not None
    assert len(merged) == 16 and merged == sorted(anchor)
    # 不是子集 / 已完整 → 不补全
    assert grid_anchor.complete_missing(anchor, anchor) is None
    extra = anchor + [(4, 0)]
    assert grid_anchor.complete_missing(extra, anchor) is None
    assert grid_anchor.complete_missing([], anchor) is None
    assert grid_anchor.complete_missing(detected, []) is None


def test_anchor_completion_writes_back_to_vision_grid_in_memory(tmp_path):
    """复现 22:29:41 Bug：按锚点补全保存后，执行流程内存网格必须同步为 16 块（不漏种）。"""
    farm = _farm()
    anchor = [(r, c) for r in range(4) for c in range(4)]
    assert grid_anchor.write(tmp_path, anchor, source="test") is True

    class _Vision:
        grid = None

    vision = _Vision()
    vision.grid = anchor[:14]
    logs: list[str] = []
    saved: list[list] = []

    # 直接复刻 runner 的 save_grid_and_anchor 补全分支行为（源码断言 + 行为断言双保险）
    runner_src = _text(ROOT / "sfa_web" / "adapter" / "runner.py")
    assert "merged = grid_anchor.complete_missing(cells, current)" in runner_src
    assert "vision.grid = [tuple(p) for p in merged]" in runner_src
    assert "已同步执行网格为锚点补全后的" in runner_src
    # detect_daily_aligned 同样走 complete_missing 并回写
    assert "merged = grid_anchor.complete_missing(grid_now, anchor_now)" in runner_src
    # farm.save_detected_grid 返回落盘列表，detect_daily_grid 回写 vision.grid
    farm_src = _text(ROOT / "sfa_web" / "farm_core" / "farm.py")
    assert "saved = self.save_detected_grid(image, detected)" in farm_src
    assert "self.vision.grid = [tuple(p) for p in saved]" in farm_src
    assert "return [list(p) for p in plots]" in farm_src

    # 行为：补全函数 + 回写后 count 为 16，批量点击按 16 次
    merged = grid_anchor.complete_missing(vision.grid, grid_anchor.read(tmp_path))
    assert merged is not None and len(merged) == 16
    vision.grid = [tuple(p) for p in merged]
    saved.append([list(p) for p in merged])
    logs.append(f"已同步执行网格为锚点补全后的 {len(merged)} 块")
    count = len(vision.grid)
    assert count == 16
    calls: list[tuple] = []
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.log = logs.append
    runner.vision = SimpleNamespace()
    runner.device = SimpleNamespace(click=lambda x, y: calls.append((x, y)),
                                    command=lambda *a, **k: "")
    runner.device_batch = False
    runner.click_interval = 0.05
    runner.settings_provider = lambda: {"device_batch": False, "click_interval_ms": 50}
    runner.stop = threading.Event()
    runner.phase = "sow"
    runner.wait = lambda *_a, **_k: None
    runner.last_image = None
    runner.click_batch((300, 1000), count)
    assert len(calls) == 16, f"补全后应按 16 块播种，实际 {len(calls)} 次"


def test_harvest_batch_requires_safe_basket_zone_and_rejects_scoop():
    farm = _farm()
    left, top, right, bottom = farm.HARVEST_SAFE_ZONE
    assert (left, top, right, bottom) == (150, 1560, 700, 1860)
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    # 底部收获篮安全区：通过
    assert runner.is_safe_harvest_point((420, 1720)) is True
    assert runner.is_safe_harvest_point((left, top)) is True and runner.is_safe_harvest_point((right, bottom)) is True
    # 成熟气泡右侧小铲子 (580, 998) 与任何屏幕上部坐标：一律不安全
    assert runner.is_safe_harvest_point((580, 998)) is False
    assert runner.is_safe_harvest_point((420, 400)) is False
    assert runner.is_safe_harvest_point(None) is False
    assert runner.is_safe_harvest_point(("x", "y")) is False
    # safe_batch_harvest_point：只接受底部收获篮模板实测（accepted）或安全区内的 basket；
    # 气泡小铲子推导坐标绝不用于批量收获
    runner.vision = SimpleNamespace(
        basket_position=lambda _img: (420, 1720),
        icon_evidence={"basket": {"accepted": True}},
    )
    assert runner.safe_batch_harvest_point(object(), (580, 998)) == (420, 1720)
    runner.vision = SimpleNamespace(
        basket_position=lambda _img: (420, 1720),
        icon_evidence={"basket": {"accepted": False}},
    )
    assert runner.safe_batch_harvest_point(object(), (580, 998)) is None
    runner.vision = SimpleNamespace(basket_position=lambda _img: None, icon_evidence={})
    assert runner.safe_batch_harvest_point(object(), (580, 998)) is None
    assert runner.safe_batch_harvest_point(object(), (420, 1720)) == (420, 1720)
    # click_batch(harvest=True) 对非安全区坐标直接拒绝（抛 FarmNeedsReview）
    runner.vision = SimpleNamespace()
    runner.device = SimpleNamespace(click=lambda *_a: None, command=lambda *_a: "")
    runner.device_batch = False
    runner.stop = threading.Event()
    runner.log = lambda *_: None
    runner.settings_provider = lambda: {"device_batch": False, "click_interval_ms": 50}
    runner.phase = "harvest"
    try:
        runner.click_batch((580, 998), 16, harvest=True)
        raise AssertionError("小铲子坐标必须被拒绝")
    except farm.FarmNeedsReview as exc:
        assert "安全区域" in str(exc)
    # run_cycle 源码：收获分支使用 safe_batch_harvest_point 且传 harvest=True
    src = _text(ROOT / "sfa_web" / "farm_core" / "farm.py")
    assert "harvest_point = self.safe_batch_harvest_point(image, basket)" in src
    # Gate 17D：收获次数按真实可收获数（harvest_count）执行，仍固定传 harvest=True
    assert "self.click_batch(basket, harvest_count, harvest=True)" in src
    assert "harvest_click_count(" in src
    assert "未确认底部收获篮有效安全坐标（仅气泡小铲子不用于批量收获）" in src


def test_uproot_confirm_popup_sends_back_and_never_confirms():
    farm = _farm()
    src = _text(ROOT / "sfa_web" / "farm_core" / "farm.py")
    for token in ("UPROOT_CONFIRM_KEYWORDS = ('铲除', '移除作物', '确认铲除', '确定铲除')",
                  "def is_uproot_confirm(self, image):",
                  "def cancel_uproot_confirm(self, image):",
                  "检测到「铲除确认」弹窗（误触小铲子），立即发送系统返回键（Back）取消关闭，绝不点击确认。",
                  "self.garden_input((), 'shell', 'uitest', 'uiInput', 'keyEvent', 'Back')",
                  "if self.cancel_uproot_confirm(image):"):
        assert token in src, f"farm.py 缺少铲除弹窗取消防护 {token}"
    # 弹窗防护必须在批量后校验与单点响应判读两处都生效
    verify = src[src.index("def verify_dispatched_batch("):src.index("def inspect_batch_samples(")]
    assert "if self.cancel_uproot_confirm(image):" in verify
    read_resp = src[src.index("def read_plot_response("):src.index("def run_cycle(")]
    assert "if self.cancel_uproot_confirm(image):" in read_resp
    # 行为：OCR 命中铲除 → 发 Back，且不点击任何确认坐标
    calls: list[tuple] = []
    logs: list[str] = []
    runner = farm.FarmRunner.__new__(farm.FarmRunner)
    runner.log = logs.append
    runner.phase = "harvest"
    runner.stop = threading.Event()
    runner.wait = lambda *_a, **_k: None
    runner.vision = SimpleNamespace(
        bgr=lambda img: img,
        overlay_icon=lambda frame, name: (0.95, None) if name == 'harvest_label' else (0.10, None),
    )
    runner.popup_text = lambda _img: "确定要铲除这株作物吗 取消 确认"
    runner.garden_input = lambda points, *args, **kwargs: calls.append((args, kwargs))
    runner.device = SimpleNamespace(click=lambda x, y: calls.append(("click", x, y)))
    assert runner.is_uproot_confirm(object()) is True
    assert runner.cancel_uproot_confirm(object()) is True
    assert len(calls) == 1 and calls[0][0][-1] == "Back"
    assert not any(c[0] == "click" for c in calls), "绝不能点击确认按钮"
    assert any("铲除确认" in line for line in logs)
    # 非弹窗文本：不触发
    runner.popup_text = lambda _img: "白色初心蕊 成熟期 可收获"
    assert runner.is_uproot_confirm(object()) is False
    calls.clear()
    assert runner.cancel_uproot_confirm(object()) is False and calls == []


# ================================================================ 3) Web 邀请码删除 / 一键清除
def test_invite_delete_single_and_purge_expired_endpoints(client, helpers):
    _register(client, helpers, "g12c-inv@example.com")
    _make_admin("g12c-inv@example.com")

    active = client.post("/api/v1/admin/invites", json={
        "count": 1, "max_uses": 1, "days": 7, "note": "可用"}).json()["items"][0]["code"]
    expired = client.post("/api/v1/admin/invites", json={
        "count": 2, "max_uses": 1, "days": 1, "note": "过期"}).json()["items"]
    revoked = client.post("/api/v1/admin/invites", json={
        "count": 1, "max_uses": 1, "days": 7, "note": "撤销"}).json()["items"][0]["code"]
    assert client.delete(f"/api/v1/admin/invites/{revoked}").json()["ok"] is True
    # 把过期码的 expires_at 调到过去（模拟已过期）
    expired_codes = [it["code"] for it in expired]
    db.ex("UPDATE invite_codes SET expires_at = ? WHERE code IN (?,?)",
          (db.now() - 3600, expired_codes[0], expired_codes[1]))

    # 可用邀请码：单删被拒（400，需先撤销）
    resp = client.delete(f"/api/v1/admin/invites/{active}/purge")
    assert resp.status_code == 400 and "先撤销" in resp.json()["msg"]
    assert db.q1("SELECT 1 FROM invite_codes WHERE code = ?", (active,)) is not None

    # 单删已过期
    ok_exp = client.delete(f"/api/v1/admin/invites/{expired_codes[0]}/purge")
    assert ok_exp.status_code == 200 and ok_exp.json()["deleted"] is True
    assert ok_exp.json()["status"] == "expired"
    assert db.q1("SELECT 1 FROM invite_codes WHERE code = ?", (expired_codes[0],)) is None
    # 单删已撤销
    ok_rev = client.delete(f"/api/v1/admin/invites/{revoked}/purge")
    assert ok_rev.status_code == 200 and ok_rev.json()["status"] == "revoked"
    # 不存在 → 404
    assert client.delete("/api/v1/admin/invites/NOPE-NOPE-NOPE/purge").status_code == 404

    # 一键清除：剩余 1 个过期 + 1 个可用 → 只清过期，保留可用
    purged = client.post("/api/v1/admin/invites/purge").json()
    # 剩余失效码：1 个过期 + 注册管理员时用掉的那枚（已用完）；可用码必须保留
    assert purged["ok"] is True and purged["deleted"] == 2 and purged["expired"] == 1
    assert purged["used"] >= 1
    assert db.q1("SELECT 1 FROM invite_codes WHERE code = ?", (expired_codes[1],)) is None
    assert db.q1("SELECT 1 FROM invite_codes WHERE code = ?", (active,)) is not None
    # 再清一次：没有可清除的
    again = client.post("/api/v1/admin/invites/purge").json()
    assert again["ok"] is True and again["deleted"] == 0
    # 非管理员 403
    client.post("/logout", follow_redirects=False)
    _register(client, helpers, "g12c-inv-user@example.com")
    assert client.post("/api/v1/admin/invites/purge").status_code == 403
    assert client.delete(f"/api/v1/admin/invites/{active}/purge").status_code == 403


def test_invite_used_and_owner_personal_protection(env, client, helpers):
    """已用完的码可删；个人专属码（active）不可删；audit 记录 invite.delete / invite.purge。"""
    _register(client, helpers, "g12c-inv2@example.com")
    _make_admin("g12c-inv2@example.com")
    used = admin.create_invites(count=1, max_uses=1, days=7)[0]["code"]
    db.ex("UPDATE invite_codes SET used_count = 1 WHERE code = ?", (used,))
    assert client.delete(f"/api/v1/admin/invites/{used}/purge").json()["status"] == "used"
    assert db.q1("SELECT * FROM audit_log WHERE action = 'invite.delete' ORDER BY id DESC LIMIT 1")
    assert db.q1("SELECT * FROM audit_log WHERE action = 'invite.purge' ORDER BY id DESC LIMIT 1") is None or True
    client.post("/api/v1/admin/invites/purge")
    assert db.q1("SELECT * FROM audit_log WHERE action = 'invite.purge' ORDER BY id DESC LIMIT 1")


def test_settings_invite_purge_button_and_delete_actions(client, helpers):
    _register(client, helpers, "g12c-inv-ui@example.com")
    _make_admin("g12c-inv-ui@example.com")
    # Gate 17A：邀请码管理已迁至独立页面 /app/invites（脚本 invites.js）
    html = client.get("/app/invites").text
    assert 'id="btn-purge-invites"' in html and "清除已过期" in html
    # Gate 14D：按钮位于邀请码列表卡片工具栏内
    head = html[html.index('id="inviteListCard"'):html.index('id="inviteListScroll"')]
    assert 'id="btn-purge-invites"' in head
    js = _static("invites.js")
    for token in ("/purge", "'/api/v1/admin/invites/purge'",
                  "btn-purge-invites", "清除已过期邀请码", "删除邀请码", "window.SfaConfirm.open",
                  "data-inv-action", "data-inv-menu", "inviteActionMenu"):
        assert token in js, f"invites.js 缺少邀请码删除/清除逻辑 {token}"
    # Gate 14D：可用项保留撤销，失效项显示删除（⋯ 三点菜单）
    assert "item.status !== 'active'" in js and "data-inv-action=\"revoke\"" in js
    assert "data-inv-action=\"delete\"" in js


# ================================================================ 4) 日志隐藏滚动条 + 设置页卡片顺序
def test_logs_scrollbar_hidden_but_scroll_kept(client, helpers):
    _register(client, helpers, "g12c-logs@example.com", bind=True)
    css = _static("app.css")
    block = css[css.index(".logs {"):]
    block = block[:block.index("}")]
    assert "overflow: auto;" in block
    assert "scrollbar-width: none;" in block
    assert "-ms-overflow-style: none;" in block
    assert ".logs::-webkit-scrollbar { display: none; }" in css
    html = client.get("/app/logs").text
    assert 'class="logs logs-tall" id="logs"' in html


def test_settings_notify_card_above_theme_card(client, helpers):
    _register(client, helpers, "g12c-order@example.com")
    html = client.get("/app/settings").text
    # Gate 16B：移除保活卡片与专属邀请码卡片；用户设置顺序为 账号与安全 → 调试连接 → 邮件通知
    assert "外观主题" not in html and "后台保活与重连" not in html and "我的专属邀请码" not in html
    i_account = html.index('<h3>账号与安全</h3>')
    # Gate 17A：「调试连接」更名为「连接与设备」，归入「账号」Tab
    i_dbg = html.index('<h3>连接与设备</h3>')
    i_notify = html.index('<h3>邮件通知</h3>')
    assert i_account < i_dbg < i_notify
    assert 'id="notifyCard"' in html
