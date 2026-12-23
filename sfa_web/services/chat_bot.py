"""Gate 16B：总群本地智能助手「星空小助手」。

- 机器人身份：只读系统身份（不占用 users 表、不计入用户统计、不可登录 / 封禁 / 删除），
  消息以 `sender_id = 0` 落入标准总群（`group:global`），Web 与鸿蒙 App 原生兼容；
- 触发：`@星空小助手`（或正文包含「星空小助手」）必触发；开启「自动响应高频求助问句」后
  普通求助问句（怎么 / 如何 / 请问 / 求助…）也会响应；
- 通道感知：读取提问者 `allowed_channel` 与实际通道，只按其所属通道作答；
- 模型：复用系统视觉模型 API 主 / 备配置（含 `enc:v1:` 密文 Key），主备自动兜底；
  纯文本 `/chat/completions` 调用，超时 20 秒，不阻塞主聊天流；
- 防刷屏：单用户冷却（默认 30s）+ 全群每日上限（默认 200 次）+ 进程内并发保护。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .. import channels, chat, cloud_vlm, db, moderation, system_settings
from . import chat_bot_kb

BOT_USER_ID = 0
BOT_NAME = "星空小助手"
BOT_MENTION = "@星空小助手"
BOT_AVATAR_SEED = "bot"
MAX_QUESTION_LEN = 500
# Gate 16C：放宽回复上限，配合 max_tokens=1200 彻底避免回答被截断（提示词控制在 250~450 字内收尾）
MAX_REPLY_LEN = 1800
LLM_MAX_TOKENS = 1200
LLM_TIMEOUT_SECONDS = 20.0
# Gate 16C：未命中本地知识库高相关片段时的固定礼貌拒答（绝不调用模型编造答案）
KB_REFUSAL_TEXT = "抱歉，我的知识库暂未收录该问题，建议查看「使用手册」或在群里联系管理员。"
HISTORY_LIMIT = 6

# 高频求助问句特征（仅当 chat_bot_auto_reply_enabled 开启时生效）
HELP_KEYWORDS = (
    "怎么", "如何", "为什么", "为啥", "请问", "求助", "怎么弄", "在哪", "哪里", "能不能",
    "可以吗", "是什么意思", "怎么设置", "无法", "失败", "断线", "离线", "绑定", "连接",
)
_QUESTION_MARKS = ("？", "?")

_COOLDOWN_LOCK = threading.Lock()
_LAST_REPLY_AT: dict[int, float] = {}
_BUSY = threading.Lock()


def reset_state() -> None:
    """测试用：清空冷却表与并发锁状态。"""
    with _COOLDOWN_LOCK:
        _LAST_REPLY_AT.clear()
    if _BUSY.locked():
        try:
            _BUSY.release()
        except RuntimeError:
            pass


def _now() -> float:
    return time.time()


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime(_now()))


def config() -> dict[str, Any]:
    eff = system_settings.effective()
    try:
        cooldown = int(eff.get("chat_bot_cooldown_seconds") if eff.get("chat_bot_cooldown_seconds") is not None else 30)
    except (TypeError, ValueError):
        cooldown = 30
    try:
        daily = int(eff.get("chat_bot_daily_limit") if eff.get("chat_bot_daily_limit") is not None else 200)
    except (TypeError, ValueError):
        daily = 200
    return {
        "enabled": bool(eff.get("chat_bot_enabled", True)),
        "welcome_enabled": bool(eff.get("chat_bot_welcome_enabled", True)),
        "auto_reply": bool(eff.get("chat_bot_auto_reply_enabled", False)),
        "cooldown": max(0, min(3600, cooldown)),
        "daily_limit": max(0, min(100000, daily)),
    }


def today_count() -> int:
    eff = system_settings.effective()
    if str(eff.get("chat_bot_daily_date") or "") != _today():
        return 0
    try:
        return max(0, int(eff.get("chat_bot_daily_count") or 0))
    except (TypeError, ValueError):
        return 0


def _bump_today() -> int:
    stamp = db.now()
    today = _today()
    current = today_count()
    next_count = current + 1
    with db.tx() as conn:
        for key, value in (("chat_bot_daily_date", today), ("chat_bot_daily_count", str(next_count))):
            conn.execute(
                "INSERT INTO system_settings(key, value, updated_by, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                " value = excluded.value, updated_by = excluded.updated_by,"
                " updated_at = excluded.updated_at",
                (key, value, "system", stamp),
            )
    return next_count


def active_model_text() -> str:
    """当前复用的主 / 备模型文案（系统设置卡片展示）。"""
    endpoint = system_settings.cloud_model_endpoint()
    if not endpoint:
        return ""
    primary = str(endpoint.get("model") or "")
    fallback = endpoint.get("fallback")
    if isinstance(fallback, dict) and str(fallback.get("model") or "").strip():
        return f"{primary}（备：{fallback.get('model')}）"
    return primary


def user_channel(user: dict[str, Any] | None) -> str:
    """用户所属通道：优先账号允许通道；通用账号再看已激活通道。"""
    if not user:
        return chat_bot_kb.CHANNEL_ALL
    uid = int(user.get("id") or 0)
    try:
        allowed = channels.allowed_channel_of(uid)
    except Exception:  # noqa: BLE001 - 通道查询失败按通用处理
        allowed = "any"
    if allowed in {chat_bot_kb.CHANNEL_APP, chat_bot_kb.CHANNEL_FRP}:
        return allowed
    try:
        active = channels.channel_of(uid)
    except Exception:  # noqa: BLE001
        active = ""
    if active in {chat_bot_kb.CHANNEL_APP, chat_bot_kb.CHANNEL_FRP}:
        return active
    return chat_bot_kb.CHANNEL_ALL


def _channel_label(channel: str) -> str:
    if channel == chat_bot_kb.CHANNEL_FRP:
        return "FRP 助手（通道 B）"
    if channel == chat_bot_kb.CHANNEL_APP:
        return "星空助手 App（通道 A）"
    return "通用（通道 A / 通道 B 均可）"


def is_trigger(text: str, *, auto_reply: bool = False) -> bool:
    body = str(text or "").strip()
    if not body:
        return False
    if BOT_NAME in body or BOT_MENTION in body:
        return True
    if not auto_reply:
        return False
    if len(body) > MAX_QUESTION_LEN:
        return False
    if any(mark in body for mark in _QUESTION_MARKS):
        return True
    return any(word in body for word in HELP_KEYWORDS)


def _message_is_bot(message: dict[str, Any] | None) -> bool:
    if not isinstance(message, dict):
        return False
    if message.get("sender_is_bot"):
        return True
    return int(message.get("sender_id") or 0) == BOT_USER_ID


def _history_lines(room_key: str, limit: int = HISTORY_LIMIT) -> list[str]:
    try:
        rows = db.q(
            "SELECT sender_id, content, deleted FROM chat_messages WHERE room_key = ?"
            " AND deleted = 0 ORDER BY id DESC LIMIT ?", (room_key, max(1, limit)),
        )
    except Exception:  # noqa: BLE001 - 历史上下文失败不影响回答
        return []
    lines: list[str] = []
    for row in reversed(rows):
        text = str(row.get("content") or "").strip().replace("\n", " ")[:120]
        if not text:
            continue
        who = BOT_NAME if int(row.get("sender_id") or 0) == BOT_USER_ID else "花友"
        lines.append(f"{who}：{text}")
    return lines


# ---------------------------------------------------------------- 模型调用（主备兜底）

def _extract_reply(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            parts = [str(p.get("text") or "") for p in content if isinstance(p, dict)]
            return "".join(parts).strip()
        return str(content or "").strip()
    return str(first.get("text") or "").strip()


def _has_reply(data: dict[str, Any]) -> bool:
    return bool(_extract_reply(data))


def _complete_text(messages: list[dict[str, str]], *, timeout: float = LLM_TIMEOUT_SECONDS,
                   log: Any = None) -> tuple[str, str]:
    """主模型优先，失败自动切换备用模型（各自使用自己的 model 名称）。返回 (文本, 模型名)。"""
    endpoint = system_settings.cloud_model_endpoint()
    if not endpoint:
        raise RuntimeError("视觉模型 API 未配置，暂时无法回答")
    chain: list[dict[str, Any]] = [endpoint]
    fallback = endpoint.get("fallback")
    if isinstance(fallback, dict):
        chain.append(fallback)
    errors: list[str] = []
    for idx, item in enumerate(chain):
        body = {
            "model": str(item.get("model") or ""),
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": LLM_MAX_TOKENS,
            "stream": False,
        }
        try:
            data = cloud_vlm.chat_completion(item, body, timeout=timeout)
        except cloud_vlm.CloudVlmError as exc:
            errors.append(f"{'主' if idx == 0 else '备'}（{str(exc)[:80]}）")
            if log is not None:
                try:
                    log(f"星空小助手模型调用失败：{str(exc)[:120]}")
                except Exception:  # noqa: BLE001
                    pass
            continue
        text = _extract_reply(data).strip()
        if not text:
            errors.append(f"{'主' if idx == 0 else '备'}（空响应）")
            continue
        return text, str(data.get("model") or item.get("model") or "")
    raise RuntimeError("模型调用失败：" + "；".join(errors or ["无可用模型"]))


def _clean_reply(text: str) -> str:
    """清理模型输出里生硬的 Markdown 标题符号（### / ## 等），保留正文与编号。"""
    import re

    cleaned = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", str(text or ""))
    return cleaned.strip()


def generate_answer(user: dict[str, Any], question: str, *, log: Any = None) -> tuple[str, str]:
    """按用户通道检索知识库并调用模型，返回 (回答, 模型名)。

    Gate 16C：先做相关性阈值判定 —— 未命中本地知识库高相关片段时直接返回固定礼貌拒答，
    绝不调用模型自由发挥；命中后才会带上严格约束的 System Prompt 调用模型（不回填空泛兜底段落）。
    """
    channel = user_channel(user)
    if not chat_bot_kb.has_relevant(question, channel):
        return KB_REFUSAL_TEXT, "kb-guard"
    system_prompt = chat_bot_kb.build_system_prompt(channel, question)
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    history = _history_lines(chat.GLOBAL_ROOM)
    if history:
        messages.append({"role": "user", "content": "最近群聊上下文（仅供参考）：\n" + "\n".join(history)})
        messages.append({"role": "assistant", "content": "收到，我会结合上下文回答。"})
    messages.append({"role": "user", "content": str(question or "").strip()[:MAX_QUESTION_LEN]})
    text, model = _complete_text(messages, log=log)
    text = _clean_reply(text)
    if len(text) > MAX_REPLY_LEN:
        text = text[:MAX_REPLY_LEN].rstrip()
    return text, model


# ---------------------------------------------------------------- 触发 / 防刷屏 / 落库

def _clean_question(text: str, nickname: str = "") -> str:
    body = str(text or "")
    body = body.replace(BOT_MENTION, " ").replace(BOT_NAME, " ")
    if nickname:
        body = body.replace("@" + nickname, " ")
    return " ".join(body.split()).strip()[:MAX_QUESTION_LEN]


def maybe_reply(user: dict[str, Any], room_key: str, message: dict[str, Any] | None, *,
                log: Any = None) -> str:
    """判断是否响应并返回回答文本；不满足条件（开关 / 冷却 / 上限 / 自身消息）返回空串。"""
    cfg = config()
    if not cfg["enabled"]:
        return ""
    if str(room_key or "") != chat.GLOBAL_ROOM:
        return ""
    if not isinstance(message, dict) or _message_is_bot(message):
        return ""
    if int(message.get("deleted") or 0) or str(message.get("msg_type") or "text") != "text":
        return ""
    sender_id = int(message.get("sender_id") or 0)
    if sender_id <= 0 or sender_id != int(user.get("id") or 0):
        return ""
    if moderation.is_banned(user):
        return ""
    raw = str(message.get("content") or "").strip()
    if not raw or len(raw) > MAX_QUESTION_LEN * 2:
        return ""
    if not is_trigger(raw, auto_reply=cfg["auto_reply"]):
        return ""
    question = _clean_question(raw, str(user.get("nickname") or ""))
    if not question:
        question = raw[:MAX_QUESTION_LEN]
    # 每日全群上限
    if cfg["daily_limit"] <= 0 or today_count() >= cfg["daily_limit"]:
        return ""
    # 单用户冷却
    now = _now()
    with _COOLDOWN_LOCK:
        last = float(_LAST_REPLY_AT.get(sender_id) or 0.0)
        if cfg["cooldown"] > 0 and now - last < cfg["cooldown"]:
            return ""
    if not _BUSY.acquire(blocking=False):
        return ""  # 已有回答在生成，避免并发堆积
    try:
        # 再查一次冷却（并发保护）
        with _COOLDOWN_LOCK:
            last = float(_LAST_REPLY_AT.get(sender_id) or 0.0)
            if cfg["cooldown"] > 0 and _now() - last < cfg["cooldown"]:
                return ""
        text, _model = generate_answer(user, question, log=log)
        if not text:
            return ""
        with _COOLDOWN_LOCK:
            _LAST_REPLY_AT[sender_id] = _now()
        _bump_today()
        return text
    except Exception:  # noqa: BLE001 - 机器人失败绝不影响正常聊天
        return ""
    finally:
        _BUSY.release()


def post_bot_message(room_key: str, text: str, *, mention_user_id: int = 0) -> dict[str, Any]:
    """以机器人身份（sender_id=0）写入群消息并返回广播用消息字典。"""
    stamp = db.now()
    body = str(text or "").strip()[:MAX_REPLY_LEN]
    mentions_json = "[]"
    if int(mention_user_id or 0) > 0:
        import json

        mentions_json = json.dumps([int(mention_user_id)])
    msg_id = db.ex(
        "INSERT INTO chat_messages(room_key, sender_id, msg_type, content, media_key,"
        " media_storage, media_mime, deleted, reply_to_msg_id, mentions_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,0,0,?,?)",
        (room_key, BOT_USER_ID, "text", body, "", "local", "", mentions_json, stamp),
    )
    row = db.q1("SELECT * FROM chat_messages WHERE id = ?", (int(msg_id),))
    return chat.bot_message(row or {})


def welcome_text(user: dict[str, Any]) -> str:
    name = str(user.get("nickname") or "").strip() or "花友"
    channel = user_channel(user)
    return (
        f"@{name} 欢迎加入星空交流总群！你的所属通道是 {_channel_label(channel)}，"
        "接入步骤可在控制台「连接向导」完成，详细图文说明见使用手册 /manual。"
        "遇到问题可以在群里 @星空小助手 提问。"
    )


def send_welcome(user: dict[str, Any] | None) -> dict[str, Any] | None:
    """新用户首次入群欢迎语（开关关闭或发送失败返回 None）。"""
    if not user or not config()["welcome_enabled"] or not config()["enabled"]:
        return None
    uid = int(user.get("id") or 0)
    if uid <= 0:
        return None
    try:
        return post_bot_message(chat.GLOBAL_ROOM, welcome_text(user), mention_user_id=uid)
    except Exception:  # noqa: BLE001 - 欢迎语失败不阻断注册
        return None
