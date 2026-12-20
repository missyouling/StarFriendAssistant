"""管理命令行：邀请码与账号。

用法
----
    python -m sfa_web.admin invite --count 5 --days 7
    python -m sfa_web.admin invites
    python -m sfa_web.admin revoke ABCD-EFGH-IJKL
    python -m sfa_web.admin users
    python -m sfa_web.admin grant-admin someone@example.com
"""
from __future__ import annotations

import argparse
import secrets
import sys

from . import config, db

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉 I/O/0/1，避免手抄歧义


def invite_status(row: dict, now: int | None = None) -> tuple[str, str]:
    """邀请码状态：active 可用 / used 已用完 / expired 已过期 / revoked 已撤销。"""
    moment = db.now() if now is None else int(now)
    if int(row.get("revoked_at") or 0) > 0:
        return "revoked", "已撤销"
    expires_at = int(row.get("expires_at") or 0)
    if expires_at > 0 and expires_at < moment:
        return "expired", "已过期"
    if int(row.get("used_count") or 0) >= int(row.get("max_uses") or 1):
        return "used", "已用完"
    return "active", "可用"


def invite_dict(row: dict, now: int | None = None) -> dict:
    status, label = invite_status(row, now)
    out = dict(row)
    out["status"] = status
    out["status_label"] = label
    out["permanent"] = int(row.get("expires_at") or 0) == 0
    out.setdefault("owner_user_id", 0)
    out.setdefault("used_by_user_id", 0)
    out.setdefault("used_at", 0)
    out.setdefault("source", "admin")
    return out


def personal_invite(user_id: int) -> dict:
    """Gate 10C：每人 1 枚一次性专属邀请码；不存在时懒签发（幂等）。"""
    uid = int(user_id)
    row = db.q1("SELECT * FROM invite_codes WHERE owner_user_id = ? AND source = 'user_personal'"
                " ORDER BY id ASC LIMIT 1", (uid,))
    if row is None:
        stamp = db.now()
        code = _new_code()
        with db.tx() as conn:
            # 事务内二次确认，避免并发首次访问重复签发
            existing = conn.execute(
                "SELECT * FROM invite_codes WHERE owner_user_id = ? AND source = 'user_personal'"
                " ORDER BY id ASC LIMIT 1", (uid,)).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO invite_codes(code, max_uses, used_count, expires_at,"
                    " created_by, note, created_at, owner_user_id, source)"
                    " VALUES (?,1,0,0,?,?,?,?,?)",
                    (code, uid, "专属邀请码", stamp, uid, "user_personal"),
                )
                row = conn.execute(
                    "SELECT * FROM invite_codes WHERE code = ?", (code,)).fetchone()
            else:
                row = existing
    data = dict(row)
    used_by = int(data.get("used_by_user_id") or 0)
    used_email = ""
    if used_by:
        user = db.q1("SELECT email FROM users WHERE id = ?", (used_by,))
        used_email = str((user or {}).get("email") or "")
    data["used_by_email"] = used_email
    data["status"] = "used" if int(data.get("used_count") or 0) >= int(data.get("max_uses") or 1) else "active"
    data["status_label"] = ("已由 " + used_email + " 使用") if data["status"] == "used" else "未使用"
    data["code"] = str(data.get("code") or "")
    return data


def _new_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def create_invites(*, count: int = 1, max_uses: int = 1, days: int = 7,
                   note: str = "", created_by: int | None = None) -> list[dict]:
    """生成 invite_codes 记录；days=0 表示永久有效。"""
    count = max(1, min(20, int(count)))
    max_uses = max(1, min(1000, int(max_uses)))
    days = max(0, min(3650, int(days)))
    stamp = db.now()
    expires_at = stamp + days * 86400 if days > 0 else 0
    created: list[dict] = []
    with db.tx() as conn:
        for _ in range(count):
            code = _new_code()
            invite_id = conn.execute(
                "INSERT INTO invite_codes(code, max_uses, expires_at, created_by, note,"
                " created_at, source) VALUES (?,?,?,?,?,?,?)",
                (code, max_uses, expires_at, int(created_by or 0), note[:120], stamp, "admin"),
            ).lastrowid
            created.append({
                "id": int(invite_id), "code": code, "max_uses": max_uses, "used_count": 0,
                "expires_at": expires_at, "created_by": int(created_by or 0),
                "note": note[:120], "revoked_at": 0, "created_at": stamp,
                "owner_user_id": 0, "used_by_user_id": 0, "used_at": 0, "source": "admin",
            })
    now = db.now()
    return [invite_dict(item, now) for item in created]


def list_invites(limit: int = 100, *, status: str = "", source: str = "") -> list[dict]:
    rows = db.q("SELECT * FROM invite_codes ORDER BY id DESC LIMIT ?", (max(1, min(500, limit)),))
    now = db.now()
    items = [invite_dict(dict(row), now) for row in rows]
    if source:
        items = [it for it in items if str(it.get("source") or "admin") == source]
    if status:
        items = [it for it in items if it["status"] == status]
    return items


def invite_summary() -> dict:
    """邀请码汇总：总计 / 可用 / 已转化（已用）。"""
    rows = db.q("SELECT * FROM invite_codes")
    now = db.now()
    items = [invite_dict(dict(row), now) for row in rows]
    active = sum(1 for it in items if it["status"] == "active")
    used = sum(1 for it in items if it["status"] == "used")
    return {"total": len(items), "active": active, "used": used}


def invite_tree(limit: int = 200) -> list[dict]:
    """人员裂变树：邀请人 → 被邀请人（注册日期 · 当前通道）。

    只统计通过邀请码注册产生的真实上下级；按邀请时间倒序取最近 limit 条。
    """
    rows = db.q(
        "SELECT i.id, i.code, i.owner_user_id, i.used_by_user_id, i.used_at, i.source,"
        " i.used_count, i.max_uses, i.revoked_at, i.expires_at,"
        " o.email AS owner_email, o.active_channel AS owner_channel,"
        " u.email AS used_email, u.created_at AS used_created_at,"
        " u.active_channel AS used_channel"
        " FROM invite_codes i"
        " LEFT JOIN users o ON o.id = i.owner_user_id"
        " LEFT JOIN users u ON u.id = i.used_by_user_id"
        " WHERE i.used_by_user_id > 0 OR i.owner_user_id > 0"
        " ORDER BY COALESCE(NULLIF(i.used_at, 0), i.created_at) DESC LIMIT ?",
        (max(1, min(500, limit)),),
    )
    # 同一邀请人合并成一条根节点，下面挂多个被邀请人
    roots: dict[str, dict] = {}
    for row in rows:
        owner_id = int(row.get("owner_user_id") or 0)
        used_id = int(row.get("used_by_user_id") or 0)
        if not used_id:
            continue
        root_key = f"u{owner_id}" if owner_id else "admin"
        root = roots.setdefault(root_key, {
            "owner_id": owner_id,
            "owner_email": str(row.get("owner_email") or ("管理员" if not owner_id else f"用户#{owner_id}")),
            "owner_channel": str(row.get("owner_channel") or ""),
            "invitee_count": 0,
            "invitees": [],
        })
        root["invitees"].append({
            "user_id": used_id,
            "email": str(row.get("used_email") or f"用户#{used_id}"),
            "registered_at": int(row.get("used_created_at") or 0),
            "used_at": int(row.get("used_at") or 0),
            "channel": str(row.get("used_channel") or ""),
            "code": str(row.get("code") or ""),
            "source": str(row.get("source") or "admin"),
        })
        root["invitee_count"] += 1
    return list(roots.values())


def revoke_invite(code: str) -> bool:
    row = db.q1("SELECT id, revoked_at FROM invite_codes WHERE code = ?", (code,))
    if not row:
        return False
    if not row["revoked_at"]:
        db.ex("UPDATE invite_codes SET revoked_at = ? WHERE id = ?", (db.now(), row["id"]))
    return True


def delete_invite(code: str) -> tuple[bool, str]:
    """Gate 12C：单条删除邀请码。

    只允许删除「已过期 / 已撤销 / 已用完」的记录；可用（active）邀请码必须先撤销再删除，
    避免管理员误删仍在流通的可用码。返回 (是否删除, 原因/状态)。
    """
    row = db.q1("SELECT * FROM invite_codes WHERE code = ?", (code,))
    if not row:
        return False, "not_found"
    status, _label = invite_status(dict(row))
    if status == "active":
        return False, "active"
    invite_id = int(row["id"])
    with db.tx() as conn:
        conn.execute("DELETE FROM invite_uses WHERE invite_id = ?", (invite_id,))
        conn.execute("DELETE FROM invite_codes WHERE id = ?", (invite_id,))
    return True, status


def purge_invites() -> dict:
    """Gate 12C：一键清除已过期 / 已撤销 / 已用完的邀请码，返回各类删除数量。"""
    rows = db.q("SELECT * FROM invite_codes")
    now = db.now()
    removable = [dict(row) for row in rows if invite_status(dict(row), now)[0] != "active"]
    if not removable:
        return {"deleted": 0, "expired": 0, "revoked": 0, "used": 0}
    counts = {"expired": 0, "revoked": 0, "used": 0}
    ids: list[int] = []
    for item in removable:
        status, _label = invite_status(item, now)
        counts[status] = counts.get(status, 0) + 1
        ids.append(int(item["id"]))
    with db.tx() as conn:
        for invite_id in ids:
            conn.execute("DELETE FROM invite_uses WHERE invite_id = ?", (invite_id,))
            conn.execute("DELETE FROM invite_codes WHERE id = ?", (invite_id,))
    return {"deleted": len(ids), **counts}


def new_invite(*, max_uses: int = 1, days: int = 7, note: str = "", created_by: int | None = None) -> str:
    return create_invites(count=1, max_uses=max_uses, days=days, note=note,
                          created_by=created_by)[0]["code"]


def _cmd_invite(args: argparse.Namespace) -> int:
    for _ in range(max(1, args.count)):
        print(new_invite(max_uses=args.uses, days=args.days, note=args.note))
    return 0


def _cmd_invites(args: argparse.Namespace) -> int:
    rows = list_invites(args.limit)
    if not rows:
        print("（没有邀请码）")
        return 0
    for row in rows:
        expiry = "永久" if row["permanent"] else str(row["expires_at"])
        print(f"{row['code']}  {row['used_count']}/{row['max_uses']}  "
              f"{row['status_label']}  到期 {expiry}  {row['note']}")
    return 0


def _cmd_revoke(args: argparse.Namespace) -> int:
    if not revoke_invite(args.code):
        print("邀请码不存在", file=sys.stderr)
        return 1
    print(f"已吊销 {args.code}")
    return 0


def _cmd_users(args: argparse.Namespace) -> int:
    rows = db.q("SELECT id, email, role, status, created_at FROM users ORDER BY id")
    if not rows:
        print("（没有用户）")
        return 0
    for row in rows:
        print(f"{row['id']:>4}  {row['email']:<40} {row['role']:<6} {row['status']}")
    return 0


def _cmd_ticket(args: argparse.Namespace) -> int:
    """给联调/验收用：直接签发一张绑定票据（等价于页面上那张二维码）。"""
    from . import tunnel

    row = db.q1("SELECT id FROM users WHERE email = ?", (args.email.lower(),))
    if not row:
        print("用户不存在", file=sys.stderr)
        return 1
    ticket = tunnel.issue_ticket(int(row["id"]))
    print(ticket["payload"])
    print(f"# 有效期至 {ticket['expires_at']}（{ticket['ttl']} 秒）", file=sys.stderr)
    return 0


def _cmd_grant_admin(args: argparse.Namespace) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (args.email.lower(),))
    if not row:
        print("用户不存在", file=sys.stderr)
        return 1
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))
    print(f"{args.email} 已设为管理员")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sfa_web.admin", description="sfa-web 管理命令")
    sub = parser.add_subparsers(dest="command", required=True)

    p_invite = sub.add_parser("invite", help="生成邀请码")
    p_invite.add_argument("--count", type=int, default=1)
    p_invite.add_argument("--uses", type=int, default=1, help="可注册次数，默认 1（一人一码）")
    p_invite.add_argument("--days", type=int, default=7, help="有效期天数")
    p_invite.add_argument("--note", default="")
    p_invite.set_defaults(func=_cmd_invite)

    p_list = sub.add_parser("invites", help="查看邀请码")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.set_defaults(func=_cmd_invites)

    p_revoke = sub.add_parser("revoke", help="吊销邀请码")
    p_revoke.add_argument("code")
    p_revoke.set_defaults(func=_cmd_revoke)

    p_users = sub.add_parser("users", help="查看用户")
    p_users.set_defaults(func=_cmd_users)

    p_admin = sub.add_parser("grant-admin", help="把某个邮箱设为管理员")
    p_admin.add_argument("email")
    p_admin.set_defaults(func=_cmd_grant_admin)

    p_ticket = sub.add_parser("ticket", help="为某个用户签发绑定票据（联调/验收用）")
    p_ticket.add_argument("--email", required=True)
    p_ticket.set_defaults(func=_cmd_ticket)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config.get()
    db.init()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())