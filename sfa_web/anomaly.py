"""Gate 14A：用户异常状态两级标签（规则引擎 + 大模型按需研判）。

一级规则引擎（实时 0 成本）：
  - 高流量     累计下行流量 ≥ 5 GB（或单日流量异常）；
  - 频繁断连   近 24 小时 frp.login 事件 ≥ 8 次；
  - 持续报错   近 24 小时任务异常 / 对账失败 ≥ 3 次；
  - 裂变异常   近 24 小时新增直邀 ≥ 5 人。

二级 AI 研判（按需触发，缓存落库 users.ai_tags_json）：
  - 复用系统设置已配置的大模型 API（cloud_model_endpoint）；
  - 发送脱敏使用参数（在线时长、流量、断连与异常次数、裂变深度），
    要求返回 1~3 个简短中文标签 + 一句话建议；
  - 未配置大模型时优雅返回 configured=False，不影响一级规则标签。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from . import cloud_vlm, db, system_settings

# 规则阈值
HIGH_TRAFFIC_BYTES = 5 * 1024 ** 3          # 5 GB
RECONNECT_24H_THRESHOLD = 8
ERROR_24H_THRESHOLD = 3
FISSION_24H_THRESHOLD = 5
AI_CACHE_TTL_SECONDS = 6 * 3600
# Gate 14G：管理员删除规则标签后的忽略窗口（与一级规则的 24 小时统计窗一致）
TAG_WINDOW_SECONDS = 24 * 3600

TAG_META: dict[str, dict[str, str]] = {
    "high_traffic": {"label": "高流量", "level": "warn"},
    "frequent_disconnect": {"label": "频繁断连", "level": "warn"},
    "continuous_error": {"label": "持续报错", "level": "danger"},
    "fission_burst": {"label": "裂变异常", "level": "warn"},
}


def _window(now: int, hours: int = 24) -> int:
    return int(now) - hours * 3600


def gather_metrics(user_id: int, *, now: int | None = None) -> dict[str, Any]:
    """收集单个用户的脱敏统计指标（规则引擎与 AI 研判共用）。"""
    uid = int(user_id)
    moment = db.now() if now is None else int(now)
    since = _window(moment)
    user = db.q1("SELECT * FROM users WHERE id = ?", (uid,)) or {}
    device = db.q1(
        "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    total_down = int((device or {}).get("total_down_bytes") or 0)
    total_online = int((device or {}).get("total_online_seconds") or 0)
    duration = db.q1("SELECT total_seconds FROM task_duration WHERE user_id = ?", (uid,))
    task_total = int((duration or {}).get("total_seconds") or 0)
    reconnect_24h = int((db.q1(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'frp.login' AND created_at >= ?"
        " AND (target = ? OR target = ?)",
        (since, f"u{uid}", str((device or {}).get("id") or "")),
    ) or {}).get("n") or 0)
    error_24h = int((db.q1(
        "SELECT COUNT(*) AS n FROM audit_log WHERE created_at >= ? AND ("
        " (action = 'notify.sent' AND detail = 'task_error')"
        " OR (action = 'farm.reconcile.failed' AND actor_id = ?))",
        (since, uid),
    ) or {}).get("n") or 0)
    invitee_24h = int((db.q1(
        "SELECT COUNT(*) AS n FROM invite_codes WHERE owner_user_id = ?"
        " AND used_by_user_id > 0 AND used_at >= ?",
        (uid, since),
    ) or {}).get("n") or 0)
    invitee_total = int((db.q1(
        "SELECT COUNT(*) AS n FROM invite_codes WHERE owner_user_id = ? AND used_by_user_id > 0",
        (uid,),
    ) or {}).get("n") or 0)
    # 裂变深度：沿 owner_user_id 链向上追溯（最多 10 层）
    depth = 0
    cursor = uid
    seen = {uid}
    for _ in range(10):
        row = db.q1(
            "SELECT owner_user_id FROM invite_codes WHERE used_by_user_id = ?"
            " AND owner_user_id > 0 ORDER BY id ASC LIMIT 1", (cursor,),
        )
        owner = int((row or {}).get("owner_user_id") or 0)
        if not owner or owner in seen:
            break
        seen.add(owner)
        cursor = owner
        depth += 1
    days = max(1, (moment - int(user.get("created_at") or moment)) // 86400 + 1)
    return {
        "user_id": uid,
        "role": str(user.get("role") or "user"),
        "total_down_bytes": total_down,
        "total_online_seconds": total_online,
        "task_total_seconds": task_total,
        "reconnect_24h": reconnect_24h,
        "error_24h": error_24h,
        "invitee_24h": invitee_24h,
        "invitee_total": invitee_total,
        "fission_depth": depth,
        "account_days": days,
    }


def active_dismissals(user_id: int, *, now: int | None = None) -> set[str]:
    """Gate 14G：当前仍在忽略窗口内的规则标签 key 集合。"""
    moment = db.now() if now is None else int(now)
    try:
        rows = db.q(
            "SELECT tag_key FROM tag_dismissals WHERE user_id = ? AND expires_at > ?",
            (int(user_id), moment),
        )
    except Exception:  # noqa: BLE001 - 旧库尚未建表时按无忽略处理
        return set()
    return {str(r.get("tag_key") or "") for r in rows if r.get("tag_key")}


def active_dismissals_map(*, now: int | None = None) -> dict[int, set[str]]:
    """Gate 14G：一次性读取全部用户的生效忽略标签（列表批量查询复用）。"""
    moment = db.now() if now is None else int(now)
    out: dict[int, set[str]] = {}
    try:
        rows = db.q(
            "SELECT user_id, tag_key FROM tag_dismissals WHERE expires_at > ?", (moment,),
        )
    except Exception:  # noqa: BLE001
        return out
    for row in rows:
        uid = int(row.get("user_id") or 0)
        key = str(row.get("tag_key") or "")
        if uid and key:
            out.setdefault(uid, set()).add(key)
    return out


def dismiss_rule_tag(user_id: int, key: str, *, now: int | None = None) -> bool:
    """Gate 14G：管理员删除一级规则标签 → 在当前触发窗口内持久忽略该标签。"""
    tag_key = str(key or "").strip()
    if tag_key not in TAG_META:
        return False
    moment = db.now() if now is None else int(now)
    expires = moment + TAG_WINDOW_SECONDS
    exists = db.q1("SELECT 1 AS x FROM tag_dismissals WHERE user_id = ? AND tag_key = ?",
                   (int(user_id), tag_key))
    if exists:
        db.ex("UPDATE tag_dismissals SET dismissed_at = ?, expires_at = ?"
              " WHERE user_id = ? AND tag_key = ?",
              (moment, expires, int(user_id), tag_key))
    else:
        db.ex("INSERT INTO tag_dismissals(user_id, tag_key, dismissed_at, expires_at)"
              " VALUES (?,?,?,?)", (int(user_id), tag_key, moment, expires))
    db.audit("user.tag_remove", actor_type="user", actor_id=0, target=str(int(user_id)),
             detail=f"rule:{tag_key}")
    return True


def remove_ai_tag(user_id: int, label: str) -> bool:
    """Gate 14G：管理员删除 AI 标签 → 从 ai_tags_json 中持久移除该标签。"""
    want = str(label or "").strip()
    if not want:
        return False
    cached = cached_ai(user_id)
    if not cached:
        return False
    tags = [str(t) for t in (cached.get("tags") or [])]
    if want not in tags:
        return False
    remaining = [t for t in tags if t != want]
    if not remaining:
        db.ex("UPDATE users SET ai_tags_json = '' WHERE id = ?", (int(user_id),))
    else:
        updated = dict(cached)
        updated.pop("cached", None)
        updated["tags"] = remaining
        db.ex("UPDATE users SET ai_tags_json = ? WHERE id = ?",
              (json.dumps(updated, ensure_ascii=False), int(user_id)))
    db.audit("user.tag_remove", actor_type="user", actor_id=0, target=str(int(user_id)),
             detail=f"ai:{want}")
    return True


def rule_tags(user_id: int, *, now: int | None = None,
              metrics: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """一级规则引擎：实时计算硬标签（0 成本，不落库；过滤管理员已删除且在忽略窗口内的标签）。"""
    m = metrics or gather_metrics(user_id, now=now)
    return rule_tags_from_metrics(m, dismissed=active_dismissals(user_id, now=now))


def rule_tags_from_metrics(m: dict[str, Any],
                           dismissed: set[str] | None = None) -> list[dict[str, Any]]:
    """基于已采集指标计算一级规则标签（列表批量查询复用；传入 dismissed 过滤已忽略标签）。"""
    tags: list[dict[str, Any]] = []
    skip = dismissed or set()

    def add(key: str, detail: str) -> None:
        if key in skip:
            return
        meta = TAG_META[key]
        tags.append({"key": key, "label": meta["label"], "level": meta["level"],
                     "source": "rule", "detail": detail})

    if int(m.get("total_down_bytes") or 0) >= HIGH_TRAFFIC_BYTES:
        gb = int(m["total_down_bytes"]) / (1024 ** 3)
        add("high_traffic", f"累计流量 {gb:.1f} GB，超过 {HIGH_TRAFFIC_BYTES // (1024 ** 3)} GB 阈值")
    if int(m.get("reconnect_24h") or 0) >= RECONNECT_24H_THRESHOLD:
        add("frequent_disconnect", f"近 24 小时隧道登录/重连 {m['reconnect_24h']} 次")
    if int(m.get("error_24h") or 0) >= ERROR_24H_THRESHOLD:
        add("continuous_error", f"近 24 小时任务异常/对账失败 {m['error_24h']} 次")
    if int(m.get("invitee_24h") or 0) >= FISSION_24H_THRESHOLD:
        add("fission_burst", f"近 24 小时新增直邀 {m['invitee_24h']} 人")
    return tags


def cached_ai(user_id: int, *, now: int | None = None) -> dict[str, Any] | None:
    """读取缓存的 AI 诊断结果；缺失/损坏返回 None。"""
    row = db.q1("SELECT ai_tags_json FROM users WHERE id = ?", (int(user_id),))
    raw = str((row or {}).get("ai_tags_json") or "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["cached"] = True
    return data


def _extract_json(text: str) -> dict[str, Any] | None:
    """从模型回复中稳健提取 JSON 对象（容忍 ```json 代码围栏与前后说明文字）。"""
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except (TypeError, ValueError):
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(cleaned[start:end + 1])
            if isinstance(data, dict):
                return data
        except (TypeError, ValueError):
            return None
    return None


def _normalize_tags(raw: Any) -> list[str]:
    items: list[str] = []
    if isinstance(raw, str):
        raw = re.split(r"[,，、;；\s]+", raw)
    if isinstance(raw, list | tuple):
        for item in raw:
            text = str(item or "").strip().strip("#")
            if text and len(text) <= 12 and text not in items:
                items.append(text)
    return items[:3]


def _normalize_advice(raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) > 160:
        text = text[:160]
    return text


def _build_prompt(metrics: dict[str, Any], rule: list[dict[str, Any]]) -> str:
    payload = {
        "在线时长_小时": round(int(metrics.get("total_online_seconds") or 0) / 3600, 1),
        "任务时长_小时": round(int(metrics.get("task_total_seconds") or 0) / 3600, 1),
        "累计流量_MB": round(int(metrics.get("total_down_bytes") or 0) / 1048576, 1),
        "近24h断连次数": int(metrics.get("reconnect_24h") or 0),
        "近24h异常次数": int(metrics.get("error_24h") or 0),
        "近24h直邀人数": int(metrics.get("invitee_24h") or 0),
        "累计直邀人数": int(metrics.get("invitee_total") or 0),
        "裂变深度": int(metrics.get("fission_depth") or 0),
        "账号天数": int(metrics.get("account_days") or 1),
        "规则命中": [t["label"] for t in rule],
    }
    return (
        "你是账号风控助手。根据以下脱敏使用参数判断该用户账号是否异常或健康：\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n请只返回 JSON：{\"tags\": [\"1~3个简短中文标签，每个不超过8字\"], "
          "\"advice\": \"一句话研判建议，不超过60字\"}。健康账号标签可用「运行稳定」「活跃正常」等。"
    )


def ai_diagnose(user_id: int, *, force: bool = False,
                now: int | None = None) -> dict[str, Any]:
    """二级 AI 研判：调用已配置的大模型生成 1~3 个标签 + 一句话建议并缓存落库。

    返回 {"ok": bool, "configured": bool, "cached": bool, ...}；
    未配置大模型返回 ok=False, configured=False，不抛异常。
    """
    uid = int(user_id)
    moment = db.now() if now is None else int(now)
    existing = cached_ai(uid, now=moment)
    if existing and not force:
        try:
            at = int(existing.get("at") or 0)
        except (TypeError, ValueError):
            at = 0
        if at > 0 and moment - at < AI_CACHE_TTL_SECONDS:
            existing["ok"] = True
            existing["configured"] = True
            return existing
    endpoint = system_settings.cloud_model_endpoint()
    if endpoint is None:
        return {
            "ok": False, "configured": False, "cached": False,
            "msg": "尚未配置大模型 API（管理员可在「系统设置 → 视觉模型 API」启用并填写 Base URL / API Key / Model）",
            "tags": [], "advice": "",
        }
    metrics = gather_metrics(uid, now=moment)
    rule = rule_tags(uid, now=moment, metrics=metrics)
    body = {
        "model": endpoint.get("model") or "",
        "messages": [
            {"role": "system", "content": "你是严谨的账号风控与运维研判助手，只输出 JSON。"},
            {"role": "user", "content": _build_prompt(metrics, rule)},
        ],
        "temperature": 0.2,
        "max_tokens": 200,
        "stream": False,
    }
    def _validate(resp: object) -> bool:
        if not isinstance(resp, dict):
            return False
        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices:
            return False
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        return isinstance(msg, dict) and bool(str(msg.get("content") or "").strip())

    def _log(text: str) -> None:
        try:
            db.audit("ai.fallback", actor_type="system", actor_id=uid, detail=text[:200])
        except Exception:  # noqa: BLE001 - 审计写入失败不影响调用
            pass

    try:
        data = cloud_vlm.complete(endpoint, body, validate=_validate, log=_log)
    except cloud_vlm.CloudVlmError as exc:
        return {"ok": False, "configured": True, "cached": False, "msg": f"AI 诊断失败：{exc}",
                "tags": [], "advice": ""}
    except Exception as exc:  # noqa: BLE001 - 未知异常同样转可读消息
        return {"ok": False, "configured": True, "cached": False,
                "msg": f"AI 诊断失败：{type(exc).__name__}", "tags": [], "advice": ""}
    choices = data.get("choices") if isinstance(data, dict) else None
    content = ""
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(message, dict):
            content = str(message.get("content") or "")
    parsed = _extract_json(content) or {}
    tags = _normalize_tags(parsed.get("tags") if parsed else content)
    advice = _normalize_advice(parsed.get("advice") if parsed else "")
    if not tags:
        tags = ["运行稳定"]
    result = {
        "ok": True,
        "configured": True,
        "cached": False,
        "tags": tags,
        "advice": advice or "暂无进一步建议",
        "model": str(data.get("model") or endpoint.get("model") or "") if isinstance(data, dict) else "",
        "at": moment,
        "metrics": {
            "total_online_seconds": int(metrics.get("total_online_seconds") or 0),
            "total_down_bytes": int(metrics.get("total_down_bytes") or 0),
            "reconnect_24h": int(metrics.get("reconnect_24h") or 0),
            "error_24h": int(metrics.get("error_24h") or 0),
            "fission_depth": int(metrics.get("fission_depth") or 0),
        },
    }
    db.ex("UPDATE users SET ai_tags_json = ? WHERE id = ?",
          (json.dumps(result, ensure_ascii=False), uid))
    db.audit("user.ai_diagnose", actor_type="user", actor_id=0, target=str(uid),
             detail=f"tags={','.join(tags)}")
    return result


def reset_cache(user_id: int) -> None:
    db.ex("UPDATE users SET ai_tags_json = '' WHERE id = ?", (int(user_id),))


def now_ts() -> int:
    return int(time.time())
