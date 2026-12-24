"""Gate 17A：设置页 5-Tab 重组 + .env 可视化与单源化 + 聊天/升级/在线态精修（含 App v0.2.26）。

覆盖：
  1. 配置单源化：DB 系统设置优先于 .env（并发上限 / 避让间隔 / 视觉模型开关）；
  2. runtime_env 注册表校验（未注册键拒绝）、FRP 端口池冲突拦截（含 bindPort / 活跃设备端口）、
     frps.toml allowPorts 不一致返回待同步片段、写入 .env 原子替换 + 快照 + 立即生效 + 审计不记值；
  3. 邀请码管理独立路由 /app/invites（管理员 200 / 普通用户 403）与左侧导航入口，设置页 5 Tab；
  4. 撤回消息彻底无痕：历史接口过滤、会话预览回落、广播 message_recalled（room_key + msg_id）；
  5. 星空小助手仅 @ 唤醒、未命中知识库拒答不消耗冷却、超频返回定向 bot_notice（不落库）；
  6. 在线人数统一为全站真实在线用户去重（聊天 WS ∪ 活跃隧道），与聊天绿点同口径；
  7. file send 空 stdout（中途断连半包）自动重连并重传 1 次；
  8. 鸿蒙 v0.2.26 (1000027) 静态约束（时间分隔条 / 撤回无痕 / 超频提示 / 升级阶段）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sfa_web import (
    chat,
    config,
    db,
    device_guard,
    scheduler,
    security,
    system_settings,
    tunnel,
    upgrade,
)
from sfa_web.routes import chat as chat_routes
from sfa_web.services import chat_bot, presence, runtime_env

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"
GLOBAL = chat.GLOBAL_ROOM


class _Done:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _insert_admin(email: str = "g17a-admin@example.com") -> int:
    stamp = db.now()
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, 'admin', 1, 'active', '星海管理员', ?, ?, ?, '', 'any', '', ?)",
        (email, config.get().disclaimer_version, stamp, stamp, stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return client


def _bind_device(user_id: int, port: int = 10931) -> int:
    with db.tx() as conn:
        device_id = conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "我的手机", "HarmonyOS", f"th-{user_id}", f"sh-{user_id}",
             f"u{user_id}", port, 1),
        ).lastrowid
    return int(device_id)


# ================================================================ 1) 配置单源化
def test_single_source_db_priority_over_env(env, monkeypatch):
    """DB 系统设置优先，.env 仅在 DB 未保存时兜底（并发上限 / 避让间隔 / 视觉模型开关）。"""
    monkeypatch.setenv("SFA_MAX_PARALLEL", "7")
    monkeypatch.setenv("SFA_USER_BUSY_DEFER_SECONDS", "45")
    # DB 未保存 → env 兜底
    sched = scheduler.WatermarkScheduler(sample_provider=lambda: (0.0, 0.0))
    assert sched.limits()[1] == 7
    assert device_guard.defer_seconds() == 45
    # DB 保存后 → DB 覆盖 env（界面显示值 = 实际生效值）
    system_settings.update({"max_parallel_tasks": 12, "device_user_busy_defer_seconds": 300})
    assert sched.limits()[1] == 12
    assert device_guard.defer_seconds() == 300
    system_settings.update({"max_parallel_tasks": 30})
    assert sched.limits()[1] == 30

    # 视觉模型：.env 三项齐全也不能绕开「启用视觉模型」开关
    monkeypatch.setenv("SFA_VLM_BASE_URL", "https://env.example.com/v1")
    monkeypatch.setenv("SFA_VLM_API_KEY", "sk-env-key")
    monkeypatch.setenv("SFA_VLM_MODEL", "env-model")
    db.ex("DELETE FROM system_settings WHERE key LIKE 'vlm_%'")
    system_settings.update({"vlm_enabled": False})
    assert system_settings.cloud_model_endpoint() is None
    system_settings.update({"vlm_enabled": True})
    endpoint = system_settings.cloud_model_endpoint()
    assert endpoint and endpoint["base_url"] == "https://env.example.com/v1"
    # DB 填了字段 → DB 优先
    system_settings.update({"vlm_model": "db-model"})
    assert system_settings.cloud_model_endpoint()["model"] == "db-model"


def test_db_orphan_vision_models_json_cleaned(env):
    """幂等清理历史孤立残留键，不影响任何正常键。"""
    db.ex("INSERT OR REPLACE INTO system_settings(key, value, updated_by, updated_at)"
          " VALUES ('vision_models_json', '{}', 'test', 1)")
    db.ex("INSERT OR REPLACE INTO system_settings(key, value, updated_by, updated_at)"
          " VALUES ('vlm_model', 'keep-model', 'test', 1)")
    db.init()
    assert db.q1("SELECT 1 FROM system_settings WHERE key = 'vision_models_json'") is None
    assert system_settings.get("vlm_model") == "keep-model"


# ================================================================ 2) runtime_env 护栏
def test_runtime_env_registry_and_frp_pool_guards(env, monkeypatch, tmp_path):
    admin_id = _insert_admin()
    device_id = _bind_device(admin_id, port=10151)
    env_file = tmp_path / ".env"
    env_file.write_text("SFA_CODE_TTL=300\n# 注释保留\nSFA_FRP_PORT_START=10150\n"
                        "SFA_FRP_PORT_END=10152\nSFA_FRP_SERVER_PORT=7000\n",
                        encoding="utf-8")
    monkeypatch.setenv("SFA_ENV_FILE", str(env_file))
    frps = tmp_path / "frps.toml"
    frps.write_text('bindPort = 7000\nallowPorts = [{ start = 10150, end = 10152 }]\n',
                    encoding="utf-8")
    monkeypatch.setenv("SFA_FRPS_TOML", str(frps))
    # 夹具里的端口池与该设备端口一致
    db.ex("UPDATE devices SET remote_port = 10151 WHERE id = ?", (device_id,))

    # 未注册键一律拒绝
    with pytest.raises(runtime_env.RuntimeEnvError) as err:
        runtime_env.precheck({"SFA_NOT_A_REAL_KEY": "x"})
    assert err.value.status == 400 and "未注册" in str(err.value)

    # 端口池区间包含 bindPort → 409
    with pytest.raises(runtime_env.RuntimeEnvError) as err:
        runtime_env.precheck({"SFA_FRP_SERVER_PORT": "10151"})
    assert err.value.status == 409

    # 排除活跃设备已占用端口 → 409 且列出端口
    db.ex("UPDATE devices SET remote_port = 10151 WHERE id = ?", (device_id,))
    with pytest.raises(runtime_env.RuntimeEnvError) as err:
        runtime_env.precheck({"SFA_FRP_PORT_START": "10152", "SFA_FRP_PORT_END": "10155"})
    assert err.value.status == 409 and err.value.conflicts == [10151]
    assert "10151" in str(err.value)

    # frps.toml 与端口池不一致 → 预检通过但给出待同步片段
    result = runtime_env.precheck({"SFA_FRP_PORT_START": "10150", "SFA_FRP_PORT_END": "10160"})
    assert result["frps"]["consistent"] is False
    assert "allowPorts = [{ start = 10150, end = 10160 }]" in result["frps"]["snippet"]
    assert "frps.toml" in result["frps"]["message"]

    # 合法写入：原子替换 + 保留注释 + 快照 + 进程环境与 config 立即生效
    monkeypatch.setenv("SFA_CODE_TTL", str(config.get().code_ttl))  # 用例结束自动还原进程环境
    applied = runtime_env.apply({"SFA_CODE_TTL": "720"}, actor_id=admin_id)
    assert applied["applied"] == ["SFA_CODE_TTL"]
    content = env_file.read_text(encoding="utf-8")
    assert "SFA_CODE_TTL=720" in content and "# 注释保留" in content
    assert content.count("SFA_CODE_TTL=") == 1
    assert config.get().code_ttl == 720
    assert list((tmp_path / ".env.snapshots").glob(".env.*"))
    # 审计只记键名，不记值
    audit = db.q("SELECT detail, target FROM audit_log WHERE action = 'runtime_env.save'")
    assert audit and all("720" not in json.dumps(dict(row), ensure_ascii=False)
                         for row in audit)
    # 还原进程环境与运行配置，避免污染后续用例
    os.environ.pop("SFA_CODE_TTL", None)
    config.configure()


def test_runtime_env_endpoints_require_admin_and_mask_secrets(env, client, monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SFA_SECRET_KEY=file-line-value\nSFA_SMTP_PASS=env-pass\n",
                        encoding="utf-8")
    monkeypatch.setenv("SFA_ENV_FILE", str(env_file))
    monkeypatch.setenv("SFA_SECRET_KEY", "sfa-test-signing-value-abc")
    admin_id = _insert_admin("g17a-env-admin@example.com")
    client.cookies.clear()
    admin_c = _client_as(client.app, admin_id)

    # 普通用户 / 未登录 403/401
    assert TestClient(client.app).get("/api/v1/admin/runtime-env").status_code in (401, 403)

    resp = admin_c.get("/api/v1/admin/runtime-env")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["groups"] and data["baseline"] and data["sources"]
    body = json.dumps(data, ensure_ascii=False)
    assert "sfa-test-signing-value-abc" not in body, "接口绝不能回显密钥明文"
    assert "env-pass" not in body
    # C 类来源对照：DB 有值 → DB 优先
    system_settings.update({"smtp_host": "smtp.db.example.com"})
    data2 = admin_c.get("/api/v1/admin/runtime-env").json()
    smtp_row = next(x for x in data2["sources"] if x["env"] == "SFA_SMTP_HOST")
    assert smtp_row["source"] == "DB" and smtp_row["db_value"] == "smtp.db.example.com"

    # 干跑预检 + 写入接口
    check = admin_c.post("/api/v1/admin/runtime-env/check", json={"values": {"SFA_CODE_TTL": "660"}})
    assert check.status_code == 200 and check.json()["values"]["SFA_CODE_TTL"] == "660"
    bad = admin_c.post("/api/v1/admin/runtime-env/check", json={"values": {"SFA_NOPE": "1"}})
    assert bad.status_code == 400
    monkeypatch.setenv("SFA_CODE_TTL", str(config.get().code_ttl))
    patch = admin_c.patch("/api/v1/admin/runtime-env", json={"values": {"SFA_CODE_TTL": "900"}})
    assert patch.status_code == 200 and patch.json()["applied"] == ["SFA_CODE_TTL"]
    assert "SFA_CODE_TTL=900" in env_file.read_text(encoding="utf-8")
    os.environ.pop("SFA_CODE_TTL", None)
    config.configure()


# ================================================================ 3) 5-Tab 与邀请码独立页
def test_invites_route_and_settings_five_tabs(env, client, helpers):
    admin_id = _insert_admin("g17a-tab-admin@example.com")
    client.cookies.clear()
    admin_c = _client_as(client.app, admin_id)

    # 邀请码独立页：管理员 200 且包含 KPI / 列表 / 生成弹窗
    page = admin_c.get("/app/invites")
    assert page.status_code == 200, page.text
    html = page.text
    for token in ("inviteKpiGrid", "invites-table", "inviteModal", "invites.js",
                  "生成邀请码", "inviteStatusSelect"):
        assert token in html, f"/app/invites 缺少 {token}"

    # 设置页：5 个一级 Tab，且不再包含邀请码面板
    settings_html = admin_c.get("/app/settings").text
    for name in ("account", "site", "capability", "data", "samples", "env"):
        assert f'data-settings-tab="{name}"' in settings_html
        assert f'data-settings-panel="{name}"' in settings_html
    assert 'data-settings-tab="invites"' not in settings_html
    assert "panelInvites" not in settings_html
    assert "invites.js" not in settings_html
    # 5 个 Tab 名称与职责对应
    for label in (">账号<", ">站点<", ">能力接入<", ">数据与审核<", ">样本与识别<", ">运行环境<"):
        assert label in settings_html
    # 卡片归属：数据与审核 / 能力接入 / 站点
    assert 'id="chatModBlock"' in settings_html and 'id="s3Block"' in settings_html
    assert 'id="envEditCard"' in settings_html and 'id="envBaseCard"' in settings_html
    # 站点名 / 公网地址在站点信息中展示，在运行环境可改（单一写入口）
    assert 'id="siteNameText"' in settings_html and 'id="siteUrlText"' in settings_html

    # 左侧导航新增「邀请码管理」一级入口（位于用户管理附近）
    nav = _text(TEMPLATES / "base.html")
    assert 'href="/app/invites"' in nav and "邀请码管理" in nav
    assert nav.index('href="/app/users"') < nav.index('href="/app/invites"')

    # 普通用户访问 /app/invites → 403
    stamp = db.now()
    normal_id = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES ('g17a-normal@example.com', 'user', 0, 'active', '普通用户甲',"
        " ?, ?, ?, '', 'any', '', ?)",
        (config.get().disclaimer_version, stamp, stamp, stamp)))
    normal_c = _client_as(client.app, normal_id)
    assert normal_c.get("/app/invites").status_code == 403
    # 普通用户设置页仅见「账号」Tab
    user_settings_html = normal_c.get("/app/settings").text
    assert 'data-settings-tab="account"' in user_settings_html
    assert 'data-settings-tab="site"' not in user_settings_html


# ================================================================ 4) 撤回彻底无痕
def test_recall_removes_from_history_and_broadcasts_minimal_event(env, client, helpers, monkeypatch):
    admin_id = _insert_admin("g17a-recall-admin@example.com")
    admin_c = _client_as(client.app, admin_id)
    chat.send_message({"id": admin_id}, GLOBAL, msg_type="text", content="第一条消息")
    second = chat.send_message({"id": admin_id}, GLOBAL, msg_type="text", content="第二条将被撤回")

    broadcasts: list[dict] = []

    async def fake_broadcast(room_key: str, payload: dict) -> None:
        broadcasts.append({"room_key": room_key, **payload})

    async def fake_unread_all() -> None:
        return None

    monkeypatch.setattr(chat_routes.hub, "broadcast_room", fake_broadcast)
    monkeypatch.setattr(chat_routes.hub, "broadcast_unread_all", fake_unread_all)

    resp = admin_c.delete(f"/api/v1/chat/messages/{second['id']}")
    assert resp.status_code == 200, resp.text

    # 广播：最小化撤回事件（room_key + msg_id），不含正文
    recalled = [b for b in broadcasts if b.get("type") == "message_recalled"]
    assert recalled and recalled[0]["msg_id"] == second["id"] and recalled[0]["room_key"] == GLOBAL
    assert "content" not in recalled[0]

    # 历史接口彻底过滤掉已撤回消息
    history = admin_c.get(f"/api/v1/chat/rooms/{GLOBAL}/messages").json()
    ids = [m["id"] for m in history["items"]]
    assert second["id"] not in ids
    assert all(not m.get("deleted") for m in history["items"])
    # 会话预览回落到上一条可见消息，而不是「该消息已撤回」
    rooms = admin_c.get("/api/v1/chat/rooms").json()["rooms"]
    global_room = next(r for r in rooms if r["room_key"] == GLOBAL)
    assert global_room["last_message"] == "第一条消息"


# ================================================================ 5) 机器人仅 @ 唤醒 + 定向提示
def _bot_msg(uid: int, content: str, **extra) -> dict:
    base = {"id": 1, "room_key": GLOBAL, "sender_id": uid, "msg_type": "text",
            "content": content, "deleted": 0, "sender_is_bot": False}
    base.update(extra)
    return base


def _bot_user(uid: int) -> dict:
    return {"id": uid, "nickname": "测试花友", "role": "user"}


def test_bot_only_mentions_and_transient_notice(env, monkeypatch):
    uid = 9001
    calls: list[str] = []

    def fake_answer(user, question, *, log=None):
        calls.append(question)
        if "天气" in question:
            return chat_bot.KB_REFUSAL_TEXT, "kb-guard"
        return "这是回答", "primary-model"

    monkeypatch.setattr(chat_bot, "generate_answer", fake_answer)
    system_settings.update({"chat_bot_enabled": True, "chat_bot_cooldown_seconds": 30,
                            "chat_bot_daily_limit": 200})

    # 未 @ 的求助问句不再自动响应（关键词/问句自动回复已彻底移除）
    text, notice = chat_bot.maybe_reply_detail(_bot_user(uid), GLOBAL, _bot_msg(uid, "隧道怎么连接？"))
    assert text == "" and notice is None and calls == []

    # 未命中知识库：直接拒答、不调用模型、不消耗冷却
    text, notice = chat_bot.maybe_reply_detail(_bot_user(uid), GLOBAL, _bot_msg(uid, "@星空小助手 今天天气"))
    assert text == chat_bot.KB_REFUSAL_TEXT and notice is None

    # 紧接着 @ 命中知识库：不受冷却限制（拒答未占用冷却）
    text, notice = chat_bot.maybe_reply_detail(_bot_user(uid), GLOBAL, _bot_msg(uid, "@星空小助手 怎么绑定"))
    assert text == "这是回答" and notice is None and len(calls) == 2

    # 冷却内再次 @：返回定向临时提示，且绝不写入消息表
    before = db.q1("SELECT COUNT(*) AS n FROM chat_messages WHERE room_key = ?", (GLOBAL,))["n"]
    text, notice = chat_bot.maybe_reply_detail(_bot_user(uid), GLOBAL, _bot_msg(uid, "@星空小助手 再问"))
    assert text == "" and notice and notice["type"] == "bot_notice"
    assert "秒后再试" in notice["msg"] and notice["retry_after"] >= 1
    assert notice["room_key"] == GLOBAL
    after = db.q1("SELECT COUNT(*) AS n FROM chat_messages WHERE room_key = ?", (GLOBAL,))["n"]
    assert after == before

    # 每日上限：同样只给定向提示
    system_settings.update({"chat_bot_daily_limit": 1})
    chat_bot.reset_state()
    db.ex("UPDATE system_settings SET value = ? WHERE key = 'chat_bot_daily_count'",
          (str(chat_bot.today_count() + 5),))
    db.ex("INSERT INTO system_settings(key, value, updated_by, updated_at) VALUES"
          " ('chat_bot_daily_date', ?, 'test', 1)"
          " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
          (chat_bot._today(),))
    text, notice = chat_bot.maybe_reply_detail(_bot_user(uid), GLOBAL, _bot_msg(uid, "@星空小助手 上限"))
    assert text == "" and notice and "今日" in notice["msg"]


def test_bot_notice_sent_only_to_asker_via_ws(env, client, monkeypatch):
    """超频提示通过 WS 定向发送给提问者本人（不落库、不进群）。"""
    admin_id = _insert_admin("g17a-bot-admin@example.com")
    sent: list[dict] = []

    async def fake_send_user(user_id: int, payload: dict) -> None:
        sent.append({"user_id": user_id, **payload})

    async def fake_broadcast(room_key: str, payload: dict) -> None:
        sent.append({"broadcast": room_key, **payload})

    async def fake_unread_all() -> None:
        return None

    monkeypatch.setattr(chat_routes.hub, "send_user", fake_send_user)
    monkeypatch.setattr(chat_routes.hub, "broadcast_room", fake_broadcast)
    monkeypatch.setattr(chat_routes.hub, "broadcast_unread_all", fake_unread_all)
    monkeypatch.setattr(chat_bot, "maybe_reply_detail",
                        lambda user, room, msg, log=None: ("", {
                            "type": "bot_notice", "room_key": room,
                            "msg": "星空小助手休息中，请 18 秒后再试", "retry_after": 18}))
    message = {"id": 1, "sender_id": admin_id, "msg_type": "text", "content": "@星空小助手 hi"}
    import asyncio

    asyncio.run(chat_routes._run_chat_bot({"id": admin_id}, GLOBAL, message))
    notices = [x for x in sent if x.get("type") == "bot_notice"]
    assert notices and notices[0]["user_id"] == admin_id and "18 秒" in notices[0]["msg"]
    assert not any(x.get("type") == "message" for x in sent)


# ================================================================ 6) 在线人数统一口径
def test_online_users_dedup_chat_ws_union_tunnels(env, client, monkeypatch):
    admin_id = _insert_admin("g17a-online-admin@example.com")
    other_id = int(db.ex(
        "INSERT INTO users(email, role, status, nickname, created_at)"
        " VALUES ('g17a-online-other@example.com', 'user', 'active', '另一用户', ?)", (db.now(),)))
    device_id = _bind_device(other_id, port=10932)

    monkeypatch.setattr(chat, "online_ids", lambda: {admin_id})
    monkeypatch.setattr(tunnel, "device_online", lambda device: int(device["id"]) == device_id)
    assert presence.online_user_ids() == {admin_id, other_id}

    # 同一用户既是聊天在线又有活跃隧道 → 去重为 1
    monkeypatch.setattr(chat, "online_ids", lambda: {other_id})
    assert presence.online_user_ids() == {other_id}

    # 状态接口在线人数与该口径一致
    monkeypatch.setattr(tunnel, "device_online", lambda device: False)
    monkeypatch.setattr(chat, "online_ids", lambda: {admin_id, other_id})
    c = _client_as(client.app, admin_id)
    metrics = c.get("/api/v1/metrics").json()
    assert metrics["online_devices"] == 2


# ================================================================ 7) file send 空输出重传
def _release(env_path: Path, data: bytes = b"NEW-HAP", version_code: int = 1000027) -> dict:
    import hashlib
    import time

    from sfa_web import app_release

    folder = env_path / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / app_release.HAP_NAME).write_bytes(data)
    meta = {"version_code": version_code, "version_name": "0.2.26",
            "bundle_name": "com.mozuiapp.sfa", "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data), "release_notes": "gate17a",
            "updated_at": int(time.time())}
    (folder / app_release.META_NAME).write_text(json.dumps(meta, ensure_ascii=False),
                                                encoding="utf-8")
    return meta


def test_file_send_empty_stdout_reconnects_and_resends_once(env, monkeypatch):
    admin_id = _insert_admin("g17a-send-admin@example.com")
    _bind_device(admin_id, port=10933)
    meta = _release(env)
    monkeypatch.setattr(tunnel, "online", lambda port: True)
    monkeypatch.setattr(upgrade, "RECONNECT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(upgrade, "CONNECT_RETRY_INTERVAL_SECONDS", 0.01)

    state = {"sends": 0, "tconn": 0, "echo": 0}

    def runner(args, timeout=120.0):
        joined = " ".join(str(a) for a in args)
        if str(args[0]) == "tconn":
            state["tconn"] += 1
            return _Done(0, "[Info]Target is connected, repeat operation")
        if str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10933")
        if "file" in joined and "send" in joined:
            state["sends"] += 1
            if state["sends"] == 1:
                # 中途断连：rc=0 但 stdout 为空（只传了半包）
                return _Done(0, "")
            return _Done(0, "FileTransfer finish, Size:7")
        if "echo ok" in joined:
            state["echo"] += 1
            return _Done(0, "ok")
        if "sha256sum" in joined:
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        return _Done(0, "ok")

    final = upgrade.push_upgrade(user_id=admin_id, task={"running": False}, runner=runner)
    assert final["status"] == "installing", final
    assert state["sends"] == 2, "空 stdout 应自动重连并重传 1 次"
    assert state["echo"] >= 1, "重连后必须 echo ok 确认"
    assert state["tconn"] >= 2


# ================================================================ 8) 鸿蒙 v0.2.26 静态约束
def test_harmony_v0_2_26_chat_and_upgrade_fixes():
    app_json = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    assert '"versionName": "0.2.26"' in app_json and '"versionCode": 1000027' in app_json

    room = _text(ETS / "view" / "ChatRoomPage.ets")
    # 撤回无痕：从列表直接移除节点，不保留「该消息已撤回」占位（仅兼容保留的旧分支）
    assert "onMessageDeleted" in room and "removeMessage" in room
    assert "needTimeSep" in room and "fmtSepTime" in room
    assert "昨天 " in room and "timeSepOf" in room
    assert "botNotice" in room and "showBotNotice" in room and "4000" in room

    service = _text(ETS / "service" / "ChatService.ets")
    assert "message_recalled" in service and "emitMessageDeleted" in service
    assert "bot_notice" in service and "emitBotNotice" in service

    models = _text(ETS / "model" / "ChatModels.ets")
    assert "msg_id?: number" in models

    connect = _text(ETS / "view" / "ConnectTab.ets")
    assert "upgradeRunning" in connect and "upgradeBannerText" in connect
    assert "正在传输安装包" in connect and "校验安装包" in connect and "正在安装并重启" in connect
    assert "startUpgradeWatch" in connect


# ================================================================ 9) Web 静态约束
def test_web_static_contracts_for_gate17a():
    release_js = _text(STATIC / "release.js")
    # 有新版本时优先可点击「推送客户端」，不被残留 done 状态盖住
    idx_running = release_js.index("if (running) {")
    idx_update = release_js.index("if (d.has_update) {")
    idx_done = release_js.index("if (up.status === 'done') {")
    assert idx_running < idx_update < idx_done

    chat_js = _text(STATIC / "chat.js")
    assert "message_recalled" in chat_js and "removeMessage" in chat_js
    assert "showBotNotice" in chat_js and "bot_notice" in chat_js
    assert "openMemberCard(peerId)" in chat_js
    assert "在用户管理中查看裂变树" not in chat_js
    assert "暂无异常标签" not in chat_js

    status_html = _text(TEMPLATES / "status.html")
    assert "邀请码 " in status_html and "专属码：" not in status_html
    assert "invite-chip-ico" not in status_html

    settings_js = _text(STATIC / "settings.js")
    assert "/api/v1/admin/runtime-env" in settings_js and "loadRuntimeEnv" in settings_js
    assert "a-chat-bot-auto" not in settings_js
    invites_js = _text(STATIC / "invites.js")
    assert "bindInvites" in invites_js and "loadInvites" in invites_js
