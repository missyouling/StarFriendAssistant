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


def new_invite(*, max_uses: int = 1, days: int = 7, note: str = "", created_by: int | None = None) -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(12))
    code = f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"
    db.ex(
        "INSERT INTO invites(code, max_uses, expires_at, created_by, note, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (code, max(1, max_uses), db.now() + days * 86400, created_by, note[:120], db.now()),
    )
    return code


def _cmd_invite(args: argparse.Namespace) -> int:
    for _ in range(max(1, args.count)):
        print(new_invite(max_uses=args.uses, days=args.days, note=args.note))
    return 0


def _cmd_invites(args: argparse.Namespace) -> int:
    rows = db.q("SELECT * FROM invites ORDER BY id DESC LIMIT ?", (args.limit,))
    if not rows:
        print("（没有邀请码）")
        return 0
    for row in rows:
        if row["revoked_at"]:
            state = "已吊销"
        elif db.now() > row["expires_at"]:
            state = "已过期"
        elif row["used_count"] >= row["max_uses"]:
            state = "已用完"
        else:
            state = "可用"
        print(f"{row['code']}  {row['used_count']}/{row['max_uses']}  "
              f"{state}  到期戳 {row['expires_at']}  {row['note']}")
    return 0


def _cmd_revoke(args: argparse.Namespace) -> int:
    row = db.q1("SELECT id FROM invites WHERE code = ?", (args.code,))
    if not row:
        print("邀请码不存在", file=sys.stderr)
        return 1
    db.ex("UPDATE invites SET revoked_at = ? WHERE id = ?", (db.now(), row["id"]))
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