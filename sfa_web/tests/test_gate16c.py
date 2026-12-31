"""Gate 16C：清理 sfa_android + 管理员身份解耦/多管理员分级保护 + 密码二次确认/显隐 +
单通道互斥换绑 + 聊天名片在线态统一 + 智能助手 @提及/边界 + 种植同步与 App v0.2.25 升级修复。

覆盖：
  1. 初始管理员换绑邮箱后仍具管理权限，可用新邮箱 + 密码登录 /admin，启动初始化不再按 .env 绑定；
  2. 多管理员授权 / 仅初始管理员可撤销与删除授权管理员 / 初始管理员不可降级、封禁、删除（403）；
  3. 修改密码二次确认不一致返回 400；
  4. 单通道互斥换绑：未确认 409，confirm_switch=true 单事务原子解绑旧通道 + 旧令牌失效；
  5. 聊天名片在线态与 /ws/chat 绿点同口径（隧道在线单独字段）；
  6. 总群 @ 成员列表置顶「星空小助手」；知识库阈值外直接拒答不调模型，命中不截断；
  7. close_star_after_planting 默认 True、换绑保留用户种植配置、空作物启动 400 拦截、
     推送升级前 tconn 瞬断自动重试；鸿蒙 v0.2.25 静态约束。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import (
    admin,
    channels,
    chat,
    cloud_vlm,
    config,
    db,
    farm_config,
    nicknames,
    security,
    system_settings,
    tunnel,
    upgrade,
)
from sfa_web.services import chat_bot, chat_bot_kb

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"

GLOBAL = chat.GLOBAL_ROOM
INITIAL_PASSWORD = "InitPass1234"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _insert_user(email: str, *, role: str = "user", allowed_channel: str = "any",
                 is_initial_admin: int = 0, password: str = "") -> int:
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    nick = nicknames.ADMIN_NICKNAME if role == "admin" else nicknames.pick_nickname(email, taken)
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, '', ?, ?, ?)",
        (email, role, int(is_initial_admin), nick, version, stamp, stamp, allowed_channel,
         security.hash_password(password) if password else "", stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client, helpers, email: str) -> int:
    response, _invite = helpers.register(client, email)
    assert response.status_code == 303, response.text
    return helpers.user_id(email)


def _claim(client, helpers, email: str) -> dict:
    client.cookies.clear()
    resp = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _last_code(env_path: Path, email: str) -> str:
    log = (env_path / "mail.log").read_text(encoding="utf-8")
    found = re.findall(rf"to: {re.escape(email)}[\s\S]{{0,200}}?(\d{{6}})", log)
    assert found, f"mail.log 中没有发给 {email} 的验证码"
    return found[-1]


def _active_devices(user_id: int) -> list[dict]:
    return db.q("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id", (user_id,))


def _configure_vlm() -> None:
    system_settings.update({
        "vlm_enabled": True, "vlm_provider": "openai",
        "vlm_base_url": "https://primary.example/v4", "vlm_model": "primary-model",
        "vlm_api_key": "sk-primary-secret", "vlm_timeout": 30,
    })


# ================================================================ 1) 管理员身份与邮箱解耦
def test_initial_admin_email_change_keeps_admin_and_admin_login(client, helpers, env, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "legacy-env-admin@example.com")
    monkeypatch.setenv("ADMIN_PASSWORD", "EnvPass9999")
    config.configure()
    adm_id = _insert_user("root-admin@example.com", role="admin", is_initial_admin=1,
                          password=INITIAL_PASSWORD)
    assert int(db.q1("SELECT is_initial_admin FROM users WHERE id = 1")["is_initial_admin"]) == 1

    # 启动初始化绝不被 .env 的 ADMIN_EMAIL 覆盖或重置
    assert admin.ensure_default_admin() is False
    assert db.q1("SELECT 1 FROM users WHERE email = 'legacy-env-admin@example.com'") is None
    stored = db.q1("SELECT password_hash FROM users WHERE id = ?", (adm_id,))["password_hash"]
    assert security.verify_password(stored, "EnvPass9999") is False

    login = _client_as(client.app, adm_id)
    new_email = "root-admin-new@example.com"
    code_resp = login.post("/api/v1/settings/user/email/code", json={"new_email": new_email})
    assert code_resp.status_code == 200, code_resp.text
    code = _last_code(env, new_email)
    confirm = login.post("/api/v1/settings/user/email/confirm",
                         json={"new_email": new_email, "code": code})
    assert confirm.status_code == 200 and confirm.json()["email"] == new_email
    row = db.q1("SELECT * FROM users WHERE id = ?", (adm_id,))
    assert row["email"] == new_email
    assert row["role"] == "admin" and int(row["is_initial_admin"]) == 1
    assert security.verify_password(row["password_hash"], INITIAL_PASSWORD) is True

    # 旧邮箱不可登录；新邮箱 + 管理员密码可正常登录 /admin
    fresh = TestClient(client.app)
    old_try = fresh.post("/admin/login", data={"email": "root-admin@example.com",
                                              "password": INITIAL_PASSWORD},
                         follow_redirects=False)
    assert old_try.status_code == 400
    new_try = fresh.post("/admin/login", data={"email": new_email, "password": INITIAL_PASSWORD},
                         follow_redirects=False)
    assert new_try.status_code == 303, new_try.text
    assert new_try.headers["location"] in {"/app/status", "/disclaimer"}
    # 新邮箱访问 /app/users 仍具管理员权限
    users = fresh.get("/api/v1/admin/users")
    assert users.status_code == 200 and users.json()["viewer_is_initial_admin"] is True


# ================================================================ 2) 多管理员授权与分级保护
def test_multi_admin_authorization_and_tiered_protection(client, helpers, env):
    init_id = _insert_user("init-admin@example.com", role="admin", is_initial_admin=1,
                           password=INITIAL_PASSWORD)
    uid = _insert_user("normal-user@example.com")
    init_client = _client_as(client.app, init_id)

    # 初始管理员可授权普通用户成为管理员
    grant = init_client.post(f"/api/v1/admin/users/{uid}/grant-admin", json={})
    assert grant.status_code == 200, grant.text
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["role"] == "admin" and int(row["is_initial_admin"]) == 0

    # 授权管理员（非初始）不能撤销初始管理员 / 不能降级、封禁、删除初始管理员
    granted_client = _client_as(client.app, uid)
    assert granted_client.post(f"/api/v1/admin/users/{init_id}/revoke-admin", json={}).status_code == 403
    assert granted_client.post(f"/api/v1/admin/users/{init_id}/ban",
                               json={"days": 1, "reason": "测试"}).status_code == 403
    assert granted_client.delete(f"/api/v1/admin/users/{init_id}").status_code == 403
    # 授权管理员也不能撤销其他授权管理员（仅初始管理员可撤销）
    uid2 = _insert_user("second-admin@example.com", role="admin", is_initial_admin=0)
    assert granted_client.post(f"/api/v1/admin/users/{uid2}/revoke-admin", json={}).status_code == 403
    # 授权管理员也不能把普通用户降级/删除初始管理员：初始管理员仍完整保留
    row = db.q1("SELECT * FROM users WHERE id = ?", (init_id,))
    assert row["role"] == "admin" and int(row["is_initial_admin"]) == 1

    # 初始管理员可撤销授权管理员
    revoke = init_client.post(f"/api/v1/admin/users/{uid}/revoke-admin", json={})
    assert revoke.status_code == 200, revoke.text
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    assert row["role"] == "user" and int(row["is_initial_admin"]) == 0
    # 初始管理员不可被任何人（含自己）降级 / 删除
    assert init_client.post(f"/api/v1/admin/users/{init_id}/revoke-admin", json={}).status_code == 403
    assert init_client.delete(f"/api/v1/admin/users/{init_id}").status_code == 403

    # 重新授权后，仅初始管理员可删除已授权管理员账号
    assert init_client.post(f"/api/v1/admin/users/{uid}/grant-admin", json={}).status_code == 200
    assert granted_client.delete(f"/api/v1/admin/users/{init_id}").status_code == 403
    # 开启授权管理员客户端删除别人管理员？先确保授权管理员不能删除其他授权管理员账号
    assert granted_client.delete(f"/api/v1/admin/users/{uid2}").status_code == 403
    deleted = init_client.delete(f"/api/v1/admin/users/{uid}")
    assert deleted.status_code == 200, deleted.text
    assert db.q1("SELECT 1 FROM users WHERE id = ?", (uid,)) is None

    # 列表字段清晰区分初始管理员 / 管理员（前端徽章与按钮约束）
    listing = init_client.get("/api/v1/admin/users").json()
    init_item = [it for it in listing["items"] if it["id"] == init_id][0]
    assert init_item["is_admin"] is True and init_item["is_initial_admin"] is True
    assert listing["viewer_is_initial_admin"] is True
    js = _text(STATIC / "user-admin.js")
    html = _text(TEMPLATES / "users.html")
    assert "初始管理员" in js and "revoke-admin" in js and "grant-admin" in js
    assert 'data-menu-action="grant-admin"' in html and 'data-menu-action="revoke-admin"' in html
    assert 'data-me-initial="{{ \'1\' if viewer_is_initial_admin else \'0\' }}"' in html


# ================================================================ 3) 密码二次确认 + 眼睛显隐
def test_password_confirm_mismatch_400_and_eye_toggle_assets(client, helpers, env):
    adm_id = _insert_user("pwd-admin@example.com", role="admin", is_initial_admin=1,
                          password=INITIAL_PASSWORD)
    adm = _client_as(client.app, adm_id)
    mismatch = adm.post("/api/v1/settings/user/password", json={
        "old_password": INITIAL_PASSWORD, "new_password": "NewPass1234",
        "confirm_password": "OtherPass1234"})
    assert mismatch.status_code == 400 and "不一致" in mismatch.json()["msg"]
    ok = adm.post("/api/v1/settings/user/password", json={
        "old_password": INITIAL_PASSWORD, "new_password": "NewPass1234",
        "confirm_password": "NewPass1234"})
    assert ok.status_code == 200 and ok.json()["changed"] is True
    row = db.q1("SELECT password_hash FROM users WHERE id = ?", (adm_id,))
    assert security.verify_password(row["password_hash"], "NewPass1234") is True

    settings_html = _text(TEMPLATES / "settings.html")
    assert 'id="u-confirm-password"' in settings_html
    settings_js = _text(STATIC / "settings.js")
    assert "两次输入的新密码不一致" in settings_js
    assert "confirm_password: confirmPwd" in settings_js
    eye_js = _text(STATIC / "password-eye.js")
    assert "input[type=\"password\"]" in eye_js and "<svg" in eye_js
    assert 'src="/static/password-eye.js' in _text(TEMPLATES / "admin_login.html")
    assert 'src="/static/password-eye.js' in _text(TEMPLATES / "base.html")
    assert "pwd-eye-btn" in _text(STATIC / "app.css") and "pwd-eye-btn" in _text(STATIC / "auth.css")
    assert "初始管理员" in settings_html
    assert "d.account.is_initial_admin ? '初始管理员'" in settings_js


# ================================================================ 4) 单通道互斥换绑
def test_single_channel_atomic_switch_requires_confirm(client, helpers, env):
    email = "g16c-switch@example.com"
    uid = _register(client, helpers, email)
    first = _claim(client, helpers, email)
    old_device_token = first["device_token"]
    assert channels.channel_of(uid) == "app"
    old_tunnel_token = tunnel.tunnel_token_of(tunnel.device_for(uid))
    assert old_tunnel_token

    # 已绑定通道 A → 生成 FRP TOML 必须二次确认，未确认 409 且不改变通道
    web = _client_as(client.app, uid)
    need = web.get("/api/v1/link/frp-toml?local_port=42555")
    assert need.status_code == 409
    body = need.json()
    assert body["ok"] is False and body["need_confirm"] is True
    assert body["current_channel"] == "app" and body["target_channel"] == "frp"
    assert "当前已绑定「通道 A · 星空助手」" in body["msg"]
    assert "切换到「通道 B · frp助手」将先解绑原通道并中断现有隧道" in body["msg"]
    assert channels.channel_of(uid) == "app"

    confirmed = web.get("/api/v1/link/frp-toml?local_port=42555&confirm_switch=true")
    assert confirmed.status_code == 200, confirmed.text
    assert channels.channel_of(uid) == "frp"
    assert "serverAddr" in confirmed.json()["toml"]
    # 原子解绑旧通道：旧 device_token 立即 401（REVOKED），仅 1 条活动设备
    client.cookies.clear()
    stale = client.get("/api/v1/link/status", headers=_bearer(old_device_token))
    assert stale.status_code == 401
    assert stale.json()["detail"]["reason"] == "device_unbound"
    actives = _active_devices(uid)
    assert len(actives) == 1
    new_tunnel_token = tunnel.tunnel_token_of(actives[0])
    assert new_tunnel_token and new_tunnel_token != old_tunnel_token
    # 旧隧道令牌无法再通过 frps Login
    old_login = client.post("/internal/frp-auth", json={
        "op": "Login", "content": {"user": f"u{uid}",
                                   "metas": {"token": old_tunnel_token},
                                   "client_address": "10.9.9.9"}})
    assert old_login.json()["reject"] is True

    # 已绑定通道 B → 提交 UDID 切回通道 A 同样 409 / 确认后原子换绑
    udid = "b" * 64
    need2 = web.post("/api/v1/onboarding/udid", json={"udid": udid})
    assert need2.status_code == 409
    b2 = need2.json()
    assert b2["need_confirm"] is True and b2["current_channel"] == "frp"
    assert "当前已绑定「通道 B · frp助手」" in b2["msg"]
    assert channels.channel_of(uid) == "frp"
    ok = web.post("/api/v1/onboarding/udid", json={"udid": udid, "confirm_switch": True})
    assert ok.status_code == 200, ok.text
    assert channels.channel_of(uid) == "app"
    actives2 = _active_devices(uid)
    assert len(actives2) == 1
    assert tunnel.tunnel_token_of(actives2[0]) != new_tunnel_token
    # 旧 FRP 凭证失效
    frp_login = client.post("/internal/frp-auth", json={
        "op": "Login", "content": {"user": f"u{uid}",
                                   "metas": {"token": new_tunnel_token},
                                   "client_address": "10.9.9.9"}})
    assert frp_login.json()["reject"] is True

    # 前端换绑二次确认弹窗与响应体 msg 透传
    onboard_js = _text(STATIC / "onboarding.js")
    assert "换绑接入通道" in onboard_js and "b.msg ||" in onboard_js and "d.msg ||" in onboard_js
    # 前端已绑通道预判：确认后才携带 confirm_switch=true，避免正常操作产生 409 控制台报错
    assert "function boundChannel()" in onboard_js and "switchMessage('frp')" in onboard_js
    assert "data-confirm-rebind data-channel" in _text(TEMPLATES / "onboarding.html")
    assert "通道 B · frp助手" in _text(STATIC / "unbind-confirm.js")


# ================================================================ 5) 聊天在线态统一
def test_chat_member_card_online_matches_ws_presence(client, helpers, env):
    a_id = _insert_user("g16c-chat-a@example.com")
    b_id = _insert_user("g16c-chat-b@example.com")
    a_client = _client_as(client.app, a_id)
    b_client = _client_as(client.app, b_id)
    assert chat.is_online(b_id) is False
    with b_client.websocket_connect("/ws/chat") as ws:
        hello = json.loads(ws.receive_text())
        assert hello["type"] == "hello"
        assert chat.is_online(b_id) is True
        card = a_client.get(f"/api/v1/chat/member-card/{b_id}?room={GLOBAL}")
        assert card.status_code == 200, card.text
        data = card.json()["card"]
        # 名片在线态必须与左侧/群成员绿点共用 /ws/chat 实时在线态
        assert data["online"] is True and data["is_online"] is True
        assert data["online"] == chat.is_online(b_id)
        # 隧道在线单独标示（未绑定设备时为 False，不影响聊天在线徽章）
        assert data["tunnel_online"] is False
    # WS 断开后名片立即回到离线
    assert chat.is_online(b_id) is False
    card2 = a_client.get(f"/api/v1/chat/member-card/{b_id}?room={GLOBAL}").json()["card"]
    assert card2["online"] is False and card2["is_online"] is False
    # 前端名片徽章对所有视角统一显示在线/离线，且隧道状态单独一行
    chat_js = _text(STATIC / "chat.js")
    assert "与聊天页绿点共用 /ws/chat 实时在线态" in chat_js
    assert "隧道状态" in chat_js and "c.tunnel_online" in chat_js


# ================================================================ 6) 星空小助手 @提及与知识库边界
def test_bot_in_global_member_list_and_mention_lists(client, helpers, env):
    a_id = _insert_user("g16c-mention@example.com")
    a_client = _client_as(client.app, a_id)
    members = a_client.get(f"/api/v1/chat/rooms/{GLOBAL}/members")
    assert members.status_code == 200, members.text
    items = members.json()["members"]
    assert items and items[0]["nickname"] == "星空小助手"
    assert items[0]["is_bot"] is True and items[0]["user_id"] == 0
    assert items[0]["avatar_seed"] == "bot" and items[0]["online"] is True
    # Web 端 @ 列表 / 群成员抽屉支持助手徽章与置顶
    chat_js = _text(STATIC / "chat.js")
    assert "m.is_bot ? '<span class=\"chat-bot-tag\">助手</span>'" in chat_js
    assert "if (ab !== bb) { return ab - bb; }" in chat_js
    assert "chat-member-bot" in chat_js
    # 鸿蒙 App 端成员模型 / 群成员抽屉 / 输入 @ 候选列表同样包含并置顶助手
    models = _text(ETS / "model" / "ChatModels.ets")
    room = _text(ETS / "view" / "ChatRoomPage.ets")
    assert "is_bot: boolean = false" in models and "out.is_bot = asBool(raw.is_bot)" in models
    assert "MentionBar()" in room and "mentionList()" in room
    assert "if (a.is_bot !== b.is_bot)" in room
    assert "Text('助手')" in room
    assert "点击助手成员直接插入 @星空小助手" in room


def test_bot_refuses_out_of_kb_and_keeps_full_reply(env, monkeypatch):
    uid = _insert_user("g16c-bot@example.com", allowed_channel="frp")
    _configure_vlm()
    calls: list[dict] = []

    def fake_chat(endpoint, body, *, timeout=None):
        calls.append(dict(body))
        raise AssertionError("知识库未命中时绝对不能调用模型")

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake_chat)
    user = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    answer, model = chat_bot.generate_answer(user, "今天天气怎么样，推荐个电影吧")
    assert answer == chat_bot.KB_REFUSAL_TEXT
    assert "使用手册" in answer and "联系管理员" in answer
    assert model == "kb-guard"
    assert calls == []

    # 命中知识库：max_tokens 调大、回复完整收尾不被截断、不输出生硬 ### 标题
    long_tail = "【回答完整收尾标记】"
    reply_body = "### 接入步骤\n1. " + ("步骤说明。" * 120) + long_tail
    captured: list[dict] = []

    def fake_ok(endpoint, body, *, timeout=None):
        captured.append(dict(body))
        return {"model": body.get("model"),
                "choices": [{"message": {"role": "assistant", "content": reply_body}}]}

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake_ok)
    answer2, model2 = chat_bot.generate_answer(user, "FRP 助手怎么生成 TOML 连接隧道？")
    assert model2 == "primary-model"
    assert long_tail in answer2
    assert len(answer2) > 600, "命中知识库回答不得被 600 字截断"
    assert "###" not in answer2
    assert captured and 1024 <= int(captured[0]["max_tokens"]) <= 1500
    system_prompt = captured[0]["messages"][0]["content"]
    assert "250~450" in system_prompt and "绝不编造" in system_prompt
    assert "应用商店" in system_prompt and "二维码导入" in system_prompt
    assert chat_bot_kb.MIN_RELEVANCE_SCORE >= 0.8
    # 无相关性的提问检索结果为空（不再塞入默认兜底段落）
    assert chat_bot_kb.retrieve("今天天气不错", chat_bot_kb.CHANNEL_ALL) == []


# ================================================================ 7) 种植同步与升级修复
def test_farm_defaults_persist_across_rebind_and_empty_crop_guard(client, helpers, env):
    assert farm_config.DEFAULTS["close_star_after_planting"] is True
    assert farm_config.runner_kwargs({"crop": "黄色向日葵"})["close_star_after_planting"] is True
    schema = client.get("/api/v1/farm/schema").json()
    assert schema["defaults"]["close_star_after_planting"] is True

    email = "g16c-farm@example.com"
    uid = _register(client, helpers, email)
    first = _claim(client, helpers, email)
    token = first["device_token"]
    # 空作物启动 → 400 明确中文提示（不唤醒手机）
    empty_start = client.post("/api/v1/task/start", headers=_bearer(token), json={})
    assert empty_start.status_code == 400, empty_start.text
    assert "请先选择循环作物" in empty_start.json()["msg"]

    # 保存用户种植参数
    saved = client.put("/api/v1/config/farm", headers=_bearer(token), json={
        "value": {"crop": "黄色向日葵", "minutes": 1, "close_star_after_planting": False,
                  "slow_mode": True, "device_batch": False, "source": "app"}})
    assert saved.status_code == 200, saved.text
    # 解绑 → 重绑（新设备行）：用户种植配置必须完整保留，仅 desired_running 置 0
    from sfa_web import desired_state

    desired_state.set_desired(uid, True, {"crop": "黄色向日葵"})
    web = _client_as(client.app, uid)
    assert web.post("/api/v1/unbind", json={}).status_code == 200
    assert desired_state.get(uid)["desired_running"] is False
    second = _claim(client, helpers, email)
    token2 = second["device_token"]
    loaded = client.get("/api/v1/config/farm", headers=_bearer(token2))
    assert loaded.status_code == 200, loaded.text
    value = loaded.json()["config"]["value"]
    assert value["crop"] == "黄色向日葵"
    assert value["minutes"] == 1
    assert value["close_star_after_planting"] is False
    assert value["slow_mode"] is True and value["device_batch"] is False
    # 新设备写入也不清空旧参数（字段级合并保留 crop）
    patched = client.put("/api/v1/config/farm", headers=_bearer(token2),
                         json={"value": {"click_interval_ms": 777}})
    assert patched.status_code == 200
    assert patched.json()["config"]["value"]["crop"] == "黄色向日葵"

    # Web / App 前端空作物拦截提示与 App 自动同步静态约束
    assert "请先选择循环作物后再启动" in _text(STATIC / "farm.js")
    farm_ets = _text(ETS / "view" / "FarmTab.ets")
    models_ets = _text(ETS / "model" / "Models.ets")
    # Gate 24：种植参数表单移交 Web 端，App 轻量种植 Tab 只保留概览 + 一键启停；
    # 空作物由服务端 400「请先选择循环作物后再启动」兜底并经 friendlyError 展示
    assert "friendlyError(" in farm_ets and "启动失败" in farm_ets
    assert "核心状态概览" in farm_ets and "核心状态概览" in farm_ets
    assert "开始种植" in farm_ets and "停止种植" in farm_ets
    assert "safe.close_star_after_planting" not in farm_ets
    assert "close_star_after_planting: boolean = true" in models_ets
    connect_ets = _text(ETS / "view" / "ConnectTab.ets")
    assert "sfa_farm_sync_ts" in connect_ets


def test_upgrade_tconn_transient_failure_retries_and_harmony_v025_static(monkeypatch):
    target = "127.0.0.1:10002"
    calls: list[list[str]] = []
    sleeps: list[float] = []

    class Res:
        def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def runner(args, timeout=None):
        calls.append(list(args))
        if args[0] == "tconn":
            if len([c for c in calls if c and c[0] == "tconn"]) == 1:
                return Res(1, "[Fail]Connect failed")
            return Res(0, "[Info]Target is connected, repeat operation")
        if args[0] == "list":
            return Res(0, target)
        return Res(0, "ok")

    monkeypatch.setattr(upgrade.time, "sleep", lambda sec: sleeps.append(sec))
    ok, err = upgrade._ensure_connected(10002, runner, None)
    assert ok is True and err == ""
    assert len([c for c in calls if c and c[0] == "tconn"]) == 2
    assert sleeps == [upgrade.CONNECT_RETRY_INTERVAL_SECONDS]
    assert upgrade.CONNECT_RETRY_INTERVAL_SECONDS == 1.5

    # 连续失败：重试 2 次仍失败 → 明确可读中文错误
    sleeps.clear()

    def always_fail(args, timeout=None):
        return Res(1, "[Fail]Connect failed")

    ok2, err2 = upgrade._ensure_connected(10002, always_fail, None)
    assert ok2 is False
    assert "手机端 hdc 连接未就绪" in err2 and "已自动重试 2 次" in err2
    assert sleeps == [1.5, 1.5]

    # 鸿蒙 v0.2.25 / 1000029 与升级体验静态约束
    app_json = json.loads((HARMONY / "AppScope" / "app.json5").read_text(encoding="utf-8"))
    assert app_json["app"]["versionName"] == "0.2.29"
    assert app_json["app"]["versionCode"] == 1000030
    connect_ets = _text(ETS / "view" / "ConnectTab.ets")
    assert "private upgradeBannerVisible(): boolean" in connect_ets
    assert "bundleManager.getBundleInfoForSelfSync" in connect_ets
    assert "Number(latest.version_code) > Number(current)" in connect_ets
    assert "if (this.upgradeBannerVisible())" in connect_ets
    assert "提交中…" in connect_ets and "LoadingProgress()" in connect_ets
    assert "this.upgrading = true;" in connect_ets
    assert "升级请求失败：" in connect_ets


def test_sfa_android_removed_and_frozen_files_untouched():
    assert not (ROOT / "sfa_android").exists()
    assert not (ROOT / ".github" / "workflows" / "sfa-android-ci.yml").exists()
    # 保活 7 文件未改动（静态自检：文件存在且未出现 Gate 16C 标记）
    frozen = [
        "service/KeepAlive.ets", "service/TunnelWatchdog.ets", "service/TunnelBridge.ets",
        "service/NetworkWatcher.ets", "service/PortProbe.ets",
        "service/AppLifecycle.ets", "service/RuntimeState.ets",
    ]
    for rel in frozen:
        text = _text(ETS / rel)
        assert "Gate 16C" not in text, f"冻结文件 {rel} 不应被修改"
