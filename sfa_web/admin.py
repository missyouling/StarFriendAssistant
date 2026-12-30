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

from . import channels, config, db, security

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉 I/O/0/1，避免手抄歧义
# Gate 22A-fix5：开放注册免邀请码的归属标记行（复用 invite_codes 表达上下级，不新增表/列）
OPEN_REGISTRATION_SOURCE = "open_registration"


def initial_admin_id() -> int:
    """Gate 22A-fix5：初始管理员 ID（is_initial_admin=1 的最早账号，回退最早 admin）。"""
    row = db.q1("SELECT id FROM users WHERE role = 'admin' AND is_initial_admin = 1"
                " ORDER BY id ASC LIMIT 1")
    if not row:
        row = db.q1("SELECT id FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1")
    return int(row["id"]) if row else 0


def bind_open_registration(conn, user_id: int, stamp: int) -> int:
    """Gate 22A-fix5：开放注册用户自动归属「初始管理员」下级（裂变树/下游统计数据源）。

    写入一条 source='open_registration' 的已核销 invite_codes 归属标记行：
    owner_user_id=初始管理员、used_by_user_id=新用户；该行不出现在邀请码管理列表/汇总，
    也不可被撤销/删除/清除，仅用于表达上下级关系。返回标记行 id（无初始管理员返回 0）。
    """
    admin_id = initial_admin_id()
    if admin_id <= 0:
        return 0
    code = f"OPN-{int(user_id):06d}-{int(stamp) % 1000000:06d}"
    cursor = conn.execute(
        "INSERT INTO invite_codes(code, max_uses, used_count, expires_at, note, created_by,"
        " revoked_at, owner_user_id, used_by_user_id, used_at, source, allowed_channel,"
        " created_at) VALUES (?, 1, 1, 0, ?, ?, 0, ?, ?, ?, ?, 'frp', ?)",
        (code, "开放注册自动归属初始管理员", admin_id, admin_id, int(user_id),
         int(stamp), OPEN_REGISTRATION_SOURCE, int(stamp)),
    )
    invite_id = int(cursor.lastrowid or 0)
    if invite_id:
        conn.execute("INSERT INTO invite_uses(invite_id, user_id, created_at) VALUES (?,?,?)",
                     (invite_id, int(user_id), int(stamp)))
    return invite_id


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
    # Gate 13B：邀请码指定通道徽章（星空助手 / FRP助手 / 通用）
    allowed = str(out.get("allowed_channel") or "any").strip().lower()
    if allowed not in channels.ALLOWED_CHANNELS:
        allowed = "any"
    out["allowed_channel"] = allowed
    out["allowed_channel_label"] = channels.ALLOWED_LABELS[allowed]
    return out


def personal_invite(user_id: int) -> dict:
    """Gate 10C：每人 1 枚一次性专属邀请码；不存在时懒签发（幂等）。

    Gate 13B：普通用户的专属邀请码强制锁定为 `allowed_channel = 'frp'`（仅限 FRP 通道）。
    """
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
                    " created_by, note, created_at, owner_user_id, source, allowed_channel)"
                    " VALUES (?,1,0,0,?,?,?,?,?,?)",
                    (code, uid, "专属邀请码", stamp, uid, "user_personal", "frp"),
                )
                row = conn.execute(
                    "SELECT * FROM invite_codes WHERE code = ?", (code,)).fetchone()
            else:
                row = existing
    # 历史存量专属码也统一锁定为 frp
    if row is not None and str(row["allowed_channel"] or "any") != "frp":
        db.ex("UPDATE invite_codes SET allowed_channel = 'frp' WHERE id = ?", (int(row["id"]),))
        row = db.q1("SELECT * FROM invite_codes WHERE id = ?", (int(row["id"]),))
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
                   note: str = "", created_by: int | None = None,
                   allowed_channel: str = "any") -> list[dict]:
    """生成 invite_codes 记录；days=0 表示永久有效。

    Gate 13B：allowed_channel 取值 app / frp / any（默认 any）。
    """
    count = max(1, min(20, int(count)))
    max_uses = max(1, min(1000, int(max_uses)))
    days = max(0, min(3650, int(days)))
    allowed = str(allowed_channel or "any").strip().lower()
    if allowed not in channels.ALLOWED_CHANNELS:
        allowed = "any"
    stamp = db.now()
    expires_at = stamp + days * 86400 if days > 0 else 0
    created: list[dict] = []
    with db.tx() as conn:
        for _ in range(count):
            code = _new_code()
            invite_id = conn.execute(
                "INSERT INTO invite_codes(code, max_uses, expires_at, created_by, note,"
                " created_at, source, allowed_channel) VALUES (?,?,?,?,?,?,?,?)",
                (code, max_uses, expires_at, int(created_by or 0), note[:120], stamp, "admin",
                 allowed),
            ).lastrowid
            created.append({
                "id": int(invite_id), "code": code, "max_uses": max_uses, "used_count": 0,
                "expires_at": expires_at, "created_by": int(created_by or 0),
                "note": note[:120], "revoked_at": 0, "created_at": stamp,
                "owner_user_id": 0, "used_by_user_id": 0, "used_at": 0, "source": "admin",
                "allowed_channel": allowed,
            })
    now = db.now()
    return [invite_dict(item, now) for item in created]


def list_invites(limit: int = 100, *, status: str = "", source: str = "") -> list[dict]:
    # Gate 22A-fix5：开放注册归属标记行不是可分发邀请码，不出现在邀请码管理列表
    rows = db.q(
        "SELECT * FROM invite_codes WHERE source != ? ORDER BY id DESC LIMIT ?",
        (OPEN_REGISTRATION_SOURCE, max(1, min(500, limit))))
    now = db.now()
    items = [invite_dict(dict(row), now) for row in rows]
    if source:
        items = [it for it in items if str(it.get("source") or "admin") == source]
    if status:
        items = [it for it in items if it["status"] == status]
    return items


def invite_summary() -> dict:
    """邀请码汇总：总计 / 可用 / 已用 / 已过期 / 已撤销（Gate 14D 增加 KPI 卡所需分项）。"""
    # Gate 22A-fix5：排除开放注册归属标记行，避免汇总被注册人数污染
    rows = db.q("SELECT * FROM invite_codes WHERE source != ?", (OPEN_REGISTRATION_SOURCE,))
    now = db.now()
    items = [invite_dict(dict(row), now) for row in rows]
    active = sum(1 for it in items if it["status"] == "active")
    used = sum(1 for it in items if it["status"] == "used")
    expired = sum(1 for it in items if it["status"] == "expired")
    revoked = sum(1 for it in items if it["status"] == "revoked")
    return {"total": len(items), "active": active, "used": used,
            "expired": expired, "revoked": revoked, "inactive": expired + revoked}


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
    def _badge(channel: str) -> dict[str, str]:
        return channels.client_badge(channel)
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
        child_channel = str(row.get("used_channel") or "")
        badge = _badge(child_channel)
        root["invitees"].append({
            "user_id": used_id,
            "email": str(row.get("used_email") or f"用户#{used_id}"),
            "registered_at": int(row.get("used_created_at") or 0),
            "used_at": int(row.get("used_at") or 0),
            "channel": child_channel,
            # Gate 13B：客户端徽章（星空助手 蓝 / FRP助手 绿 / 未绑定 灰）
            "client_label": badge["label"],
            "client_kind": badge["kind"],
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
    if not row or str(row.get("source") or "") == OPEN_REGISTRATION_SOURCE:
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
    rows = db.q("SELECT * FROM invite_codes WHERE source != ?", (OPEN_REGISTRATION_SOURCE,))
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


# ---------------------------------------------------------------- Gate 13B：管理员账号与密码

def set_password(user_id: int, password: str) -> None:
    """设置/重置用户密码（PBKDF2-SHA256 加盐哈希落库，绝不留明文）。"""
    db.ex("UPDATE users SET password_hash = ? WHERE id = ?",
          (security.hash_password(password), int(user_id)))


def verify_user_password(user: dict | None, password: str) -> bool:
    if not user:
        return False
    stored = str(user.get("password_hash") or "")
    if not stored:
        return False
    return security.verify_password(stored, password)


def change_password(user_id: int, old_password: str, new_password: str) -> None:
    """管理员修改密码：校验旧密码 + 新密码强度。失败抛 ValueError。

    若账号尚未设置过密码（例如历史管理员），允许旧密码留空直接设置初始密码。
    """
    row = db.q1("SELECT * FROM users WHERE id = ?", (int(user_id),))
    if not row:
        raise ValueError("账号不存在")
    has_password = bool(str(row.get("password_hash") or ""))
    if has_password and not verify_user_password(row, old_password):
        raise ValueError("当前密码不正确")
    ok, reason = security.password_strong(new_password)
    if not ok:
        raise ValueError(reason)
    set_password(user_id, new_password)


def reset_password_by_code(email: str, code: str, new_password: str) -> int:
    """管理员「忘记密码」：验证 6 位重置码后设置新密码；返回 user_id。失败抛 ValueError。"""
    from . import codes

    normalized = security.normalize_email(email)
    row = db.q1("SELECT * FROM users WHERE email = ?", (normalized,))
    # 不泄露账号存在性：非管理员/不存在统一报「验证码不正确或已失效」
    if not row or str(row.get("role") or "") != "admin":
        raise ValueError("验证码不正确或已失效")
    codes.verify(normalized, "admin_reset", code)
    ok, reason = security.password_strong(new_password)
    if not ok:
        raise ValueError(reason)
    set_password(int(row["id"]), new_password)
    return int(row["id"])


def is_initial_admin(user: dict | None) -> bool:
    """Gate 16C：是否初始管理员（role=admin 且 is_initial_admin=1）。"""
    if not user:
        return False
    return (str(user.get("role") or "") == "admin"
            and int(user.get("is_initial_admin") or 0) == 1)


def grant_admin(user_id: int, *, actor_id: int = 0) -> dict:
    """Gate 16C：管理员授权其他正常用户成为管理员（拥有全部管理员权限）。"""
    from . import moderation

    uid = int(user_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        raise ValueError("用户不存在")
    if str(row.get("status") or "") != "active":
        raise ValueError("仅可授权正常状态用户为管理员")
    if moderation.is_banned(row):
        raise ValueError("被封禁账号不可授权为管理员")
    if str(row.get("role") or "") == "admin":
        return {"user": dict(row), "changed": False, "msg": "该用户已是管理员"}
    db.ex(
        "UPDATE users SET role = 'admin', allowed_channel = 'any', is_initial_admin = 0"
        " WHERE id = ?", (uid,),
    )
    db.audit("user.grant_admin", actor_type="user", actor_id=int(actor_id or 0),
             target=str(uid), detail="role=admin")
    updated = db.q1("SELECT * FROM users WHERE id = ?", (uid,)) or row
    return {"user": dict(updated), "changed": True, "msg": "已授权为管理员"}


def revoke_admin(user_id: int, *, actor_id: int = 0) -> dict:
    """Gate 16C：仅初始管理员可撤销已授权管理员的管理员身份。"""
    uid = int(user_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        raise ValueError("用户不存在")
    if str(row.get("role") or "") != "admin":
        raise ValueError("该用户不是管理员")
    if int(row.get("is_initial_admin") or 0) == 1:
        raise PermissionError("初始管理员不可被降级或撤销管理员身份")
    actor = db.q1("SELECT * FROM users WHERE id = ?", (int(actor_id or 0),))
    if not is_initial_admin(actor):
        raise PermissionError("仅初始管理员可撤销其他管理员的管理员身份")
    db.ex(
        "UPDATE users SET role = 'user', is_initial_admin = 0, allowed_channel = 'any'"
        " WHERE id = ?", (uid,),
    )
    db.audit("user.revoke_admin", actor_type="user", actor_id=int(actor_id or 0),
             target=str(uid), detail="role=user")
    updated = db.q1("SELECT * FROM users WHERE id = ?", (uid,)) or row
    return {"user": dict(updated), "changed": True, "msg": "已撤销管理员身份"}


def ensure_default_admin() -> bool:
    """Gate 13B / 16C：启动初始化仅以数据库 role / is_initial_admin 为准。

    - 数据库已有管理员（role=admin）时**绝不按 .env 的 ADMIN_EMAIL 覆盖或重置**，
      管理员换绑邮箱后身份完整保留；
    - 仅当数据库完全没有管理员时，才用 .env 的 ADMIN_EMAIL / ADMIN_PASSWORD 引导
      创建初始管理员（is_initial_admin=1）。
    返回是否新建/初始化了管理员。
    """
    cfg = config.get()
    existing_admin = db.q1("SELECT * FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1")
    if existing_admin:
        if not db.q1("SELECT 1 FROM users WHERE role = 'admin' AND is_initial_admin = 1 LIMIT 1"):
            db.ex("UPDATE users SET is_initial_admin = 1 WHERE id = ?", (existing_admin["id"],))
        return False
    email = security.normalize_email(cfg.admin_email)
    password = str(cfg.admin_password or "")
    if not email or not password:
        return False
    existing = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    stamp = db.now()
    from . import nicknames

    if existing:
        db.ex(
            "UPDATE users SET role = 'admin', is_initial_admin = 1, allowed_channel = 'any',"
            " password_hash = ?, nickname = ? WHERE id = ?",
            (security.hash_password(password), nicknames.ADMIN_NICKNAME, existing["id"]),
        )
        return True
    db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel,"
        " password_hash, nickname, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (email, "admin", 1, "active", cfg.disclaimer_version, stamp, stamp, "", "any",
         security.hash_password(password), nicknames.ADMIN_NICKNAME, stamp),
    )
    return True


def new_invite(*, max_uses: int = 1, days: int = 7, note: str = "", created_by: int | None = None,
               allowed_channel: str = "any") -> str:
    return create_invites(count=1, max_uses=max_uses, days=days, note=note,
                          created_by=created_by, allowed_channel=allowed_channel)[0]["code"]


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
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any', is_initial_admin = 0"
          " WHERE id = ?", (row["id"],))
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