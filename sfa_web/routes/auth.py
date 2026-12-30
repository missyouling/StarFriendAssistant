"""注册、登录、免责声明。

账号模型：无密码。**邮箱持有即身份**，注册必须同时具备「邮箱验证码」与「有效邀请码」。
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import admin, codes, config, db, moderation, nicknames, security, system_settings, tunnel, ui
from . import deps

router = APIRouter()

ADMIN_LOGIN_HINT = "管理员账号请通过 /admin 入口登录"


def _field(form, key: str) -> str:
    value = form.get(key)
    return str(value).strip() if value is not None else ""


def _landing(user: dict | None) -> str:
    return "/app" if user else "/"


@router.get("/")
async def index(request: Request):
    """Gate 13B：未登录访问根路径统一 302 跳转到 /login；已登录用户直接进 /app。"""
    user = deps.current_user(request)
    if user:
        return RedirectResponse("/app", status_code=303)
    return RedirectResponse("/login", status_code=302)


@router.get("/login")
async def login_page(request: Request):
    """Gate 10F：/login 直接渲染深空登录页（200），不再 303 回 /，地址栏与页面一致。

    Gate 11B：登录与注册共用同一套深空外壳，页面内同时含两个表单面板（同页无刷新切换），
    因此需要同时传入注册策略，保证注册面板字段可见性与注册页一致。
    """
    user = deps.current_user(request)
    if user:
        return RedirectResponse("/app", status_code=303)
    policy = system_settings.registration_policy()
    return ui.render(request, "login.html", auth_mode="login",
                     registration_enabled=policy["registration_enabled"],
                     invite_required=policy["invite_required"])


@router.post("/login")
async def login(request: Request):
    deps.browser_guard(request)
    form = await request.form()
    email = security.normalize_email(_field(form, "email"))
    code = _field(form, "code")
    ip = security.client_ip(request)

    if not security.limiter.allow("login-ip", ip or "-", 30, 3600):
        return ui.render(request, "login.html", auth_mode="login", email=email,
                         error="尝试过于频繁，请稍后再试", codes_enabled=True, status_code=429,
                         registration_enabled=system_settings.registration_policy()["registration_enabled"])
    if not security.throttle("login", ip, email, 30, 3600):
        return ui.render(request, "login.html", auth_mode="login", email=email,
                         error="尝试过于频繁，请稍后再试", codes_enabled=True, status_code=429,
                         registration_enabled=system_settings.registration_policy()["registration_enabled"])

    try:
        if not security.valid_email(email):
            raise ValueError("邮箱格式不正确")
        # Gate 14B：管理员账号彻底隔离普通用户登录渠道（只能走 /admin 账密登录）
        existing = db.q1("SELECT id, role FROM users WHERE email = ?", (email,))
        if existing and str(existing.get("role") or "") == "admin":
            raise ValueError(ADMIN_LOGIN_HINT)
        codes.verify(email, "login", code)
    except (ValueError, codes.CodeError) as exc:
        return ui.render(request, "login.html", auth_mode="login", email=email, error=str(exc),
                         codes_enabled=True, status_code=400,
                         registration_enabled=system_settings.registration_policy()["registration_enabled"])

    user = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    if not user:
        return ui.render(request, "login.html", auth_mode="login", email=email, error="该邮箱尚未注册，请先完成注册",
                         codes_enabled=True, status_code=400,
                         registration_enabled=system_settings.registration_policy()["registration_enabled"])
    if user["status"] != "active":
        return ui.render(request, "login.html", auth_mode="login", email=email, error="账号已被停用，请联系管理员",
                         codes_enabled=True, status_code=403,
                         registration_enabled=system_settings.registration_policy()["registration_enabled"])
    # Gate 14A：封禁账号登录时签发会话并渲染独立动态星空封禁页（不再进入业务页面）
    user = moderation.refresh(user)
    if moderation.is_banned(user):
        db.audit("user.login_banned", actor_type="user", actor_id=int(user["id"]),
                 target=email, ip=ip)
        response = _banned_response(request, user)
        deps.set_session(response, user)
        return response

    db.ex("UPDATE users SET last_login_at = ? WHERE id = ?", (db.now(), user["id"]))
    db.audit("user.login", actor_type="user", actor_id=user["id"], target=email, ip=ip)

    target = "/app" if user["disclaimer_version"] == config.get().disclaimer_version else "/disclaimer"
    response = RedirectResponse(target, status_code=303)
    deps.set_session(response, user)
    return response


@router.get("/register")
async def register_page(request: Request):
    policy = system_settings.registration_policy()
    # Gate 10F：支持 ?invite=XXXX 直接预填邀请码（auth.js 同步兜底）
    invite = str(request.query_params.get("invite") or "").strip().upper()[:32]
    return ui.render(request, "register.html", auth_mode="register", codes_enabled=True,
                     invite=invite,
                     registration_enabled=policy["registration_enabled"],
                     invite_required=policy["invite_required"])


@router.post("/register")
async def register(request: Request):
    deps.browser_guard(request)
    policy = system_settings.registration_policy()
    form = await request.form()
    email = security.normalize_email(_field(form, "email"))
    code = _field(form, "code")
    invite = _field(form, "invite").upper()
    agree = _field(form, "agree") in {"on", "1", "true"}
    ip = security.client_ip(request)

    def fail(message: str, status_code: int = 400):
        return ui.render(request, "register.html", auth_mode="register", email=email, invite=invite,
                         error=message, codes_enabled=True, status_code=status_code,
                         registration_enabled=policy["registration_enabled"],
                         invite_required=policy["invite_required"])

    # Gate 22A-fix5：开放注册开启 = 免邀请码；开放注册关闭 = 邀请注册（必须有效邀请码）
    if not security.limiter.allow("register-ip", ip or "-", 20, 3600):
        return fail("尝试过于频繁，请稍后再试", 429)
    if not security.throttle("register", ip, email, 20, 3600):
        return fail("尝试过于频繁，请稍后再试", 429)
    if not security.valid_email(email):
        return fail("邮箱格式不正确")
    if not agree:
        return fail("请先阅读并同意免责声明")

    try:
        if invite:
            # 填了邀请码就必须有效（开放注册与邀请注册一致，避免静默忽略错误邀请码）
            _precheck_invite(invite)
        elif policy["invite_required"]:
            raise ValueError("请输入邀请码")
        codes.verify(email, "register", code)
        user_id = _create_user(email, invite, ip, invite_required=policy["invite_required"])
    except (ValueError, codes.CodeError, tunnel.TunnelError) as exc:
        return fail(str(exc))

    user = db.q1("SELECT * FROM users WHERE id = ?", (user_id,))
    # Gate 16B：新用户首次入群，由总群智能助手在星空交流总群发送欢迎语并实时广播
    try:
        from .. import chat
        from ..services import chat_bot
        from . import chat as chat_routes

        welcome = await asyncio.to_thread(chat_bot.send_welcome, user)
        if welcome:
            await chat_routes.hub.broadcast_room(chat.GLOBAL_ROOM, {
                "type": "message", "room_key": chat.GLOBAL_ROOM, "message": welcome})
            await chat_routes.hub.broadcast_unread_all()
    except Exception:  # noqa: BLE001 - 欢迎语失败绝不阻断注册
        pass
    response = RedirectResponse("/app", status_code=303)
    deps.set_session(response, user)
    return response


def _banned_response(request: Request, user: dict):
    """Gate 14A：封禁态动态星空空页（不渲染侧边栏与任何业务模块）。"""
    return ui.render(request, "banned.html", user=user,
                     ban=moderation.ban_info(user), status_code=403)


def _precheck_invite(invite: str) -> None:
    if not invite:
        raise ValueError("请输入邀请码")
    row = db.q1("SELECT * FROM invite_codes WHERE code = ?", (invite,))
    if not row:
        raise ValueError("邀请码无效")
    if row["revoked_at"]:
        raise ValueError("邀请码已被吊销")
    if row["expires_at"] and row["expires_at"] < db.now():
        raise ValueError("邀请码已过期")
    if row["used_count"] >= row["max_uses"]:
        raise ValueError("邀请码已用完")


def _create_user(email: str, invite: str, ip: str, *, invite_required: bool = True) -> int:
    cfg = config.get()
    if tunnel.free_port_count() <= 0:
        raise tunnel.TunnelError("穿透端口池已用完，请联系管理员扩容")
    with db.tx() as conn:
        invite_id = 0
        open_registration_path = False
        if invite:
            row = conn.execute("SELECT * FROM invite_codes WHERE code = ?", (invite,)).fetchone()
            if not row:
                raise ValueError("邀请码无效")
            if row["revoked_at"]:
                raise ValueError("邀请码已被吊销")
            if row["expires_at"] and row["expires_at"] < db.now():
                raise ValueError("邀请码已过期")
            if row["used_count"] >= row["max_uses"]:
                raise ValueError("邀请码已用完")
            invite_id = int(row["id"])
        elif invite_required:
            raise ValueError("请输入邀请码")
        else:
            # Gate 22A-fix5：开放注册免邀请码路径
            open_registration_path = True
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ValueError("该邮箱已注册，请直接登录")
        # Gate 22A-fix5：开放注册免邀请码用户仅限 FRP 助手渠道；邀请码路径沿用邀请码指定通道
        allowed_channel = "frp" if open_registration_path else "any"
        if invite_id:
            conn.execute("UPDATE invite_codes SET used_count = used_count + 1 WHERE id = ?",
                         (invite_id,))
            invite_row = conn.execute(
                "SELECT allowed_channel FROM invite_codes WHERE id = ?", (invite_id,)).fetchone()
            invite_allowed = str((invite_row or {})["allowed_channel"] or "any") if invite_row else "any"
            if invite_allowed in {"app", "frp"}:
                allowed_channel = invite_allowed
        # Gate 16C：管理员身份彻底与邮箱解耦 —— 注册一律普通用户，管理员只由数据库
        # role / is_initial_admin 授权（初始管理员 / 用户管理授权），绝不按 .env 邮箱绑定。
        role = "user"
        stamp = db.now()
        # Gate 14A：新用户自动生成唯一古诗文昵称
        taken = {
            str(r[0]) for r in conn.execute(
                "SELECT nickname FROM users WHERE nickname != ''").fetchall()
        }
        nickname = nicknames.pick_nickname(f"u:{email}:{stamp}", taken)
        user_id = conn.execute(
            "INSERT INTO users(email, role, disclaimer_version, disclaimer_at,"
            " disclaimer_accepted_at, allowed_channel, nickname, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (email, role, cfg.disclaimer_version, stamp, stamp, allowed_channel, nickname, stamp),
        ).lastrowid
        if invite_id:
            conn.execute(
                "INSERT INTO invite_uses(invite_id, user_id, created_at) VALUES (?,?,?)",
                (invite_id, user_id, stamp),
            )
            # Gate 10C：记录邀请码被谁在何时使用（裂变树数据源）
            conn.execute(
                "UPDATE invite_codes SET used_by_user_id = ?, used_at = ? WHERE id = ?",
                (user_id, stamp, invite_id),
            )
        elif open_registration_path:
            # Gate 22A-fix5：开放注册用户自动归属初始管理员下级（裂变树/下游统计数据源）
            admin.bind_open_registration(conn, user_id, stamp)

    tunnel.allocate_port(user_id)
    # Gate 10C：新用户注册自动签发 1 枚一次性专属邀请码
    try:
        admin.personal_invite(user_id)
    except Exception:  # noqa: BLE001 - 签发失败不阻断注册
        pass
    if invite:
        audit_detail = f"invite={invite}"
    elif invite_required:
        audit_detail = "invite-required"
    else:
        audit_detail = f"open-registration:frp:parent={admin.initial_admin_id()}"
    db.audit("user.register", actor_type="user", actor_id=user_id, target=email, ip=ip,
             detail=audit_detail)
    return user_id


@router.post("/logout")
async def logout(request: Request):
    deps.browser_guard(request)
    user = deps.current_user(request)
    if user:
        db.ex("UPDATE users SET session_ver = session_ver + 1 WHERE id = ?", (user["id"],))
        db.audit("user.logout", actor_type="user", actor_id=user["id"], ip=security.client_ip(request))
    response = RedirectResponse("/", status_code=303)
    deps.drop_session(response)
    return response


@router.get("/disclaimer")
async def disclaimer(request: Request):
    user = deps.current_user(request)
    return ui.render(request, "disclaimer.html", user=user,
                     needs_ack=bool(user) and user["disclaimer_version"] != config.get().disclaimer_version)


@router.post("/disclaimer/ack")
async def disclaimer_ack(request: Request):
    deps.browser_guard(request)
    user = deps.require_user(request)
    db.ex("UPDATE users SET disclaimer_version = ?, disclaimer_at = ? WHERE id = ?",
          (config.get().disclaimer_version, db.now(), user["id"]))
    db.audit("disclaimer.ack", actor_type="user", actor_id=user["id"],
             detail=config.get().disclaimer_version, ip=security.client_ip(request))
    return RedirectResponse("/app", status_code=303)

# ---------------------------------------------------------------- Gate 13B：/admin 管理员独立登录
def _admin_render(request: Request, *, error: str = "", email: str = "",
                  admin_mode: str = "login", status_code: int = 200):
    return ui.render(request, "admin_login.html", admin_mode=admin_mode,
                     error=error, email=email, status_code=status_code)


@router.get("/admin")
async def admin_login_page(request: Request):
    """管理员独立登录页：已登录管理员直接跳转 /app/status。"""
    user = deps.current_user(request)
    if user and str(user.get("role") or "") == "admin":
        return RedirectResponse("/app/status", status_code=303)
    return _admin_render(request)


@router.post("/admin/login")
async def admin_login(request: Request):
    """管理员账密登录：仅管理员账号可用，失败统一提示不泄露账号存在性。"""
    deps.browser_guard(request)
    form = await request.form()
    email = security.normalize_email(_field(form, "email"))
    password = str(form.get("password") or "")
    ip = security.client_ip(request)
    if not security.throttle("admin-login", ip, email, 20, 3600):
        return _admin_render(request, error="尝试过于频繁，请稍后再试", email=email,
                             status_code=429)
    # 统一错误文案：非管理员 / 邮箱不存在 / 密码错误 均不泄露账号存在性
    generic = "邮箱或密码不正确"
    if not security.valid_email(email) or not password:
        return _admin_render(request, error=generic, email=email, status_code=400)
    user = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    if not user or str(user.get("role") or "") != "admin" or user["status"] != "active":
        return _admin_render(request, error=generic, email=email, status_code=400)
    if not admin.verify_user_password(user, password):
        db.audit("admin.login_failed", actor_type="email", target=security.mask_email(email), ip=ip)
        return _admin_render(request, error=generic, email=email, status_code=400)
    db.ex("UPDATE users SET last_login_at = ? WHERE id = ?", (db.now(), user["id"]))
    db.audit("admin.login", actor_type="user", actor_id=int(user["id"]),
             target=email, ip=ip)
    target = "/app/status" if user["disclaimer_version"] == config.get().disclaimer_version else "/disclaimer"
    response = RedirectResponse(target, status_code=303)
    deps.set_session(response, user)
    return response


@router.post("/admin/password/reset")
async def admin_password_reset(request: Request):
    """忘记密码表单回退（无 JS 场景）：校验验证码后重置并跳回 /admin。"""
    deps.browser_guard(request)
    form = await request.form()
    email = security.normalize_email(_field(form, "email"))
    code = _field(form, "code")
    new_password = str(form.get("new_password") or "")
    ip = security.client_ip(request)
    if not security.throttle("admin-reset", ip, email, 10, 3600):
        return _admin_render(request, error="尝试过于频繁，请稍后再试", email=email,
                             admin_mode="forgot", status_code=429)
    try:
        admin.reset_password_by_code(email, code, new_password)
    except ValueError as exc:
        return _admin_render(request, error=str(exc), email=email,
                             admin_mode="forgot", status_code=400)
    db.audit("admin.password_reset", actor_type="email", target=security.mask_email(email), ip=ip)
    return _admin_render(request, error="", email=email, admin_mode="login")
