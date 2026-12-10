"""外部通知渠道：飞书 / 钉钉 / 企业微信 / ntfy / 通用 webhook。

手机端 WOL 应用要常驻才能收本地 TCP 桥的推送，实测被系统冻结后
连接能建立却不回包，所以对外通知改走这些成熟通道，WOL 只作可选。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request

TIMEOUT = 8
UA = "StarFriendAssistant/1.0"

KINDS = {
    "email": "邮件",
}

EVENTS = {
    "blocked": "种植受阻",
    "disconnect": "连接异常",
    "paused": "任务暂停",
    "harvest": "收获提醒",
}


def _post(url, payload=None, raw=None, headers=None):
    data = raw if raw is not None else json.dumps(payload or {}, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("User-Agent", UA)
    if raw is None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.status, resp.read(4000).decode("utf-8", "replace")


def _verdict(resp, code_keys, msg_keys):
    try:
        data = json.loads(resp or "{}")
    except ValueError:
        return True, (resp or "")[:120]
    code = None
    for key in code_keys:
        if key in data:
            code = data[key]
            break
    msg = ""
    for key in msg_keys:
        if key in data:
            msg = str(data[key])
            break
    return code in (0, "0"), (msg or json.dumps(data, ensure_ascii=False))[:160]


def _signed_dingtalk(url, secret):
    if not secret:
        return url
    ts = str(int(time.time() * 1000))
    digest = hmac.new(secret.encode(), (ts + "\n" + secret).encode(), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    sep = "&" if "?" in url else "?"
    return url + sep + "timestamp=" + ts + "&sign=" + sign


def send(channel, title, text=""):
    """发一条消息，返回 (ok, 说明)，不抛异常。"""
    kind = (channel.get("kind") or "email").strip().lower()
    url = (channel.get("endpoint") or "").strip()
    secret = (channel.get("secret") or "").strip()
    body = (title + "\n" + text).strip() if text else title
    if not url:
        return False, "未填收件邮箱"
    try:
        if kind == "email":
            from . import mailer

            return mailer.send(url, title, text or title)
        if kind == "feishu":
            _, resp = _post(url, {"msg_type": "text", "content": {"text": body}})
            return _verdict(resp, ("code", "StatusCode"), ("msg", "StatusMessage"))
        if kind == "dingtalk":
            _, resp = _post(_signed_dingtalk(url, secret), {"msgtype": "text", "text": {"content": body}})
            return _verdict(resp, ("errcode",), ("errmsg",))
        if kind == "wecom":
            _, resp = _post(url, {"msgtype": "text", "text": {"content": body}})
            return _verdict(resp, ("errcode",), ("errmsg",))
        if kind == "ntfy":
            _post(url, raw=body.encode("utf-8"))
            return True, "已提交"
        _post(url, {"source": "星友助手", "title": title, "text": text})
        return True, "已提交"
    except Exception as exc:
        return False, (type(exc).__name__ + ": " + str(exc))[:180]


def mask(url):
    url = (url or "").strip()
    if "@" in url:
        # 收件邮箱是用户自己的，原样显示才方便核对
        return url
    if len(url) <= 24:
        return url
    return url[:18] + "…" + url[-6:]


def emit(user_id, event, title, text=""):
    """按事件把消息发到该用户所有启用的渠道，返回逐条结果。"""
    from . import db

    rows = db.q("SELECT * FROM notify_channels WHERE user_id=? AND enabled=1 ORDER BY id", (user_id,))
    results = []
    for row in rows:
        try:
            events = json.loads(row.get("events") or "[]")
        except ValueError:
            events = []
        if events and event not in events:
            continue
        ok, msg = send(row, title, text)
        try:
            db.ex("UPDATE notify_channels SET last_at=?, last_ok=?, last_msg=? WHERE id=?",
                  (db.now(), 1 if ok else 0, msg[:180], row["id"]))
        except Exception:
            pass
        results.append({"id": row["id"], "kind": row["kind"], "ok": ok, "msg": msg})
    return results