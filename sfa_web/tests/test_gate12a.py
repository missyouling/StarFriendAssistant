"""Gate 12A：P0 修复 App v0.2.15 长音频保活回归 + Web 全站细节精修与手风琴折叠 +
极简 README 与含 frps 的一键 docker-compose.yml。

覆盖：
  1. App 长音频保活防回归：
     - KeepAlive.isAlive()/ensure() 真实存活校验（句柄 + 长时任务），apply 早退不再只看状态枚举；
       写入连续失败自动重建（rebuildAudio）；AVSession + AUDIO_PLAYBACK + STREAM_USAGE_GAME +
       CONCURRENCY_MIX_WITH_OTHERS 四件套仍在；
     - Credential 进程内隧道/令牌镜像（cachedTunnel），tick 不再每 5 秒查 AssetStore；
     - TunnelWatchdog.startTunnelCore 不再把 healTunnelParams 当启动门禁提前 return；
       ensureKeepAlive 幂等拉起（手动 / 自愈 / 看门狗重连 / 周期巡检共用）；
     - 版本 0.2.15 / 1000016 + 5 项零回归基线；
  2. 左上角页面标题（base.html topbar-title + 各页标题注入）；
  3. 连接向导：准备气泡解除裁切（prep-panel overflow visible + z-index）、
     AGC 未配置时通道 A 灰态不可用默认通道 B / 配置后立即激活；
  4. 服务状态页：删除蓝色提示框与绿色完成文案、通栏全宽推送按钮、按钮文案随升级状态联动；
  5. 自动种植页：单行顶栏（无换行）、删两按钮、云端视觉按 vlm_ready 禁用、关闭星空提示反向显隐、
     样本「查看」接口返回可序列化像素（不再 500）；
  6. 识别与定位管理：删除 4 处冗余文案、迁入「重新检测地块」、按钮 nowrap；
  7. 设置页：系统设置 4 卡 + 邀请码 2 卡手风琴（默认折叠、互斥展开）、AGC 参数卡、
     VLM/SMTP .env 回显；
  8. docker-compose.yml（sfa-web + frps）语法与 deploy/frps.toml、.env.example、README。
"""
from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

from PIL import Image
from sfa_web import agc_signing, db, system_settings

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"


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


# ================================================================ 1) App 长音频保活防回归
def test_keepalive_real_liveness_check_and_rebuild():
    src = _text(ETS / "service" / "KeepAlive.ets")
    for token in (
        "static isAlive(): boolean",
        "if (KeepAlive.status.state !== KeepAliveState.ACTIVE) {",
        "if (!KeepAlive.backgroundTaskActive) {",
        "if (KeepAlive.activeAudio && (KeepAlive.renderer === null || KeepAlive.session === null)) {",
        "if (KeepAlive.activeLocation && !KeepAlive.locationListening) {",
        "static async ensure(context: common.UIAbilityContext, audioOn: boolean,",
        "if (KeepAlive.isAlive()\n      && KeepAlive.activeAudio === audioOn",
        "WRITE_FAIL_LIMIT: number = 3;",
        "KeepAlive.writeFailures += 1;",
        "await KeepAlive.rebuildAudio('writeData 回调停摆');",
        "private static async rebuildAudio(reason: string = 'keepalive unhealthy'): Promise<void>",
    ):
        assert token in src, f"KeepAlive.ets 缺少 Gate 12A 保活修复 {token}"
    # 早退必须走真实存活校验（不能只比较状态枚举）
    assert "KeepAlive.status.state === KeepAliveState.ACTIVE\n      && KeepAlive.activeAudio === audioOn" not in src
    # 四件套基线仍在
    for token in ("STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS", "avSession.createAVSession",
                  "BG_MODE_AUDIO: string = 'audioPlayback'", "setAVPlaybackState", "session.activate()"):
        assert token in src, f"KeepAlive 基线被破坏：缺少 {token}"
    assert "setSilentModeAndMixWithOthers" not in src


def test_credential_caches_tunnel_and_token_in_memory():
    cred = _text(ETS / "service" / "Credential.ets")
    for token in ("private static tunnelCache: TunnelParams | null = null;",
                  "private static tunnelLoaded: boolean = false;",
                  "if (Credential.tunnelLoaded) {",
                  "static cachedTunnel(): TunnelParams | null {",
                  "return Credential.tunnelLoaded ? Credential.tunnelCache : null;",
                  "if (Credential.tokenCache.length > 0) {"):
        assert token in cred, f"Credential.ets 缺少 Gate 12A 内存镜像 {token}"
    # save / saveTunnel 同步刷新缓存；clear 清空缓存
    assert cred.count("Credential.tunnelLoaded = true;") >= 3
    assert "Credential.tunnelCache = null;\n    Credential.tunnelLoaded = false;" in cred


def test_watchdog_never_gates_start_on_heal_and_ensures_keepalive():
    wd = _text(ETS / "service" / "TunnelWatchdog.ets")
    # 旧门禁必须被移除：heal 失败不再跳过 TunnelBridge.start / KeepAlive
    assert "if (!(await TunnelWatchdog.healTunnelParams())) {" not in wd
    for token in ("if (!(await Credential.hasValidTunnel())) {",
                  "await TunnelWatchdog.healTunnelParams();",
                  "private static async ensureKeepAlive(ctx: common.UIAbilityContext): Promise<void>",
                  "await TunnelWatchdog.ensureKeepAlive(ctx);",
                  "KeepAlive.isAlive()",
                  "if (!Credential.isValidTunnel(Credential.cachedTunnel())) {",
                  "KeepAlive.ensure(ctx, TunnelWatchdog.keepAliveAudio, TunnelWatchdog.keepAliveLocation)",
                  "KeepAlive.apply(ctx, TunnelWatchdog.keepAliveAudio, TunnelWatchdog.keepAliveLocation)"):
        assert token in wd, f"TunnelWatchdog.ets 缺少 Gate 12A 保活托管 {token}"
    # tick 中 ensureKeepAlive 在 linkStatus 之前执行（每轮巡检都确认保活存活）
    tick = wd[wd.index("private static async tick()"):wd.index("private static async handleAuthRevoked")]
    assert tick.index("ensureKeepAlive") < tick.index("api.linkStatus()")
    # 启动失败路径也确保保活不熄灭
    core = wd[wd.index("private static async startTunnelCore()"):wd.index("private static async ensureKeepAlive")]
    assert core.count("await TunnelWatchdog.ensureKeepAlive(ctx);") == 2


def test_version_0_2_15_and_zero_regression_baselines():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000016
    assert app["app"]["versionName"]
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge
    for path in (HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
                 HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media" / "app_icon.png"):
        with Image.open(path) as img:
            assert img.size == (1024, 1024) and img.mode == "RGBA"
    svgs = sorted((HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media").glob("ic_*.svg"))
    assert len(svgs) >= 17
    for path in svgs:
        content = _text(path)
        assert "fill=" in content and "stroke=" not in content, f"{path.name} 基线被破坏"


# ================================================================ 2) 左上角页面标题
def test_topbar_page_title_on_every_page(client, helpers):
    _register(client, helpers, "g12a-title@example.com", bind=True)
    base = _template("base.html")
    assert 'id="pageTitle"' in base and "topbar-title" in base
    assert "<h1" not in base  # 不用 h1 大标题
    css = _static("app.css")
    assert ".topbar-title" in css
    titles = {
        "/app/onboarding": "连接向导",
        "/app/status": "服务状态",
        "/app/farm": "自动种植",
        "/app/logs": "运行日志",
        "/app/settings": "设置",
    }
    for route, title in titles.items():
        html = client.get(route).text
        m = re.search(r'<div class="topbar-title"[^>]*>([^<]*)</div>', html)
        assert m and m.group(1).strip() == title, f"{route} 左上角标题应为 {title}"


# ================================================================ 3) 连接向导：气泡裁切 + AGC 门禁
def test_onboarding_prep_tip_not_clipped():
    css = _static("app.css")
    panel = css[css.index(".prep-panel {"):]
    panel = panel[:panel.index("}")]
    assert "overflow: visible" in panel and "z-index" in panel
    html = _template("onboarding.html")
    assert 'class="panel prep-panel" id="onboardingPrep"' in html
    tip = css[css.index(".prep-tip {"):]
    tip = tip[:tip.index("}")]
    assert "z-index" in tip


def test_onboarding_channel_a_gated_by_agc_config(client, helpers, monkeypatch):
    for name in ("AGC_CLIENT_ID", "AGC_CLIENT_SECRET", "AGC_APP_ID",
                 "AGC_PROFILE_ID", "AGC_RESIGN_CMD"):
        monkeypatch.delenv(name, raising=False)
    _register(client, helpers, "g12a-onb@example.com")
    assert agc_signing.configured() is False
    html = client.get("/app/onboarding").text
    # 未配置 AGC：通道 A 不可用、默认通道 B、明确标注
    assert 'data-agc-configured="0"' in html
    assert 'data-app-available="0"' in html
    assert 'data-default-channel="frp"' in html
    assert "未配置 AGC 自动签发，请使用通道 B" in html
    tab_a = re.search(r'<button[^>]*id="channelA"[^>]*>', html).group(0)
    assert "full" in tab_a and 'aria-disabled="true"' in tab_a
    # JS：不可用时点通道 A 自动落回通道 B
    js = _static("onboarding.js")
    for token in ("channelAUnavailable", "data-agc-configured", "未配置 AGC 自动签发，请使用通道 B"):
        assert token in js, f"onboarding.js 缺少 AGC 门禁 {token}"

    # 管理员在系统设置保存 AGC 参数后通道 A 立即激活
    system_settings.update({"agc_client_id": "cid", "agc_client_secret": "csecret",
                            "agc_app_id": "app-1", "agc_profile_id": "prof-1",
                            "agc_resign_cmd": "true"})
    assert agc_signing.configured() is True
    html2 = client.get("/app/onboarding").text
    assert 'data-agc-configured="1"' in html2
    assert 'data-app-available="1"' in html2
    assert 'data-default-channel="app"' in html2
    assert "未配置 AGC 自动签发，请使用通道 B" not in html2
    tab_a2 = re.search(r'<button[^>]*id="channelA"[^>]*>', html2).group(0)
    assert 'aria-disabled="true"' not in tab_a2


# ================================================================ 4) 服务状态页升级卡
def test_status_release_card_redesigned(client, helpers):
    _register(client, helpers, "g12a-status@example.com", bind=True)
    html = client.get("/app/status").text
    # 删除蓝色提示框与按钮右侧绿色完成文案
    assert 'id="relNotice"' not in html
    assert 'id="relHint"' not in html
    assert "推送安装期间手机端星空助手会被重启" not in html
    # 通栏全宽推送按钮 + 默认文案「推送客户端」
    assert 'id="btnPushUpgrade">推送客户端</button>' in html
    css = _static("app.css")
    btn = css[css.index(".release-btn {"):]
    btn = btn[:btn.index("}")]
    assert "width: 100%" in btn
    assert ".release-btn.is-muted" in css
    js = _static("release.js")
    for token in ("下发安装包…", "安装中，等待重连…", "客户端已上线", "已是最新",
                  "BUTTON_TEXT", "setButton", "is-muted", "升级完成，手机已重连"):
        assert token in js, f"release.js 缺少按钮状态联动 {token}"
    assert "relHint" not in js and "relNotice" not in js
    assert "window.confirm" not in js


# ================================================================ 5) 自动种植页
def test_farm_single_row_topbar_and_no_removed_buttons(client, helpers):
    _register(client, helpers, "g12a-farm@example.com", bind=True)
    html = client.get("/app/farm").text
    bar = html[html.index('id="farmActionBar"'):]
    bar = bar[:bar.index("</section>")]
    assert 'id="btn-toggle"' in bar and 'id="task-badge"' in bar
    # Gate 12B：倒计时/提示条已移到主控卡外部正下方（独立通栏轻提示条）
    assert 'id="live"' in html and 'id="live"' not in bar
    assert 'class="farm-status-bar"' in html
    assert 'id="btn-redetect"' not in html and 'id="btn-resume"' not in html
    assert "按当前花园状态继续" not in html
    assert "action-bar-single" in html and "action-main-row" in html
    css = _static("app.css")
    single = css[css.index(".action-bar-body.action-bar-single {"):]
    single = single[:single.index("}")]
    assert "flex-wrap: nowrap" in single
    # Gate 18A：重新检测地块迁入设置页「样本与识别」工具箱
    recog = _template("_settings_samples.html")
    assert 'id="btnSampleRedetect"' in recog and "地块识别诊断" in recog


def test_farm_vlm_gate_and_close_star_hint_reversed(client, helpers, monkeypatch):
    _register(client, helpers, "g12a-vlm@example.com", bind=True)
    html = client.get("/app/farm").text
    assert 'id="cloud-vlm-row"' in html
    assert "管理员未配置视觉模型" in html
    js = _static("farm.js")
    for token in ("applyVlmGate", "cloud-vlm-row", "box.disabled = !vlmReady",
                  "cloud-vlm-hint", "paintCloseStarHint", "hint.hidden = !!box.checked",
                  "o-close-star"):
        assert token in js, f"farm.js 缺少 VLM/提示条逻辑 {token}"
    # 未配置时 meta.cloud_vlm_ready 为 false；配置后为 true
    for name in ("SFA_VLM_BASE_URL", "SFA_VLM_API_KEY", "SFA_VLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    db.ex("DELETE FROM system_settings WHERE key LIKE 'vlm_%'")
    meta = client.get("/api/v1/meta").json()
    assert meta["cloud_vlm_ready"] is False
    system_settings.update({"vlm_enabled": True, "vlm_base_url": "https://api.example.com/v1",
                            "vlm_api_key": "sk-x", "vlm_model": "m1"})
    assert client.get("/api/v1/meta").json()["cloud_vlm_ready"] is True


def test_calibrate_previews_returns_serializable_items(client, helpers):
    """「已采集 XX 个样本 [查看]」点不开的根因回归：接口必须返回 JSON 可序列化的像素条目。"""
    _register(client, helpers, "g12a-samples@example.com", bind=True)
    _make_admin("g12a-samples@example.com")
    helpers.login_as(client, "g12a-samples@example.com")
    resp = client.get("/api/v1/calibrate/previews")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    items = body["items"]
    assert isinstance(items, list) and len(items) >= 1
    sample = items[0]
    for key in ("title", "group", "mime", "pixels"):
        assert key in sample, f"previews 条目缺少 {key}"
    assert sample["mime"] == "image/png"
    raw = base64.b64decode(sample["pixels"])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.width > 0 and img.height > 0
    # 前端按 pixels/mime/title/group 渲染，且「查看」按钮已接线
    js = _static("calibrate.js")
    for key in ("item.pixels", "item.mime", "item.title", "item.group", "showPreviews",
                "window.SfaCalibrate"):
        assert key in js, f"calibrate.js 缺少样本查看 {key}"
    # Gate 18A/20J：普通用户种植页不再挂样本预览；样本入口已移除，统一由样本库查看图片
    farm_js = _static("farm.js")
    assert "SfaCalibrate.previews()" not in farm_js and "SfaCalibrate.refreshSeedStatus" not in farm_js
    assert "SfaCalibrate.previews()" not in _static("samples.js")
    assert "查看已保存框选预览" not in _template("_settings_samples.html")


# ================================================================ 6) 识别与定位管理页
def test_recognition_page_texts_removed_and_buttons_nowrap(client, helpers):
    # Gate 18A：旧识别页退役，统一重构为设置页第 6 Tab「样本与识别」
    _register(client, helpers, "g12a-recog@example.com", bind=True)
    resp = client.get("/app/recognition", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/app/farm"
    partial = _template("_settings_samples.html")
    for gone in ("识别与定位管理为「自动种植」的二级页面",
                 "按设备指纹与截图尺寸隔离，阈值与参考区域来自上游 v0.2.53",
                 "「重新识别页面位置」会截取当前手机画面",
                 "四角校准写入 confirmed_board；样本查看复用上游 saved_previews"):
        assert gone not in partial, f"样本管理页仍残留冗余文案：{gone}"
    assert 'id="btnSampleRedetect"' in partial and "地块识别诊断" in partial
    assert 'id="btnSampleCorners"' in partial and 'id="btnSamplePreviews"' not in partial
    css = _static("app.css")
    assert ".nowrap" in css and "white-space: nowrap" in css
    assert ".recognition-actions" in css
    js = _static("samples.js")
    assert "redetectGarden" in js and "/api/v1/farm/detect" in js


# ================================================================ 7) 设置页手风琴 + AGC 卡 + .env 回显
def test_settings_accordion_all_cards_default_collapsed(client, helpers):
    _register(client, helpers, "g12a-set@example.com")
    _make_admin("g12a-set@example.com")
    html = client.get("/app/settings").text
    # 系统设置 4 张卡片（vlm / smtp / policy / agc）全部 drawer 默认折叠
    for name in ("vlm", "smtp", "policy", "agc"):
        assert f'data-drawer="{name}"' in html, f"系统设置缺少抽屉 {name}"
        assert f'id="{name}Body" hidden' in html, f"{name} 抽屉必须默认折叠"
    # Gate 17A：邀请码列表迁至独立页面 /app/invites（KPI + 工具栏 + 隐藏滚动条列表）
    invites_html = client.get("/app/invites").text
    assert 'id="inviteListCard"' in invites_html and 'id="inviteListScroll"' in invites_html
    assert 'id="inviteKpiGrid"' in invites_html
    # Gate 14C：用户管理迁至 /app/users 独立页，设置页不再包含用户详情模块
    assert 'id="userModuleCard"' not in html and 'id="panelUsers"' not in html
    # Gate 14B：S3 对象存储与聊天清理抽屉同样默认折叠
    assert 'data-drawer="s3"' in html and 'id="s3Body" hidden' in html
    # AGC 参数卡片字段齐全
    for fid in ("a-agc-client-id", "a-agc-client-secret", "a-agc-app-id",
                "a-agc-profile-id", "a-agc-resign-cmd", "a-agc-api-base", "a-agc-token-url"):
        assert f'id="{fid}"' in html, f"设置页缺少 AGC 字段 {fid}"
    js = _static("settings.js")
    for token in ("collapseOthers", "paintAgc", "agc_configured", "agc_client_id",
                  "a-agc-client-id", "a-agc-client-secret", "a-agc-resign-cmd",
                  "policySummary"):
        assert token in js, f"settings.js 缺少手风琴/AGC 逻辑 {token}"
    # Gate 17A：邀请码列表摘要迁至 invites.js
    assert "inviteListSummary" in _static("invites.js")
    # 手风琴互斥：展开一张自动收起同面板其他卡片
    assert "collapseOthers(name, card.parentElement)" in js


def test_agc_settings_saved_and_env_echo(env, client, helpers, monkeypatch):
    for name in ("AGC_CLIENT_ID", "AGC_CLIENT_SECRET", "AGC_APP_ID",
                 "AGC_PROFILE_ID", "AGC_RESIGN_CMD"):
        monkeypatch.delenv(name, raising=False)
    _register(client, helpers, "g12a-agc@example.com")
    _make_admin("g12a-agc@example.com")
    initial = client.get("/api/v1/admin/settings").json()["settings"]
    assert initial["agc_configured"] is False
    saved = client.patch("/api/v1/admin/settings", json={
        "agc_client_id": "cid", "agc_client_secret": "csecret", "agc_app_id": "app-1",
        "agc_profile_id": "prof-1", "agc_resign_cmd": "true"}).json()["settings"]
    assert saved["agc_configured"] is True
    assert saved["agc_has_client_secret"] is True
    assert "csecret" not in json.dumps(saved, ensure_ascii=False)
    # 留空提交不覆盖密钥
    again = client.patch("/api/v1/admin/settings", json={"agc_client_secret": ""}).json()
    assert again["settings"]["agc_has_client_secret"] is True

    # .env 回显：DB 未配置时用环境变量填充（VLM / SMTP / AGC）
    db.ex("DELETE FROM system_settings WHERE key LIKE 'agc_%' OR key LIKE 'smtp_%' OR key LIKE 'vlm_%'")
    monkeypatch.setenv("SFA_VLM_BASE_URL", "https://env.example.com/v1")
    monkeypatch.setenv("SFA_VLM_API_KEY", "sk-env-key")
    monkeypatch.setenv("SFA_VLM_MODEL", "env-model")
    monkeypatch.setenv("SFA_SMTP_HOST", "smtp.env.example.com")
    monkeypatch.setenv("SFA_SMTP_FROM", "noreply@env.example.com")
    monkeypatch.setenv("SFA_SMTP_PASS", "env-pass")
    monkeypatch.setenv("AGC_CLIENT_ID", "env-cid")
    monkeypatch.setenv("AGC_CLIENT_SECRET", "env-secret")
    monkeypatch.setenv("AGC_APP_ID", "env-app")
    monkeypatch.setenv("AGC_PROFILE_ID", "env-prof")
    monkeypatch.setenv("AGC_RESIGN_CMD", "true")
    from sfa_web import config

    config.configure()
    view = system_settings.public_safe()
    assert view["vlm_base_url"] == "https://env.example.com/v1"
    assert view["vlm_model"] == "env-model"
    assert view["vlm_has_api_key"] is True and view["vlm_env_fallback"] is True
    assert view["smtp_host"] == "smtp.env.example.com"
    assert view["smtp_has_password"] is True and view["smtp_env_fallback"] is True
    assert view["agc_client_id"] == "env-cid" and view["agc_configured"] is True
    assert "env-secret" not in json.dumps(view, ensure_ascii=False)
    # Gate 17A：单源化 —— .env 三项齐全也不能绕开「启用视觉模型」开关
    assert system_settings.cloud_model_endpoint() is None
    system_settings.update({"vlm_enabled": True})
    assert system_settings.cloud_model_endpoint()["model"] == "env-model"
    # SMTP 在线修改：DB 写入后优先于 .env，且只改一个字段不清空其余
    system_settings.update({"smtp_host": "smtp.db.example.com"})
    merged = system_settings.smtp_settings()
    assert merged["host"] == "smtp.db.example.com"
    assert merged["from_addr"] == "noreply@env.example.com"
    assert merged["password"] == "env-pass"


# ================================================================ 8) compose / env / README
def test_docker_compose_orchestrates_sfa_web_and_frps():
    compose = _text(ROOT / "docker-compose.yml")
    assert "\t" not in compose, "docker-compose.yml 不得含 Tab（YAML 非法）"
    assert compose.lstrip().startswith("#")
    for token in ("services:", "  sfa-web:", "  frps:", "network_mode: host",
                  "dockerfile: sfa_web/Dockerfile", "env_file:", "./deploy/frps.toml:/etc/frp/frps.toml",
                  "./data:/data", "read_only: true"):
        assert token in compose, f"docker-compose.yml 缺少 {token}"
    # 缩进层级：services 下恰有两个顶层服务
    services = re.findall(r"^  ([a-z0-9-]+):$", compose, flags=re.M)
    assert services == ["sfa-web", "frps"], services
    # frps 模板指向 sfa-web 内部鉴权插件，且不含 auth.token
    frps = _text(ROOT / "deploy" / "frps.toml")
    assert 'path = "/internal/frp-auth"' in frps
    assert 'addr = "http://127.0.0.1:8100"' in frps
    assert "auth.token" not in frps and "auth.method" not in frps
    assert "allowPorts" in frps and "ops = [\"Login\", \"NewProxy\"]" in frps
    # .env.example 标注 SMTP 必填、VLM / AGC 可选
    env_sample = _text(ROOT / ".env.example")
    assert "SFA_SMTP_HOST" in env_sample and "SMTP 发信参数（必填" in env_sample
    assert "SFA_VLM_BASE_URL" in env_sample and "AGC_CLIENT_ID" in env_sample
    assert "SFA_SECRET_KEY" in env_sample and "SFA_PUBLIC_URL" in env_sample
    # README 精简 + 一键部署 + 致谢
    readme = _text(ROOT / "README.md")
    assert "docker compose up -d --build" in readme
    assert "https://github.com/weiv123/StarFriendAssistant" in readme
    assert "免责声明" in readme
    assert "docker-compose.yml" in readme and ".env.example" in readme
    # Gate 14I：README 全面重构为完整部署 / 架构 / 配置文档，允许更长但不得保留旧桌面版内容
    assert len(readme.splitlines()) < 420, "README 过于冗长"
    assert "StarFriendAssistant.exe" not in readme
