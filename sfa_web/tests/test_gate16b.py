"""Gate 16B：总群本地智能助手「星空小助手」+ Web 设置收口 + 邀请码胶囊 + 连接向导优化。

覆盖：
  1. 本地知识库通道感知检索（通道 B 只召回 FRP 段落，绝不混入通道 A 扫码步骤）；
  2. 复用系统视觉模型主 / 备配置（密文 Key 解密、主模型失败自动切换备用并带上各自模型名）；
  3. 触发规则与防刷屏：@助手必触发、求助问句开关、单用户冷却、全群每日上限、自身 / 撤回 / 图片消息不响应；
  4. 新用户欢迎语（@新用户 + 通道 + /manual）与开关；机器人消息标准落库、Web 气泡「助手」徽章、头像 SVG；
  5. 机密字段脱敏掩码展示（后端 masked + 前端 `已配置：<mask>（留空保持不变）` placeholder）；
  6. 赞赏码移入站点页脚、用户设置移除「我的专属邀请码」、服务状态页专属邀请码胶囊与接口；
  7. 连接向导单通道全宽 / 移动端紧凑顶栏 / 准备项按通道适配的模板与样式约束。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sfa_web import (
    chat,
    cloud_vlm,
    config,
    db,
    nicknames,
    security,
    system_settings,
)
from sfa_web.services import chat_bot, chat_bot_kb

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
GLOBAL = chat.GLOBAL_ROOM


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _insert_user(email: str, *, role: str = "user", allowed_channel: str = "any") -> int:
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    nick = nicknames.ADMIN_NICKNAME if role == "admin" else nicknames.pick_nickname(email, taken)
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, status, nickname, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, active_channel, allowed_channel, created_at)"
        " VALUES (?, ?, 'active', ?, ?, ?, ?, '', ?, ?)",
        (email, role, nick, version, stamp, stamp, allowed_channel, stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _user(user_id: int) -> dict:
    row = db.q1("SELECT * FROM users WHERE id = ?", (user_id,))
    assert row
    return dict(row)


def _configure_vlm(primary: str = "primary-model", fallback: str = "fallback-model") -> None:
    system_settings.update({
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://primary.example/v4", "vlm_model": primary,
        "vlm_api_key": "sk-primary-secret", "vlm_timeout": 30,
        "vision_fallback_enabled": True, "vision_fallback_provider": "openai",
        "vision_fallback_base_url": "https://fallback.example/v1", "vision_fallback_model": fallback,
        "vision_fallback_api_key": "sk-fallback-secret", "vision_fallback_timeout": 30,
    })


def _msg(sender_id: int, text: str, *, msg_type: str = "text", deleted: int = 0) -> dict:
    return {"sender_id": sender_id, "msg_type": msg_type, "content": text,
            "deleted": deleted, "sender_is_bot": sender_id == 0}


# ================================================================ 1) 知识库通道感知
def test_kb_retrieval_is_channel_aware():
    frp_hits = chat_bot_kb.retrieve("FRP 助手怎么生成 TOML 连接隧道", chat_bot_kb.CHANNEL_FRP, limit=5)
    assert frp_hits, "通道 B 提问必须召回文档"
    joined = "\n".join(str(c["text"]) for c in frp_hits)
    assert "TOML" in joined or "frp助手" in joined
    for chunk in frp_hits:
        assert chunk["channel"] in {chat_bot_kb.CHANNEL_FRP, chat_bot_kb.CHANNEL_ALL}
        # 不得把通道 A 专属段落（UDID / 扫码 / 专属安装包）混进 FRP 检索结果
        assert chunk["channel"] != chat_bot_kb.CHANNEL_APP

    # 即使提问里同时出现「UDID / 扫码」，FRP 用户也不会拿到通道 A 段落
    mixed = chat_bot_kb.retrieve("UDID 和扫码怎么绑定", chat_bot_kb.CHANNEL_FRP, limit=5)
    assert all(c["channel"] != chat_bot_kb.CHANNEL_APP for c in mixed)

    app_hits = chat_bot_kb.retrieve("UDID 怎么提交并下载专属安装包", chat_bot_kb.CHANNEL_APP, limit=5)
    app_joined = "\n".join(str(c["text"]) for c in app_hits)
    assert "UDID" in app_joined
    assert all(c["channel"] != chat_bot_kb.CHANNEL_FRP for c in app_hits)

    # 系统提示词强制通道约束
    frp_prompt = chat_bot_kb.build_system_prompt(chat_bot_kb.CHANNEL_FRP, "怎么连接隧道")
    assert "仅限 FRP 助手通道" in frp_prompt and "严禁提及通道 A" in frp_prompt
    assert "【知识库】" in frp_prompt
    app_prompt = chat_bot_kb.build_system_prompt(chat_bot_kb.CHANNEL_APP, "怎么绑定")
    assert "仅限星空助手 App 通道" in app_prompt
    any_prompt = chat_bot_kb.build_system_prompt(chat_bot_kb.CHANNEL_ALL, "怎么接入")
    assert "通道 A" in any_prompt and "通道 B" in any_prompt


def test_kb_loads_local_manual_readme_about():
    chunks = chat_bot_kb.all_chunks()
    sources = {c["source"] for c in chunks}
    assert "README.md" in sources and "manual" in sources
    # 至少覆盖通道 A / 通道 B 专属段落与通用段落
    assert any(c["channel"] == chat_bot_kb.CHANNEL_FRP for c in chunks)
    assert any(c["channel"] == chat_bot_kb.CHANNEL_APP for c in chunks)
    assert any(c["channel"] == chat_bot_kb.CHANNEL_ALL for c in chunks)


# ================================================================ 2) 复用主备视觉模型
def test_bot_reuses_primary_and_fallback_models(env, monkeypatch):
    uid = _insert_user("g16b-model@example.com", allowed_channel="frp")
    _configure_vlm("glm-4v-flash", "auto/glm-5.3-flash")
    # 密钥必须加密存储，但模型调用拿到的是解密后的明文
    raw = db.q1("SELECT value FROM system_settings WHERE key = 'vlm_api_key'")
    assert raw and str(raw["value"]).startswith("enc:v1:")

    calls: list[tuple[str, str, str]] = []

    def fake_chat(endpoint, body, *, timeout=None):
        calls.append((str(endpoint.get("base_url")), str(endpoint.get("api_key")), str(body.get("model"))))
        if "primary.example" in str(endpoint.get("base_url")):
            raise cloud_vlm.CloudVlmError("HTTP 500 primary down")
        return {
            "model": body.get("model"),
            "choices": [{"message": {"role": "assistant",
                                     "content": "请在连接向导输入无线调试端口并生成 TOML，再复制到 frp助手。"}}],
        }

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake_chat)
    answer, model = chat_bot.generate_answer(_user(uid), "FRP 怎么连接隧道？")
    assert "TOML" in answer and model == "auto/glm-5.3-flash"
    # 先主后备，备用请求体里使用备用模型自己的 model 名称，且拿到解密后密钥
    assert calls[0][0] == "https://primary.example/v4" and calls[0][2] == "glm-4v-flash"
    assert calls[1][0] == "https://fallback.example/v1" and calls[1][2] == "auto/glm-5.3-flash"
    assert calls[0][1] == "sk-primary-secret" and calls[1][1] == "sk-fallback-secret"
    # 传给模型的 system prompt 含 FRP 通道约束
    assert "仅限 FRP 助手通道" in chat_bot_kb.build_system_prompt(
        chat_bot.user_channel(_user(uid)), "FRP 怎么连接隧道？")

    # 主备都失败 → 抛 RuntimeError，由 maybe_reply 静默吞掉
    def all_fail(endpoint, body, *, timeout=None):
        raise cloud_vlm.CloudVlmError("HTTP 503 down")

    monkeypatch.setattr(cloud_vlm, "chat_completion", all_fail)
    with pytest.raises(RuntimeError):
        chat_bot.generate_answer(_user(uid), "怎么连接")


# ================================================================ 3) 触发规则 / 防刷屏
def test_bot_trigger_cooldown_daily_limit_and_switches(env, monkeypatch):
    uid = _insert_user("g16b-trigger@example.com", allowed_channel="frp")
    uid2 = _insert_user("g16b-trigger2@example.com")
    user = _user(uid)
    monkeypatch.setattr(chat_bot, "generate_answer", lambda u, q, log=None: ("这是回答", "m1"))

    # @星空小助手 必触发
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "@星空小助手 怎么连接")) == "这是回答"
    # 单用户冷却（默认 30s）：立刻再问被拦截
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "@星空小助手 再问一次")) == ""
    # 冷却置 0 后恢复
    system_settings.update({"chat_bot_cooldown_seconds": 0})
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "@星空小助手 再问一次")) == "这是回答"

    # Gate 17A：关键词 / 问句自动回复已彻底移除 —— 仅 @星空小助手 才唤醒
    system_settings.update({"chat_bot_cooldown_seconds": 0})
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "隧道怎么连接？")) == ""
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "今天天气不错")) == ""
    assert chat_bot.is_trigger("隧道怎么连接？") is False
    assert chat_bot.is_trigger("@星空小助手 隧道怎么连接？") is True

    # 自身消息 / 撤回消息 / 图片消息 / 私聊 均不响应
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(0, "@星空小助手 自问自答")) == ""
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "@星空小助手 已撤回", deleted=1)) == ""
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "", msg_type="image")) == ""
    assert chat_bot.maybe_reply(user, chat.dm_room(uid), _msg(uid, "@星空小助手 私聊")) == ""

    # 全群每日上限：仅允许 1 次
    system_settings.update({"chat_bot_daily_limit": 1})
    assert chat_bot.today_count() >= 1
    assert chat_bot.maybe_reply(_user(uid2), GLOBAL, _msg(uid2, "@星空小助手 还能回答吗")) == ""

    # 总开关关闭：一律不响应
    system_settings.update({"chat_bot_daily_limit": 200, "chat_bot_enabled": False})
    assert chat_bot.maybe_reply(user, GLOBAL, _msg(uid, "@星空小助手 关闭时")) == ""


# ================================================================ 4) 欢迎语 / 落库 / 广播兼容 / 头像
def test_bot_welcome_message_and_serialization(env, client):
    _configure_vlm()
    uid = _insert_user("g16b-welcome@example.com", allowed_channel="frp")
    user = _user(uid)

    welcome = chat_bot.send_welcome(user)
    assert welcome and welcome["sender_is_bot"] is True
    assert welcome["sender_id"] == chat.BOT_USER_ID
    assert welcome["sender_nickname"] == "星空小助手"
    assert welcome["sender_avatar_seed"] == "bot"
    assert welcome["is_self"] is False
    row = db.q1("SELECT * FROM chat_messages WHERE id = ?", (welcome["id"],))
    assert row and int(row["sender_id"]) == 0 and row["room_key"] == GLOBAL
    text = str(row["content"])
    assert "欢迎加入星空交流总群" in text
    assert "@" in text and "FRP" in text and "/manual" in text
    assert str(uid) in str(row.get("mentions_json") or ""), "欢迎语应 @新用户"

    # 客户端列表 / 历史拉取兼容标准总群消息
    viewer = _client_as(client.app, uid)
    hist = viewer.get(f"/api/v1/chat/rooms/{GLOBAL}/messages?limit=10").json()
    assert hist["ok"] is True
    bot_item = [m for m in hist["items"] if m["id"] == welcome["id"]][0]
    assert bot_item["sender_is_bot"] is True and bot_item["is_self"] is False
    assert bot_item["sender_nickname"] == "星空小助手"

    # 头像端点：bot 专属 SVB，公开可访问
    svg = viewer.get("/api/v1/avatar/bot.svg")
    assert svg.status_code == 200 and "image/svg+xml" in svg.headers["content-type"]
    assert "svg" in svg.text.lower() and "<script" not in svg.text.lower()

    # 关闭欢迎语开关后不再发送
    system_settings.update({"chat_bot_welcome_enabled": False})
    assert chat_bot.send_welcome(_user(_insert_user("g16b-welcome2@example.com"))) is None


def test_chat_send_route_triggers_bot_reply_in_global_room(env, client, monkeypatch):
    uid = _insert_user("g16b-route@example.com", allowed_channel="frp")
    _configure_vlm()
    viewer = _client_as(client.app, uid)
    monkeypatch.setattr(chat_bot, "generate_answer",
                        lambda u, q, log=None: ("FRP 接入请看连接向导通道 B 步骤。", "m1"))

    res = viewer.post(f"/api/v1/chat/rooms/{GLOBAL}/messages",
                      json={"msg_type": "text", "content": "@星空小助手 怎么连接隧道"})
    assert res.status_code == 200 and res.json()["ok"] is True

    # BackgroundTasks 已在响应结束后执行：总群新增一条机器人消息
    rows = db.q("SELECT * FROM chat_messages WHERE room_key = ? ORDER BY id ASC", (GLOBAL,))
    assert len(rows) == 2
    assert int(rows[0]["sender_id"]) == uid
    assert int(rows[1]["sender_id"]) == 0
    assert "连接向导" in str(rows[1]["content"])

    # 机器人消息单独广播帧也带 sender_is_bot
    msg = chat.bot_message(rows[1])
    assert msg["sender_is_bot"] is True and msg["is_self"] is False

    # 私聊不触发机器人
    dm = viewer.post(f"/api/v1/chat/rooms/{chat.dm_room(uid)}/messages",
                     json={"msg_type": "text", "content": "@星空小助手 私聊"})
    assert dm.status_code in {200, 403}
    assert len(db.q("SELECT id FROM chat_messages WHERE room_key = ?", (chat.dm_room(uid),))) <= 1


# ================================================================ 5) 机密字段脱敏掩码 placeholder
def test_masked_placeholders_and_secret_masks(env, client):
    admin_id = _insert_user("g16b-mask-admin@example.com", role="admin")
    adm = _client_as(client.app, admin_id)
    system_settings.update({
        "cf_monitor_app_password": "7BWdemoSfhV",
        "cf_monitor_user_agent": "MozMozilla/5.0",
        "smtp_password": "smtp-pass-1234",
        "s3_secret_access_key": "s3-secret-5678",
        "agc_client_secret": "agc-secret-9012",
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4", "vlm_model": "glm-4v-flash",
        "vlm_api_key": "sk-xxxxxxxxVcQc",
        "vision_fallback_enabled": True, "vision_fallback_provider": "openai",
        "vision_fallback_base_url": "https://fb.example/v1", "vision_fallback_model": "m2",
        "vision_fallback_api_key": "sk-yyyyyyyy2962",
        "chat_nsfw_api_key": "nsfw-key-abcd",
    })
    safe = system_settings.public_safe()
    # 绝不回显明文，仅返回掩码
    assert safe["cf_monitor_app_password_masked"] == "7BW****SfhV"
    assert safe["vlm_api_key_masked"] == "sk-****VcQc"
    assert safe["vision_fallback_api_key_masked"] == "sk-****2962"
    assert safe["smtp_password_masked"] == "smt****1234"
    assert safe["s3_secret_access_key_masked"] == "s3-****5678"
    assert safe["agc_client_secret_masked"] == "agc****9012"
    assert "7BWdemoSfhV" not in json.dumps(safe, ensure_ascii=False)
    body = adm.get("/api/v1/admin/settings").json()["settings"]
    assert body["cf_monitor_app_password_masked"] == "7BW****SfhV"

    js = _text(STATIC / "settings.js")
    assert "function maskedPh(masked, fallback)" in js
    assert "return '已配置：' + m + '（留空保持不变）';" in js
    for token in ("maskedPh(s.cf_monitor_app_password_masked",
                  "maskedPh(s.cf_monitor_user_agent_masked",
                  "maskedPh(s.smtp_password_masked",
                  "maskedPh(s.s3_secret_access_key_masked",
                  "maskedPh(s.agc_client_secret_masked",
                  "maskedPh(s.chat_nsfw_api_key_masked"):
        assert token in js, f"settings.js 缺少掩码渲染 {token}"
    # Gate 23A：模型配置弹窗为全新重做（默认空、密钥只写不读），不再把已存 VLM 密钥掩码回填为占位符
    assert "maskedPh(s.vlm_api_key_masked" not in js
    assert "maskedPh(s.vision_fallback_api_key_masked" not in js


# ================================================================ 6) 赞赏码移入页脚 + 邀请码胶囊 + 设置结构
def test_donate_moved_to_footer_and_personal_invite_removed(env, client):
    admin_id = _insert_user("g16b-settings-admin@example.com", role="admin")
    adm = _client_as(client.app, admin_id)
    html = adm.get("/app/settings").text

    # 用户设置不再有专属邀请码卡片；Web 保留后台保活字段、自动重连在调试连接
    assert 'id="personalInviteCard"' not in html
    assert "我的专属邀请码" not in html
    assert 'data-drawer="personal"' not in html

    # Gate 17A：赞赏码独立成卡（站点 → 赞赏入口），自定义页脚在站点信息卡内，二者互不混放
    donate_seg = html[html.index('id="donateCard"'):html.index('id="donateCard"') + 2500]
    assert 'id="a-donate-url"' in donate_seg
    site_seg = html[html.index('id="siteInfoCard"'):html.index('id="donateCard"')]
    assert 'id="a-footer-text"' in site_seg
    assert 'id="a-donate-url"' not in site_seg
    policy_seg = html[html.index('id="policyBody"'):html.index('id="dispatchBlock"')]
    assert 'id="a-donate-url"' not in policy_seg
    assert 'id="a-device-busy-defer"' not in policy_seg

    # 后端字段与保存逻辑保持兼容
    res = adm.patch("/api/v1/admin/settings", json={"donate_qr_url": "/static/donate-demo.png"})
    assert res.status_code == 200
    assert res.json()["settings"]["donate_qr_url"] == "/static/donate-demo.png"
    assert system_settings.get("donate_qr_url") == "/static/donate-demo.png"

    # 智能助手卡片：折叠头保留 .drawer-summary 弹性结构 + 开关 / 数值 / 复用模型与今日次数展示
    bot_start = html.index('id="chatBotBlock"')
    bot_seg = html[bot_start:html.index("</section>", bot_start)]
    for marker in ('class="drawer-head"', 'class="drawer-summary"', 'class="drawer-toggle"',
                   'id="a-chat-bot-enabled"', 'id="a-chat-bot-welcome"',
                   'id="a-chat-bot-cooldown"', 'id="a-chat-bot-daily"',
                   'id="chatBotModel"', 'id="chatBotToday"'):
        assert marker in bot_seg, f"总群智能助手卡片缺少 {marker}"
    # Gate 17A：自动响应求助问句开关已彻底移除（仅 @ 唤醒）
    assert 'id="a-chat-bot-auto"' not in bot_seg
    assert bot_seg.index('class="drawer-summary"') < bot_seg.index('class="drawer-toggle"')

    # 管理员接口读写智能助手字段 + 安全视图展示今日次数 / 复用模型
    res2 = adm.patch("/api/v1/admin/settings", json={
        "chat_bot_enabled": True, "chat_bot_welcome_enabled": False,
        "chat_bot_cooldown_seconds": 45, "chat_bot_daily_limit": 150,
    })
    assert res2.status_code == 200
    got = res2.json()["settings"]
    # Gate 17A：自动回复键已从系统设置白名单移除，PATCH 被忽略
    assert "chat_bot_auto_reply_enabled" not in got
    assert got["chat_bot_cooldown_seconds"] == 45 and got["chat_bot_daily_limit"] == 150
    assert "chat_bot_today_used" in got and "chat_bot_ready" in got and "chat_bot_model" in got
    # 内部计数字段不接受外部直接 PATCH
    res3 = adm.patch("/api/v1/admin/settings", json={"chat_bot_daily_count": 999})
    assert res3.status_code == 200
    assert system_settings.get("chat_bot_daily_count") in (0, "0")


def test_personal_invite_endpoint_and_status_page_capsule(env, client):
    uid = _insert_user("g16b-invite@example.com", allowed_channel="frp")
    viewer = _client_as(client.app, uid)

    info = viewer.get("/api/v1/invite/personal")
    assert info.status_code == 200 and info.json()["ok"] is True
    code = info.json()["code"]
    assert re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}", code)
    assert info.json()["used"] is False
    # 幂等：再次读取同一枚
    assert viewer.get("/api/v1/invite/personal").json()["code"] == code

    html = viewer.get("/app/status").text
    panel = html[html.index('id="deviceInfoPanel"'):html.index("</div>\n</div>", html.index('id="deviceInfoPanel"'))]
    assert 'id="deviceInviteBtn"' in panel and code in panel
    # Gate 17A：胶囊精简为纯文本「邀请码 XXXX-XXXX-XXXX」（移除复制图标与「专属码：」前缀）
    assert f"邀请码 {code}" in panel and "专属码：" not in panel
    assert "invite-chip-ico" not in panel
    # 设备信息右上角不再有旧「连接向导」按钮
    assert 'href="/app/onboarding"' not in panel and "连接向导" not in panel
    assert 'id="sfaToast"' in html

    # 邀请码被使用后灰显「邀请码已使用」
    db.ex("UPDATE invite_codes SET used_count = 1 WHERE code = ?", (code,))
    html2 = viewer.get("/app/status").text
    assert "邀请码已使用" in html2
    btn = html2[html2.index('id="deviceInviteBtn"'):]
    btn = btn[:btn.index("</button>")]
    assert "disabled" in btn

    js = _text(STATIC / "connect.js")
    for token in ("deviceInviteBtn", "已复制专属邀请码", "legacyCopy", "execCommand('copy')",
                  "navigator.clipboard"):
        assert token in js, f"connect.js 缺少专属邀请码复制逻辑 {token}"


# ================================================================ 7) 连接向导单通道 / 移动端
def test_onboarding_single_channel_and_mobile_layout(env, client):
    uid = _insert_user("g16b-frp@example.com", allowed_channel="frp")
    viewer = _client_as(client.app, uid)
    html = viewer.get("/app/onboarding").text
    # 单通道只渲染通道 B 面板，且容器带 single 标记
    assert 'id="channelBPanel"' in html and 'id="channelAPanel"' not in html
    assert "channel-switch channel-switch-single" in html
    # FRP 准备项：开发者选项 / 无线调试 / 关闭锁屏；不再出现误导性的 USB 数据线
    assert "开启开发者选项" in html and "开启无线调试" in html and "关闭锁屏密码" in html
    assert "USB 数据线" not in html
    assert "当前账号仅限 FRP 通道" in html

    css = _text(STATIC / "app.css")
    single = css[css.index(".channel-switch-single {"):]
    single = single[:single.index("}")]
    assert "max-width: none" in single
    assert ".channel-switch-single .channel-option { grid-column: 1 / -1" in css
    # 窄屏紧凑单行顶栏 + 横向滚动胶囊导航
    mobile = css[css.index("@media (max-width: 960px) {"):]
    assert ".rail" in mobile and "flex-direction: row" in mobile
    assert "overflow-x: auto" in mobile and ".rail-nav" in mobile
    assert ".rail a .tag { display: none; }" in mobile
    # 连接向导移动端按钮触控区 >= 40px
    assert ".flow-row .btn { min-height: 40px; }" in css
    assert "@media (max-width: 640px)" in css and ".flow-row .btn { flex: 1 1 100%; width: 100%; }" in css


def test_assistant_bubble_badge_and_register_welcome_hook(env, client):
    js = _text(STATIC / "chat.js")
    assert "chat-bot-tag" in js and "sender_is_bot" in js and "助手" in js
    css = _text(STATIC / "app.css")
    assert ".chat-bot-tag" in css
    # 注册流程接入欢迎语（失败静默，不阻断注册）
    auth_src = _text(WEB / "routes" / "auth.py")
    assert "chat_bot.send_welcome" in auth_src and "broadcast_room" in auth_src
    # 路由层后台触发机器人，不阻塞发送响应
    chat_route = _text(WEB / "routes" / "chat.py")
    assert "BackgroundTasks" in chat_route and "_run_chat_bot" in chat_route
    assert "background.add_task(_run_chat_bot" in chat_route
    # 系统设置新增字段与默认值
    # Gate 17A：chat_bot_auto_reply_enabled 已彻底移除（仅 @ 唤醒）
    assert "chat_bot_auto_reply_enabled" not in system_settings.DEFAULTS
    for key, default in (("chat_bot_enabled", True), ("chat_bot_welcome_enabled", True),
                         ("chat_bot_cooldown_seconds", 30),
                         ("chat_bot_daily_limit", 200)):
        assert key in system_settings.DEFAULTS
        assert system_settings.get(key) == default
    # 机器人身份常量与只读约束
    assert chat.BOT_USER_ID == 0 and chat.BOT_NICKNAME == "星空小助手"
    # 管理员个人邀请码不再渲染到设置页但 API 兼容
    assert "personal_invite" in _text(WEB / "routes" / "settings.py")


# ================================================================ 8) 鸿蒙 v0.2.23 修复静态约束
def test_harmony_v0_2_23_nav_and_chat_fixes():
    harmony = ROOT / "sfa_harmony"
    ets = harmony / "entry" / "src" / "main" / "ets"
    index = _text(ets / "pages" / "Index.ets")
    # 底栏去掉 BlurStyle，严格跟随 App 主题半透明底色 + 0.5vp 分隔线
    assert "backgroundBlurStyle" not in index
    assert ".backgroundColor(Color2.tabBarBg)" in index
    assert ".expandSafeArea([SafeAreaType.SYSTEM], [SafeAreaEdge.BOTTOM])" in index
    # 4 个 Tab 等宽 + 内部严格居中 + 图标 24vp 居中
    assert index.count("this.TabItem(") >= 4
    tab_item = index[index.index("TabItem(index: number, kind: string, label: string)"):]
    assert "Column({ space: 4 })" in tab_item
    assert ".alignItems(HorizontalAlign.Center)" in tab_item
    assert ".justifyContent(FlexAlign.Center)" in tab_item
    assert "iconSize: 24" in tab_item
    assert ".width(24)" in tab_item and ".height(24)" in tab_item
    theme = _text(ets / "common" / "Theme.ets")
    assert "tabBarBg: '#F5141416'" in theme and "tabBarBg: '#F5FFFFFF'" in theme
    assert "static get tabBarBg(): string" in theme
    # 键盘 RESIZE + 固定顶栏 / List(layoutWeight 1) / 输入栏三段 + 自动锚定底部
    ability = _text(ets / "entryability" / "EntryAbility.ets")
    assert "setKeyboardAvoidMode(KeyboardAvoidMode.RESIZE)" in ability
    room = _text(ets / "view" / "ChatRoomPage.ets")
    assert "onAreaChange" in room and "onListAreaChange" in room
    assert ".layoutWeight(1)" in room
    assert "this.scroller.scrollEdge(Edge.Bottom)" in room
    assert "onListAreaChange(Number(newValue.height))" in room
    # 机器人消息兼容（sender_is_bot → 助手 标识）
    models = _text(ets / "model" / "ChatModels.ets")
    assert "sender_is_bot: boolean = false" in models and "out.sender_is_bot = asBool(raw.sender_is_bot)" in models
    assert "msg.sender_is_bot" in room
    # 版本硬约束
    app = json.loads(_text(harmony / "AppScope" / "app.json5"))["app"]
    assert app["versionName"] == "0.2.31" and app["versionCode"] == 1000032
    # 保活 7 核心文件不耦合聊天逻辑（隔离红线）
    for name in ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets", "NetworkWatcher.ets",
                 "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets"):
        src = _text(ets / "service" / name)
        assert "ChatService" not in src and "ChatNotifier" not in src
