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

# 每条都是「谁、发生了什么、下一步」，不用营销腔，也别像系统告警。
# 同一个事件准备几套说法，按 5 分钟一档轮换，长期挂机不会每天收到同一句话。
COPY = {
    "sow": [
        ("🌱 种子入土", "刚把{crop}种下，{minutes}分钟后回来看一眼。"),
        ("🌱 这轮种好了", "{crop}已经下地，预计{minutes}分钟后成熟。"),
        ("🌱 播种完成", "{crop}种好啦，{minutes}分钟后见。"),
    ],
    "harvest": [
        ("🧺 收菜时间", "这一轮收了{count}个作物，仓库又鼓了一点。下一轮{minutes}分钟后。"),
        ("🧺 丰收啦", "收到{count}个作物，{minutes}分钟后继续。"),
        ("🧺 篮子满了", "刚收走{count}个作物，下一轮{minutes}分钟后。"),
    ],
    "blocked": [
        ("🙋 需要你搭把手", "花园这边卡住了。{reason}"),
        ("🙋 卡在一半", "这轮没种下去。{reason}处理好后点一次开始。"),
    ],
    "disconnect": [
        ("📴 手机暂时联系不上", "{reason}\n\n网络恢复后会自动接着跑，不用管。"),
        ("📴 连接断了", "和手机断开：{reason}\n\n会自己重连，连续失败才会停。"),
    ],
    "paused": [
        ("⏸ 先歇一会儿", "连续重连{minutes}分钟没成功，任务停了。手机恢复后在页面上点开始。"),
        ("⏸ 任务暂停", "手机一直没回来，先停在这里。恢复后点「开始种植」继续。"),
    ],
}


def compose(event: str, title: str = "", text: str = "", **fields) -> tuple[str, str]:
    """按事件挑一条现成文案；字段缺失或没有模板时保留调用方给的标题和正文。"""
    variants = COPY.get(fields.pop("kind", "") or event) or []
    if not variants:
        return title, text
    head, body = variants[int(time.time() // 300) % len(variants)]
    values = dict(fields)
    values.setdefault("title", title)
    values.setdefault("text", text)
    try:
        return head.format(**values), body.format(**values)
    except (KeyError, IndexError):
        return title, text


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