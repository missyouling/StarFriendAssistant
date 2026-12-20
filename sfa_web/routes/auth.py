"""注册、登录、免责声明。

账号模型：无密码。**邮箱持有即身份**，注册必须同时具备「邮箱验证码」与「有效邀请码」。
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import admin, codes, config, db, security, system_settings, tunnel, ui
from . import deps

router = APIRouter()


def _field(form, key: str) -> str:
    value = form.get(key)
    return str(value).strip() if value is not None else ""


def _landing(user: dict | None) -> str:
    return "/app" if user else "/"


@router.get("/")
async def index(request: Request):
    user = deps.current_user(request)
    if user:
        return RedirectResponse("/app", status_code=303)
    policy = system_settings.registration_policy()
    return ui.render(request, "login.html", auth_mode="login",
                     registration_enabled=policy["registration_enabled"],
                     invite_required=policy["invite_required"])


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

    if user["role"] != "admin" and email in config.get().admin_emails:
        db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (user["id"],))
        user = db.q1("SELECT * FROM users WHERE id = ?", (user["id"],))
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

    if not policy["registration_enabled"]:
        return fail("当前已关闭新用户注册，请联系管理员", 403)
    if not security.limiter.allow("register-ip", ip or "-", 20, 3600):
        return fail("尝试过于频繁，请稍后再试", 429)
    if not security.throttle("register", ip, email, 20, 3600):
        return fail("尝试过于频繁，请稍后再试", 429)
    if not security.valid_email(email):
        return fail("邮箱格式不正确")
    if not agree:
        return fail("请先阅读并同意免责声明")

    try:
        if policy["invite_required"]:
            _precheck_invite(invite)
        codes.verify(email, "register", code)
        user_id = _create_user(email, invite, ip, invite_required=policy["invite_required"])
    except (ValueError, codes.CodeError, tunnel.TunnelError) as exc:
        return fail(str(exc))

    user = db.q1("SELECT * FROM users WHERE id = ?", (user_id,))
    response = RedirectResponse("/app", status_code=303)
    deps.set_session(response, user)
    return response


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
        if invite_required:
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
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ValueError("该邮箱已注册，请直接登录")
        if invite_required:
            conn.execute("UPDATE invite_codes SET used_count = used_count + 1 WHERE id = ?",
                         (invite_id,))
        role = "admin" if email in cfg.admin_emails else "user"
        stamp = db.now()
        user_id = conn.execute(
            "INSERT INTO users(email, role, disclaimer_version, disclaimer_at,"
            " disclaimer_accepted_at, created_at) VALUES (?,?,?,?,?,?)",
            (email, role, cfg.disclaimer_version, stamp, stamp, stamp),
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

    tunnel.allocate_port(user_id)
    # Gate 10C：新用户注册自动签发 1 枚一次性专属邀请码
    try:
        admin.personal_invite(user_id)
    except Exception:  # noqa: BLE001 - 签发失败不阻断注册
        pass
    db.audit("user.register", actor_type="user", actor_id=user_id, target=email, ip=ip,
             detail=f"invite={invite}" if invite_required else "invite-free")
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