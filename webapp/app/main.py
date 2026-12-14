"""星友助手 Web 服务端 —— 注册/登录、手机入网（WireGuard）、设备绑定、hdc 连通性检查。"""
import io
import json
import secrets
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import casdoor, config, db, frp, mailer

# 让 worker 能 import 仓库根目录的 farm.py / page_positions.py
WEBAPP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = WEBAPP_ROOT.parent
for _p in (str(WEBAPP_ROOT), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from worker.runner import ServerBusy  # noqa: E402
from worker.runner import manager as task_manager  # noqa: E402
from worker.runner import pending_resumes  # noqa: E402
from worker import hdcpool, limits  # noqa: E402
from worker.device import Device  # noqa: E402
from worker.runner import WOL_PORT_BASE  # noqa: E402
from crops import PRESETS as CROP_PRESETS  # noqa: E402
from crops import ALL_FRIEND_CROPS, FRIEND_CROP_CHOICES  # noqa: E402
from crops import canonical_crop_name  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
ph = PasswordHasher()

# WireGuard 入网的设备在 devices 表里用这个固定 node_name 标记
WG_NODE = "wireguard"

app = FastAPI(title="星友助手")
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, max_age=86400 * 7)

from fastapi.staticfiles import StaticFiles  # noqa: E402

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/manifest.webmanifest")
def manifest():
    """手机端「添加到主屏幕」用的清单：独立窗口打开、深空底、星环图标。"""
    return JSONResponse(
        {
            "name": "星友助手",
            "short_name": "星友助手",
            "description": "手机挂机 · 云端种植",
            "lang": "zh-CN",
            "start_url": "/console",
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#05070f",
            "theme_color": "#05070f",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                 "purpose": "maskable"},
            ],
        },
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
def service_worker():
    """只为了让浏览器认为站点可安装；不缓存任何内容，避免控制台读到旧页面。"""
    body = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => self.clients.claim());\n"
        "self.addEventListener('fetch', () => {});\n"
    )
    return Response(body, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.on_event("startup")
def _startup() -> None:
    db.init()
    _resume_tasks()


def _resume_tasks() -> None:
    """服务重启后接回上次的种植任务；还没到点的只留服务器上的计时器。"""
    for uid, next_ts in pending_resumes(config.USER_DATA_ROOT):
        if not db.q1("SELECT id FROM users WHERE id = ?", (uid,)):
            (config.USER_DATA_ROOT / str(uid) / "resume.json").unlink(missing_ok=True)
            continue
        _resume_task(uid, next_ts)


def _resume_task(user_id: int, resume_at: float = 0.0) -> None:
    """真正恢复一个用户的任务；用户已经手动停掉或删号就放弃。"""
    path = config.USER_DATA_ROOT / str(user_id) / "resume.json"
    if not path.is_file():
        return
    user = db.q1("SELECT id, email, created_at FROM users WHERE id = ?", (user_id,))
    if not user:
        path.unlink(missing_ok=True)
        return
    err = _begin_farm_task(user, {}, resumed=True, resume_at=resume_at)
    if err:
        # 手机没上线之类的临时问题：记录留着，下次重启还会再试
        print(f"[resume] 用户 {user_id} 自动恢复失败：{err}", flush=True)


def current_user(request: Request) -> dict | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    return db.q1("SELECT id, email, created_at FROM users WHERE id = ?", (uid,))


def render(request: Request, name: str, **ctx):
    ctx.setdefault("user", current_user(request))
    ctx.setdefault("harmotail_url", config.HARTAIL_URL)
    ctx.setdefault("wgate_url", config.WGATE_URL)
    ctx.setdefault("android_wg_url", config.ANDROID_WG_URL)
    return templates.TemplateResponse(request, name, ctx)


# ---------- 页面 ----------
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if current_user(request):
        return RedirectResponse("/console", status_code=303)
    return render(request, "index.html", error=None, smtp_ready=mailer.configured())


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    """站内注册表单；账号最终写进 Casdoor，邮箱验证码由 SFA 发。"""
    if current_user(request):
        return RedirectResponse("/console", status_code=303)
    return render(request, "register.html", error=None, smtp_ready=mailer.configured())


def _ensure_local_user(account: dict) -> tuple[int, bool]:
    """把 Casdoor 用户映射到 SFA 本地账号，没有就自动开通。"""
    sub = str(account.get("id") or account.get("sub") or "").strip()
    email = str(account.get("email") or "").strip().lower()
    if not email:
        raise casdoor.CasdoorError("这个 Casdoor 账号没有邮箱，无法对应本地账号")
    user = db.q1("SELECT * FROM users WHERE casdoor_sub = ?", (sub,)) if sub else None
    if not user:
        user = db.q1("SELECT * FROM users WHERE lower(email) = ?", (email,))
    if user:
        if sub and not user.get("casdoor_sub"):
            db.ex("UPDATE users SET casdoor_sub = ? WHERE id = ?", (sub, user["id"]))
        return int(user["id"]), False

    uid = db.ex(
        "INSERT INTO users(email, password_hash, created_at, casdoor_sub) VALUES (?,?,?,?)",
        (email, "!", db.now(), sub),
    )
    db.ex("INSERT INTO notify_channels (user_id, kind, endpoint, secret, events, enabled, created_at) "
          "VALUES (?,?,?,?,?,1,?)",
          (uid, "email", email, "", json.dumps(DEFAULT_EVENTS), db.now()))
    return int(uid), True


def _code_row(email: str, purpose: str = "register"):
    return db.q1("SELECT * FROM email_codes WHERE email = ? AND purpose = ?", (email, purpose))


def _code_error(email: str, code: str) -> str | None:
    row = _code_row(email)
    if not row:
        return "请先获取邮箱验证码"
    if int(row["expires_at"]) < db.now():
        return "验证码已过期，请重新获取"
    if int(row["tries"]) >= 6:
        return "验证码错误次数过多，请重新获取"
    if not secrets.compare_digest(str(row["code"]), (code or "").strip()):
        db.ex("UPDATE email_codes SET tries = tries + 1 WHERE email = ?", (email,))
        return "验证码不正确"
    return None


@app.post("/api/register/code")
async def api_register_code(request: Request):
    """发注册验证码：同一邮箱 60 秒内只能发一次，10 分钟有效。"""
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        return JSONResponse({"ok": False, "msg": "邮箱格式不正确"})
    if db.q1("SELECT id FROM users WHERE lower(email) = ?", (email,)):
        return JSONResponse({"ok": False, "msg": "该邮箱已注册，直接登录即可"})
    if not mailer.configured():
        return JSONResponse({"ok": False, "msg": "暂时无法发送验证码，请稍后再试或联系管理员"})
    try:
        if casdoor.find_user_by_email(email):
            return JSONResponse({"ok": False, "msg": "该邮箱已注册，直接登录即可"})
    except casdoor.CasdoorError:
        return JSONResponse({"ok": False, "msg": "注册服务暂时不可用，请稍后再试"})
    row = _code_row(email)
    now = db.now()
    if row and now - int(row["created_at"]) < 60:
        left = 60 - (now - int(row["created_at"]))
        return JSONResponse({"ok": False, "msg": f"发得太快了，{left} 秒后再试"})
    code = f"{secrets.randbelow(900000) + 100000}"
    db.ex(
        "INSERT INTO email_codes(email, code, purpose, expires_at, tries, created_at) VALUES (?,?,'register',?,0,?) "
        "ON CONFLICT(email) DO UPDATE SET code=excluded.code, expires_at=excluded.expires_at, "
        "tries=0, created_at=excluded.created_at",
        (email, code, now + 600, now),
    )
    ok, msg = mailer.send_code(email, code)
    if not ok:
        return JSONResponse({"ok": False, "msg": f"发信失败：{msg}"})
    return JSONResponse({"ok": True, "msg": "验证码已发送，10 分钟内有效"})


@app.post("/register", response_class=HTMLResponse)
def register(request: Request, email: str = Form(...), username: str = Form(...),
             display_name: str = Form(default=""), password: str = Form(...),
             confirm: str = Form(default=""), code: str = Form(default="")):
    email = email.strip().lower()
    username = username.strip()
    display_name = (display_name or "").strip() or username

    def fail(msg: str):
        return render(request, "register.html", error=msg, smtp_ready=mailer.configured())

    if "@" not in email or "." not in email.split("@")[-1]:
        return fail("邮箱格式不正确")
    if not re.match(r"^[A-Za-z0-9._-]{3,32}$", username):
        return fail("用户名只能用 3–32 位字母、数字、点、下划线或短横线")
    if len(password) < 8:
        return fail("密码至少 8 位")
    if password != confirm:
        return fail("两次输入的密码不一致")
    if db.q1("SELECT id FROM users WHERE lower(email) = ?", (email,)):
        return fail("该邮箱已注册，直接登录即可")
    code_err = _code_error(email, code)
    if code_err:
        return fail(code_err)

    try:
        user = casdoor.add_user(username, email, display_name, password)
    except casdoor.CasdoorError as exc:
        return fail(str(exc))

    try:
        uid, _ = _ensure_local_user(user)
    except casdoor.CasdoorError as exc:
        return fail(str(exc))
    db.ex("DELETE FROM email_codes WHERE email = ?", (email,))
    request.session["uid"] = uid
    return RedirectResponse("/console?tab=guide", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/console", status_code=303)
    return render(request, "login.html", error=None)


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, email: str = Form(...), password: str = Form(...)):
    """先用 Casdoor 校验；老账号的本地密码只作兜底。"""
    email = email.strip().lower()
    casdoor_error = ""
    try:
        account = casdoor.login(email, password)
    except casdoor.CasdoorError as exc:
        account = None
        casdoor_error = str(exc)

    if account:
        try:
            uid, _ = _ensure_local_user(account)
        except casdoor.CasdoorError as exc:
            return render(request, "login.html", error=str(exc))
        request.session["uid"] = uid
        return RedirectResponse("/console", status_code=303)

    row = db.q1("SELECT * FROM users WHERE lower(email) = ?", (email,))
    if row and row.get("password_hash") and row["password_hash"] != "!":
        try:
            ph.verify(row["password_hash"], password)
        except VerificationError:
            pass
        else:
            request.session["uid"] = row["id"]
            return RedirectResponse("/console", status_code=303)

    msg = "邮箱或密码错误"
    if casdoor_error and "配置" in casdoor_error:
        msg = casdoor_error
    elif casdoor_error and ("连不上" in casdoor_error or "返回" in casdoor_error):
        msg = "登录服务暂时不可用，请稍后再试"
    return render(request, "login.html", error=msg)


@app.get("/logout")
def logout_get(request: Request):
    """侧栏是一个普通链接，必须支持 GET；表单 POST 也保留。"""
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    # 连接流程统一在控制台的「连接向导」里
    return RedirectResponse("/console?tab=guide", status_code=303)



def _dash_devices(user_id: int) -> list[dict]:
    """设备只有一种接法：手机 frpc 主动连到本机远程端口。"""
    mine = db.q("SELECT * FROM devices WHERE user_id = ? ORDER BY id DESC", (user_id,))
    for d in mine:
        d["ip"] = d.get("node_ip") or "127.0.0.1"
        d["online"] = frp.online(d.get("hdc_port") or 0)
    return mine


# ---------- 好友清单 / 好友仓库 ----------
FRIEND_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,24}$")


def _is_admin(user: dict | None) -> bool:
    if not user:
        return False
    emails = {e.strip().lower() for e in (config.ADMIN_EMAILS or "").split(",") if e.strip()}
    return str(user.get("email") or "").strip().lower() in emails


def _my_friends(user_id: int) -> list[dict]:
    return db.q(
        "SELECT friend_id, note, created_at FROM user_friends WHERE user_id = ? ORDER BY id DESC",
        (user_id,),
    )


def _pool_list(q: str = "", limit: int = 300) -> list[dict]:
    if q:
        like = f"%{q}%"
        return db.q(
            "SELECT friend_id, note, source, uses, created_at FROM friend_pool "
            "WHERE friend_id LIKE ? OR IFNULL(note,'') LIKE ? "
            "ORDER BY uses DESC, id DESC LIMIT ?", (like, like, limit))
    return db.q(
        "SELECT friend_id, note, source, uses, created_at FROM friend_pool "
        "ORDER BY uses DESC, id DESC LIMIT ?", (limit,))


def _pool_count() -> int:
    row = db.q1("SELECT COUNT(*) AS n FROM friend_pool")
    return int(row["n"]) if row else 0


def _contribute(friend_id: str, note: str, user_id: int) -> bool:
    """用户收集到的 ID 自动进公共仓库（已存在就不动），返回是否是新增。"""
    exists = db.q1("SELECT id FROM friend_pool WHERE friend_id = ?", (friend_id,))
    if exists:
        return False
    db.ex(
        "INSERT INTO friend_pool(friend_id, note, source, created_by, created_at) "
        "VALUES (?,?,?,?,?)",
        (friend_id, note or "", "用户收集", user_id, db.now()),
    )
    return True


@app.get("/api/friends")
def api_friends(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True, "items": _my_friends(user["id"])})


@app.post("/api/friends")
async def api_add_friend(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求体不是 JSON"})
    fid = str((body or {}).get("friend_id") or "").strip()
    note = str((body or {}).get("note") or "").strip()[:40]
    if not FRIEND_ID_RE.fullmatch(fid):
        return JSONResponse({"ok": False, "msg": "ID 只能是 3–24 位字母、数字、下划线或短横线"})
    existed = db.q1("SELECT id FROM user_friends WHERE user_id = ? AND friend_id = ?",
                    (user["id"], fid))
    if existed:
        return JSONResponse({"ok": False, "msg": "这个 ID 已经在你的好友清单里了"})
    db.ex("INSERT INTO user_friends(user_id, friend_id, note, created_at) VALUES (?,?,?,?)",
          (user["id"], fid, note, db.now()))
    added = _contribute(fid, note, user["id"])
    return JSONResponse({"ok": True, "items": _my_friends(user["id"]),
                         "pool_contributed": added, "pool_total": _pool_count(),
                         "msg": "已加入好友清单" + ("，并同步进公共好友仓库" if added else "")})


@app.delete("/api/friends/{friend_id}")
def api_del_friend(request: Request, friend_id: str):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    db.ex("DELETE FROM user_friends WHERE user_id = ? AND friend_id = ?", (user["id"], friend_id))
    return JSONResponse({"ok": True, "items": _my_friends(user["id"])})


@app.get("/api/friend-pool")
def api_friend_pool(request: Request, q: str = ""):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True, "items": _pool_list(q.strip()), "total": _pool_count()})


@app.post("/api/friend-pool")
async def api_pool_import(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员可以往公共仓库导 ID"})
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求体不是 JSON"})
    raw = str((body or {}).get("ids") or "")
    note = str((body or {}).get("note") or "").strip()[:40]
    tokens = [t for t in re.split(r"[\s,，;；\n\r]+", raw) if t]
    if not tokens:
        return JSONResponse({"ok": False, "msg": "没有识别到 ID"})
    good, bad = 0, []
    for fid in tokens:
        if not FRIEND_ID_RE.fullmatch(fid):
            bad.append(fid)
            continue
        if _contribute(fid, note, user["id"]):
            good += 1
        else:
            bad.append(fid)
    return JSONResponse({"ok": True, "added": good, "skipped": bad[:20],
                         "items": _pool_list(), "total": _pool_count(),
                         "msg": f"新增 {good} 个" + (f"，{len(bad)} 个重复或格式不对" if bad else "")})


@app.delete("/api/friend-pool/{friend_id}")
def api_pool_delete(request: Request, friend_id: str):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员可以删除仓库条目"})
    db.ex("DELETE FROM friend_pool WHERE friend_id = ?", (friend_id,))
    return JSONResponse({"ok": True, "items": _pool_list(), "total": _pool_count()})


@app.post("/api/friend-pool/{friend_id}/claim")
def api_pool_claim(request: Request, friend_id: str):
    """把仓库里的 ID 加到自己清单，并给这个 ID 记一次使用。"""
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    row = db.q1("SELECT * FROM friend_pool WHERE friend_id = ?", (friend_id,))
    if not row:
        return JSONResponse({"ok": False, "msg": "仓库里没有这个 ID"})
    mine = db.q1("SELECT id FROM user_friends WHERE user_id = ? AND friend_id = ?",
                 (user["id"], friend_id))
    if not mine:
        db.ex("INSERT INTO user_friends(user_id, friend_id, note, created_at) VALUES (?,?,?,?)",
              (user["id"], friend_id, row["note"] or "", db.now()))
    db.ex("UPDATE friend_pool SET uses = uses + 1 WHERE friend_id = ?", (friend_id,))
    return JSONResponse({"ok": True, "items": _my_friends(user["id"]),
                         "already": bool(mine), "msg": "已在你的清单里" if mine else "已加入好友清单"})


@app.get("/api/whoami")
def api_whoami(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True, "email": user["email"], "admin": _is_admin(user)})


@app.get("/console", response_class=HTMLResponse)
def console_route(request: Request):
    return console(request)


# ---------- 本地作物栏模型（可选，全站共用一份） ----------
LOCAL_MODEL = {"busy": False, "percent": 0, "message": "", "error": "", "cancel": None}


def _local_model_status() -> dict:
    """页面用的模型状态：装没装、多大、下载到哪一步。"""
    try:
        from local_model_install import BINARY, installation, installed

        root = installation(config.USER_DATA_ROOT)
        ready = installed(config.USER_DATA_ROOT)
        size = 0
        if root.is_dir():
            for path in root.rglob("*"):
                if path.is_file():
                    size += path.stat().st_size
        return {"installed": ready, "size": size, "path": str(root), "binary": BINARY,
                "busy": LOCAL_MODEL["busy"], "percent": LOCAL_MODEL["percent"],
                "message": LOCAL_MODEL["message"], "error": LOCAL_MODEL["error"]}
    except Exception as exc:
        return {"installed": False, "size": 0, "path": "", "binary": "",
                "busy": False, "percent": 0, "message": "", "error": str(exc)}


@app.get("/api/local-model")
def api_local_model(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "请先登录"}, status_code=401)
    return JSONResponse({"ok": True, "admin": _is_admin(user), **_local_model_status()})


@app.post("/api/local-model/install")
def api_local_model_install(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not _is_admin(user):
        return RedirectResponse("/console?err=只有管理员可以安装服务端模型", status_code=303)
    if LOCAL_MODEL["busy"]:
        return RedirectResponse("/console?err=模型正在下载中", status_code=303)
    from local_model_install import install

    cancel = threading.Event()
    LOCAL_MODEL.update(busy=True, percent=0, message="准备下载…", error="", cancel=cancel)

    def report(message: str) -> None:
        LOCAL_MODEL["message"] = message
        match = re.search(r"(\d+)%", message)
        if match:
            LOCAL_MODEL["percent"] = int(match.group(1))

    def work() -> None:
        try:
            install(config.USER_DATA_ROOT, cancel, report)
            LOCAL_MODEL.update(percent=100, message="本地模型已就绪")
        except Exception as exc:
            LOCAL_MODEL.update(error=f"{type(exc).__name__}: {exc}", message="安装失败")
        finally:
            LOCAL_MODEL.update(busy=False, cancel=None)

    threading.Thread(target=work, daemon=True).start()
    return RedirectResponse("/console", status_code=303)


def console(request: Request):
    """全功能控制台：侧栏 + 顶栏 + 底部日志；第一项是连接向导。"""
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    devices = _dash_devices(user["id"])
    session = task_manager.get(user["id"])
    tab = (request.query_params.get("tab") or "farm").strip() or "farm"
    if tab == "wol":
        # 电脑唤醒（WOL）已弃用：推送改走邮件，悬浮窗不再是必需。
        return RedirectResponse("/console", status_code=303)
    if tab != "guide" and not devices:
        # 还没绑手机，先把连接向导摆在面前，否则后面每页都是空的
        return RedirectResponse("/console?tab=guide", status_code=303)
    _ensure_default_email_channel(user)
    guide = None
    if tab == "guide":
        port = frp.alloc_port(user["id"])
        dev = db.q1(
            "SELECT * FROM devices WHERE user_id = ? AND node_name = ?",
            (user["id"], frp.FRP_NODE),
        )
        tcp_port = (dev or {}).get("hdc_port") or port["remote_port"]
        guide = {
            "params": frp.params(port["remote_port"]),
            "remote_port": port["remote_port"],
            "online": frp.online(port["remote_port"]),
            "dev": dev,
            "conf": frp.config_text(port["remote_port"]),
            "app_hint": config.FRP_APP_HINT,
            "server": config.FRP_SERVER,
            "tcp_port": tcp_port,
            "tcp": _tcp_state("127.0.0.1", int(tcp_port), 1.5) if tcp_port else "closed",
        }
    return render(
        request,
        "console.html",
        devices=devices,
        crops=[{"name": n, "minutes": m} for n, (m, _f) in CROP_PRESETS.items()],
        friend_crops=list(FRIEND_CROP_CHOICES),
        prefs=load_farm_settings(user["id"]),
        task=session.snapshot() if session else None,
        version=config.VERSION if hasattr(config, "VERSION") else "",
        err=request.query_params.get("err", ""),
        tab=tab,
        guide=guide,
        user_email=user["email"],
        is_admin=_is_admin(user),
        friends=_my_friends(user["id"]) if tab == "friend" else [],
        pool=_pool_list() if tab == "friend" else [],
        pool_total=_pool_count() if tab == "friend" else 0,
        job_total=(db.q1("SELECT COUNT(*) AS n FROM friend_jobs WHERE user_id=?",
                         (user["id"],)) or {"n": 0})["n"] if tab == "friend" else 0,
        user_share=bool(user.get("share_friends")),
        logs=_tail_log(user["id"], 300) if tab == "device" else [],
    )


# ---------- 动作 ----------
@app.post("/key/regenerate")
def regenerate(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    # 连接只走 frp，不再签发入网密钥
    return RedirectResponse("/console?tab=guide&err=现在只走 frp 穿透，不需要入网密钥", status_code=303)


@app.post("/device/claim")
def claim(request: Request, node_name: str = Form(default="")):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/console?tab=guide&err=请在连接向导里绑定手机", status_code=303)


@app.post("/device/{device_id}/port")
def set_port(request: Request, device_id: int, hdc_port: int = Form(...)):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    db.ex(
        "UPDATE devices SET hdc_port = ? WHERE id = ? AND user_id = ?",
        (hdc_port, device_id, user["id"]),
    )
    return RedirectResponse("/console?tab=guide", status_code=303)


@app.post("/device/bind-wg")
def bind_wg(request: Request):
    # WireGuard 接入方式已移除，保留路由只做跳转，避免旧书签 404
    return RedirectResponse("/console?tab=guide&err=已取消 WireGuard 接入，请按 frp 向导连接", status_code=303)


@app.post("/device/{device_id}/delete")
def delete_device(request: Request, device_id: int):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    db.ex("DELETE FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    return RedirectResponse("/console?tab=guide", status_code=303)


@app.get("/setup", response_class=HTMLResponse)
def setup(request: Request):
    """frp 主线向导：装客户端 → 填穿透参数 → 开无线调试 → 绑定并测试。"""
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    port = frp.alloc_port(user["id"])
    dev = db.q1(
        "SELECT * FROM devices WHERE user_id = ? AND node_name = ?", (user["id"], frp.FRP_NODE)
    )
    return render(
        request,
        "setup.html",
        params=frp.params(port["remote_port"]),
        remote_port=port["remote_port"],
        dev=dev,
        online=frp.online(port["remote_port"]),
        default_conf=frp.config_text(port["remote_port"]),
        frp_app_hint=config.FRP_APP_HINT,
    )


@app.post("/device/bind-frp")
def bind_frp(request: Request, hdc_port: str = Form(default="")):
    """把「手机 frpc 已上线」这一事实绑成一台可操作的设备：本地 127.0.0.1:远程端口。"""
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    port = frp.alloc_port(user["id"])
    row = db.q1(
        "SELECT * FROM devices WHERE user_id = ? AND node_name = ?", (user["id"], frp.FRP_NODE)
    )
    hp = int(hdc_port) if hdc_port.strip().isdigit() else port["remote_port"]
    if row:
        db.ex(
            "UPDATE devices SET node_ip = '127.0.0.1', hdc_port = ? WHERE id = ?",
            (hp, row["id"]),
        )
    else:
        db.ex(
            "INSERT INTO devices(user_id, node_name, node_ip, hdc_port, created_at) VALUES (?,?,?,?,?)",
            (user["id"], frp.FRP_NODE, "127.0.0.1", hp, db.now()),
        )
    return RedirectResponse("/console", status_code=303)


@app.get("/api/frp-status")
def frp_status(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    port = frp.alloc_port(user["id"])
    return JSONResponse({"ok": True, "remote_port": port["remote_port"], "online": frp.online(port["remote_port"])})


@app.get("/frp-qr.svg")
def frp_qr(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    port = frp.alloc_port(user["id"])
    return Response(
        frp.qr_svg(frp.config_text(port["remote_port"])),
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/device/{device_id}/test")
def test_conn(request: Request, device_id: int):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d or not d["hdc_port"]:
        return JSONResponse({"ok": False, "msg": "请先填写 hdc 端口"})
    if not Path(config.HDC_BIN).exists():
        return JSONResponse({"ok": False, "msg": "服务端 hdc 尚未就绪"})
    try:
        ip = _live_ip(d)
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"手机不在线：{exc}"})
    target = f"{ip}:{d['hdc_port']}"
    try:
        raw = subprocess.run(
            [config.HDC_BIN, "tconn", target], capture_output=True, text=True, timeout=20
        )
        raw_text = (raw.stdout + raw.stderr).strip()
        ok = _tconn_ok(raw_text)
        return JSONResponse({"ok": ok, "msg": _zh_hdc(raw_text), "raw": raw_text[:300], "target": target})
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"执行失败: {exc}"})


@app.get("/api/link/status")
def link_status(request: Request):
    """顶栏用的实时连接状态：frp 在线 + 本机端口可连 + hdc 是否已连上。"""
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    dev = db.q1(
        "SELECT * FROM devices WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user["id"],)
    )
    if not dev or not dev.get("hdc_port"):
        return JSONResponse({
            "ok": True, "mode": "frp", "bound": False,
            "frp_online": frp.online(frp.alloc_port(user["id"])["remote_port"]),
            "tcp": "closed", "hdc": False, "label": "未绑定手机",
        })
    port = int(dev["hdc_port"])
    tcp = _tcp_state("127.0.0.1", port, 1.2)
    hdc_ok = False
    try:
        code, out = _hdc(user["id"], ["list", "targets"], timeout=6)
        hdc_ok = f"127.0.0.1:{port}" in (out or "")
    except Exception:
        hdc_ok = False
    if tcp == "open" and hdc_ok:
        label = "在线"
    elif tcp == "open":
        label = "隧道在线 · hdc 未连"
    else:
        label = "离线"
    return JSONResponse({
        "ok": True, "mode": "frp", "bound": True, "port": port,
        "frp_online": frp.online(port), "tcp": tcp, "hdc": hdc_ok,
        "online": tcp == "open" and hdc_ok, "label": label,
    })


@app.post("/api/device/{device_id}/lock-state")
def lock_state(request: Request, device_id: int):
    """点亮屏幕看前台是不是锁屏：设了密码时云端注入会被拦，这里给个明确结论。"""
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d or not d["hdc_port"]:
        return JSONResponse({"ok": False, "msg": "请先绑定手机"})
    endpoint = hdcpool.endpoint_for(user["id"], config.HDC_BIN)
    try:
        endpoint.ensure_server()
        dev = Device(config.HDC_BIN, config.OCR_BIN, f"{_live_ip(d)}:{d['hdc_port']}",
                      config.USER_DATA_ROOT / str(user["id"]), env=endpoint.env,
                      lock=endpoint.lock, tag=f"-{user['id']}")
        dev.connect()
        dev.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
        time.sleep(1.5)
        code, out = _hdc(user["id"], ["shell", "aa", "dump", "-l"], timeout=20)
        text = out or ""
        locked = ("ScreenLock" in text) or ("screenlock" in text.lower())
        # 兼容：部分机型把锁屏记在 settings 里，1 表示已禁用锁屏
        code2, out2 = _hdc(user["id"], ["shell", "settings", "get", "secure", "lockscreen.disabled"],
                           timeout=12)
        if (out2 or "").strip() == "1":
            locked = False
        if locked:
            return JSONResponse({"ok": True, "locked": True,
                                 "msg": "还停在锁屏界面：到 设置 → 生物识别和密码 关掉锁屏密码"})
        return JSONResponse({"ok": True, "locked": False, "msg": "没有锁屏拦截，云端可以直接注入点击"})
    except Exception as exc:
        return JSONResponse({"ok": False, "locked": None, "msg": f"检测失败：{_zh_hdc(str(exc))}"})


@app.post("/api/device/{device_id}/scan-ports")
def scan_ports(request: Request, device_id: int):
    """无线调试端口每次重启都会变，这里在隧道内扫一遍常见区间，帮用户找回端口。"""
    import socket
    from concurrent.futures import ThreadPoolExecutor

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d:
        return JSONResponse({"ok": False, "msg": "设备不存在"})
    try:
        ip = _live_ip(d)
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"手机不在线：{exc}"})

    def probe(port: int):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.4)
                return port if sock.connect_ex((ip, port)) == 0 else None
        except Exception:
            return None

    ports = []
    with ThreadPoolExecutor(max_workers=400) as pool:
        for hit in pool.map(probe, range(30000, 65536)):
            if hit:
                ports.append(hit)
    return JSONResponse({"ok": True, "ip": ip, "ports": ports})


@app.get("/api/device/{device_id}/shot.jpg")
def device_shot(request: Request, device_id: int):
    """实时画面：云端 hdc 截一张图回给前端。"""
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d:
        return JSONResponse({"ok": False, "msg": "设备不存在"})
    try:
        from worker.device import Device

        endpoint = hdcpool.endpoint_for(user["id"], config.HDC_BIN)
        endpoint.ensure_server()
        dev = Device(
            config.HDC_BIN,
            config.OCR_BIN,
            f"{_live_ip(d)}:{d['hdc_port'] or 0}",
            config.USER_DATA_ROOT / str(user["id"]),
            env=endpoint.env, lock=endpoint.lock, tag=f"-{user['id']}",
        )
        dev.connect()
        im = dev.screenshot("web-preview")
        # 预览只给人眼看，按 720 宽重压：一张从 ~350KB 降到 ~70KB，
        # 云主机的出站流量（唯一计费方向）随之降 4~5 倍
        if im.width > 720:
            im = im.resize((720, max(1, round(im.height * 720 / im.width))))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=72, optimize=True)
        return Response(buf.getvalue(), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": str(exc)[:300]}, status_code=502)


@app.get("/api/devices")
def api_devices(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True, "devices": _dash_devices(user["id"])})


@app.get("/harmotail-qr.svg")
def harmotail_qr():
    # 旧的 Tailscale 客户端二维码已下线，指向连接向导
    return RedirectResponse("/console?tab=guide", status_code=303)


@app.get("/wgate-qr.svg")
def wgate_qr():
    # 旧的 WireGuard 客户端二维码已下线
    return RedirectResponse("/console?tab=guide", status_code=303)


# ---------- hap 远程安装 / 设备自检 ----------
HAP_DIR = Path.home() / ".local/share/sfa/hap"
JOBS: dict[str, dict] = {}


def _live_ip(device_row: dict) -> str:
    """只有 frp 一种接法：手机主动连进来，云端走 127.0.0.1 的远程端口。"""
    return device_row.get("node_ip") or "127.0.0.1"


def _hdc(user_id: int, args: list[str], timeout: int = 60) -> tuple[int, str]:
    """走该用户自己的 hdc server，不和其他用户共用 8710 上的同一份会话表。"""
    endpoint = hdcpool.endpoint_for(user_id, config.HDC_BIN)
    return endpoint.run(args, timeout=timeout)


def _install_worker(job_id: str, target: str, hap_path: str, user_id: int) -> None:
    job = JOBS[job_id]

    def log(msg: str) -> None:
        job["log"].append(msg)

    try:
        job["state"] = "running"
        log(f"目标设备 {target}")
        log("1/3 建立 hdc TCP 连接…")
        out = _hdc_connect(user_id, target)
        log(f"    {out or '无输出'}")
        if not (_tconn_ok(out) or target in out):
            raise RuntimeError(f"hdc tconn 失败：{out or '无输出'}")

        log("2/3 校验目标…")
        rc, out = _hdc(user_id, ["-t", target, "shell", "echo", "sfa-online"], timeout=30)
        log(f"    {out or '无输出'}")
        if "sfa-online" not in out:
            raise RuntimeError("设备无响应 hdc shell")

        log(f"3/3 安装 {Path(hap_path).name}（{Path(hap_path).stat().st_size / 1048576:.1f} MB）…")
        rc, out = _hdc(user_id, ["-t", target, "install", "-r", hap_path], timeout=900)
        for line in out.splitlines()[-8:]:
            log(f"    {line}")
        low = out.lower()
        if rc != 0 or "failed" in low or "error" in low:
            if "9568320" in out or "signature" in low:
                raise RuntimeError(
                    "签名校验失败：这个 hap 的调试证书里没有该设备，需要先用 DevEco Studio 生成自动签名包"
                )
            raise RuntimeError(f"安装失败：{out[-400:]}")
        log("✅ 安装成功")
        job["state"] = "done"
    except Exception as exc:
        log(f"❌ {exc}")
        job["state"] = "error"
        job["error"] = str(exc)
    finally:
        job["ended"] = db.now()


@app.post("/device/{device_id}/install")
def install_hap(request: Request, device_id: int, file: UploadFile = File(...)):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d:
        return JSONResponse({"ok": False, "msg": "设备不存在"})
    if not Path(config.HDC_BIN).exists():
        return JSONResponse({"ok": False, "msg": "服务端 hdc 未就绪"})
    name = Path(file.filename or "app.hap").name
    if not name.lower().endswith(".hap"):
        return JSONResponse({"ok": False, "msg": "只接受 .hap 文件"})

    HAP_DIR.mkdir(parents=True, exist_ok=True)
    dest = HAP_DIR / f"{user['id']}-{name}"
    with dest.open("wb") as fh:
        while chunk := file.file.read(1024 * 1024):
            fh.write(chunk)

    try:
        target = f"{_live_ip(d)}:{d['hdc_port']}"
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": str(exc)})

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"state": "queued", "log": [], "started": db.now(), "name": name,
                    "user_id": user["id"]}
    threading.Thread(target=_install_worker,
                     args=(job_id, target, str(dest), user["id"]), daemon=True).start()
    return JSONResponse({"ok": True, "job": job_id})


@app.get("/api/job/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return JSONResponse({"ok": False, "msg": "任务不存在"})
    return JSONResponse({"ok": True, "state": job["state"], "log": job["log"]})


HDC_PHRASES = (
    ("target is connected, repeat operation", "设备已在连接状态（无需重复连接）"),
    ("connect ok", "连接成功"),
    ("connect failed", "连接失败：设备刚上线或端口未就绪，重试即可"),
    ("executecommand need connect-key", "命令没绑定到设备：hdc 连接已断开，需要重连"),
    ("execute command need connect-key", "命令没绑定到设备：hdc 连接已断开，需要重连"),
    ("device not found or connected", "找不到设备，或设备已断开"),
    ("no target available", "没有可用设备"),
    ("send isdead", "连接已失效，需要重连"),
    ("[empty]", "没有设备"),
)


def _zh_hdc(out: str) -> str:
    """把 hdc 的英文回显转成中文，原始输出只在括号里保留关键片段。"""
    text = (out or "").strip()
    if not text:
        return "无输出"
    low = text.lower()
    for key, zh in HDC_PHRASES:
        if key in low:
            return zh
    return text[:300]


def _tconn_ok(out: str) -> bool:
    """hdc 重复连接时会返回 [Info]Target is connected, repeat operation，这同样算成功。"""
    o = (out or "").lower()
    return "connect ok" in o or "target is connected" in o


def _hdc_connect(user_id: int, target: str) -> str:
    """连手机。全新 server 上第一次 tconn 常回 [Fail]Connect failed，
    但设备其实已经挂上了（随后 shell 就能通），所以再用 list targets 确认一次。"""
    rc, out = _hdc(user_id, ["tconn", target], timeout=30)
    if _tconn_ok(out):
        return out
    for _ in range(12):
        rc, targets = _hdc(user_id, ["list", "targets"], timeout=15)
        if target in targets:
            return f"{out} → 设备已挂载：{targets}".strip()
        time.sleep(0.4)
    return out


def _tcp_state(ip: str, port: int, timeout: float = 3.0) -> str:
    """判断隧道内某个 TCP 端口的状态。

    open        端口在监听
    closed      收到 RST —— 说明包已经到达手机协议栈，只是没程序监听
    unreachable 完全没有响应 —— 包在手机侧就被丢了（VPN 没把入站包交给系统）
    """
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        rc = s.connect_ex((ip, port))
    except Exception:
        return "unreachable"
    finally:
        s.close()
    if rc == 0:
        return "open"
    if rc == 111:  # ECONNREFUSED
        return "closed"
    return "unreachable"


@app.post("/api/device/{device_id}/diagnose")
def diagnose(request: Request, device_id: int):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d:
        return JSONResponse({"ok": False, "msg": "设备不存在"})
    steps = []
    try:
        ip = _live_ip(d)
        steps.append({"name": "手机入网在线", "ok": True, "detail": ip})
    except Exception as exc:
        steps.append({"name": "手机入网在线", "ok": False, "detail": str(exc)})
        return JSONResponse({"ok": True, "steps": steps})
    # 探针端口：鸿蒙对没有程序监听的端口通常不回 RST，所以这里只作为参考信息，
    # 真正判断“入站是否通”要看手机能否打开云端页面（出站成功即证明隧道双向可用）。
    state = _tcp_state(ip, 9, timeout=4)
    if state == "unreachable":
        steps.append({
            "name": "手机入站参考",
            "ok": True,
            "detail": "探针端口无响应（鸿蒙对未监听端口静默丢弃，属正常）。判断依据：手机浏览器能打开 "
                      "http://10.66.0.1:8100 就说明隧道双向可用。",
        })
    else:
        steps.append({"name": "手机入站参考", "ok": True, "detail": "手机协议栈有响应"})

    if not d["hdc_port"]:
        steps.append({"name": "hdc 端口", "ok": False, "detail": "未填写无线调试端口"})
        return JSONResponse({"ok": True, "steps": steps})
    target = f"{ip}:{d['hdc_port']}"
    pstate = _tcp_state(ip, int(d["hdc_port"]), timeout=4)
    if pstate == "open":
        steps.append({"name": "hdc 端口", "ok": True, "detail": f"{target} 正在监听"})
    elif pstate == "closed":
        steps.append({
            "name": "hdc 端口",
            "ok": False,
            "detail": "手机有响应但该端口没人监听：无线调试没开，或端口已变（点「自动探测端口」重扫）",
        })
    else:
        steps.append({
            "name": "hdc 端口",
            "ok": False,
            "detail": f"{target} 无响应，端口上没有服务在监听。鸿蒙的无线调试只有连上 Wi-Fi 才会启动监听，"
                      "请先连 Wi-Fi 拿到端口，再点「自动探测端口」。",
        })
    try:
        out = _hdc_connect(user["id"], target)
        ok = _tconn_ok(out) or target in out
        steps.append({"name": "hdc 连接", "ok": ok, "detail": _zh_hdc(out)})
    except Exception as exc:
        steps.append({"name": "hdc tconn", "ok": False, "detail": str(exc)})
    try:
        rc, out = _hdc(user["id"], ["-t", target, "shell", "echo", "sfa-online"], timeout=30)
        steps.append({"name": "shell 通道", "ok": "sfa-online" in out,
                      "detail": "命令通道正常" if "sfa-online" in out else _zh_hdc(out)})
    except Exception as exc:
        steps.append({"name": "shell 通道", "ok": False, "detail": str(exc)})
    return JSONResponse({"ok": True, "steps": steps})


# ---------- WireGuard 入网（已下线，只保留跳转） ----------
@app.get("/wg.conf")
def wg_conf(request: Request):
    return RedirectResponse("/console?tab=guide&err=WireGuard 接入已取消，请改用 frp", status_code=303)


@app.get("/wg-qr.svg")
def wg_qr(request: Request):
    return RedirectResponse("/console?tab=guide", status_code=303)


# ---------- 种植偏好（对齐桌面端「已保存」行为） ----------
FARM_DEFAULTS = {
    "crop": "blue_tinghai",
    "custom_name": "",
    "minutes": 60,
    "interval_ms": 600,
    "seedbar_scroll_speed": 600,
    "device_batch": True,
    "auto_open": True,
    "auto_recover": True,
    "grid_model_beta": False,
    "auto_orders": False,  # 自动监测并提交花园订单，需在任务选项里显式开启
    "auto_tree": True,     # 每轮收菜/提交订单后检查蒙蒙果树，有星星就领取
    "auto_friends": True,  # 每轮收菜/提交订单后检查好友红点，有申请就逐个批准
    "auto_dex": True,      # 每轮收菜/提交订单后检查图鉴红点，可领的等级奖励点掉
    "auto_wish_once": False,  # 每轮收菜后积分≥888 就许愿一次（默认关）
    "auto_wish_ten": False,   # 每轮收菜后积分≥7999 就许愿十次（默认关）
    "auto_fertilize": False,  # 每轮播种后点作物开肥料条，给作物施肥（默认关）
    "slow": False,
    "friend": False,
    "friend_interval_ms": 100,
    "friend_crop": ALL_FRIEND_CROPS,
    "friend_fast_mode": False,
    "screen_mode": "awake",  # awake 保持常亮 / off 种植时熄屏 / blink 每轮短暂点亮
    "screen_off": False,     # 兼容旧偏好，由 screen_mode 派生
    "keep_awake": True,
    "blink": False,
    "harvest_first": False,  # 先采集好友、再休眠（close_star + friend 同时开）
    "notify_planting_blocked": True,
    "notify_disconnect": True,
    "notify_paused": True,
    "notify_harvest": False,
    "overlay_when_closed": False,
    "close_star": False,
    "device_id": None,
}


def _farm_pref_path(user_id: int) -> Path:
    return config.USER_DATA_ROOT / str(user_id) / "farm_settings.json"


def load_farm_settings(user_id: int) -> dict:
    data = dict(FARM_DEFAULTS)
    path = _farm_pref_path(user_id)
    if path.is_file():
        try:
            data.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            pass
    # 老数据里可能同时开了采集和休眠：没有 harvest_first 就按「二选一」收敛到休眠
    if data.get("close_star") and data.get("friend") and not data.get("harvest_first"):
        data["friend"] = False
    mode = str(data.get("screen_mode") or "").lower()
    if mode not in ("awake", "off", "blink"):
        mode = "off" if data.get("screen_off") else "awake"
        data["screen_mode"] = mode
    data["screen_off"] = mode in ("off", "blink")
    data["blink"] = mode == "blink"
    data["keep_awake"] = mode == "awake"
    # 指定作物必须有样本图；网页端没有录样本的入口，缺样本时回落到「全部作物」，
    # 否则采集每轮都会以「请先录入样本」停住。
    crop = data.get("friend_crop")
    if crop not in (None, "", ALL_FRIEND_CROPS):
        try:
            from friend_harvest import friend_crop_sample_path

            sample = friend_crop_sample_path(config.USER_DATA_ROOT / str(user_id), crop)
            if not sample.is_file():
                data["friend_crop"] = ALL_FRIEND_CROPS
        except Exception:
            data["friend_crop"] = ALL_FRIEND_CROPS
    return data


def _apply_wait_rules(data: dict, patch: dict) -> tuple[dict, str]:
    """等待策略是三选一，屏幕策略也是三选一，这里把互相冲突的勾选纠正掉。

    返回 (新偏好, 给用户的提示)。前端勾选后立刻按返回的 settings 重绘。
    """
    tip = ""
    # 1) 等待策略：采集 / 休眠 / 先采集再休眠
    if patch.get("harvest_first"):
        data["harvest_first"] = True
        data["close_star"] = True
        data["friend"] = True
        tip = "已切到「先采集好友、再休眠」"
    elif "close_star" in patch and patch.get("close_star") and not patch.get("friend"):
        # 点「成熟前休眠」就把「等待时采集好友」关掉，两者二选一
        data["close_star"] = True
        data["friend"] = False
        data["harvest_first"] = False
        tip = "已关闭「等待时采集好友」：它与成熟前休眠二选一；想两样都要就用「先采集好友、再休眠」"
    elif "friend" in patch and patch.get("friend") and not patch.get("close_star"):
        data["friend"] = True
        data["close_star"] = False
        data["harvest_first"] = False
        tip = "已关闭「成熟前休眠」：它与等待时采集好友二选一"
    if not data.get("close_star"):
        data["harvest_first"] = False
    if patch.get("harvest_first") is False and data.get("close_star"):
        data["harvest_first"] = False

    # 2) 屏幕策略：常亮 / 熄屏 / 每轮短暂点亮
    mode = (patch.get("screen_mode") or "").strip().lower()
    if mode in ("awake", "off", "blink"):
        data["screen_mode"] = mode
        data["keep_awake"] = mode == "awake"
        data["screen_off"] = mode in ("off", "blink")
        data["blink"] = mode == "blink"
        tip = {"awake": "手机将保持常亮",
               "off": "手机将在种植时熄屏",
               "blink": "手机将在每轮检查时短暂点亮"}[mode]
    elif "screen_off" in patch and not mode:
        # 老版本前端只发 screen_off 布尔
        if patch.get("screen_off"):
            data.update(screen_mode="off", keep_awake=False, screen_off=True, blink=False)
        else:
            data.update(screen_mode="awake", keep_awake=True, screen_off=False, blink=False)
    return data, tip


def save_farm_settings(user_id: int, patch: dict) -> dict:
    """保存偏好；返回里带 settings 与 tip（前端据此 toast + 重绘）。"""
    data = load_farm_settings(user_id)
    data.update({k: v for k, v in patch.items() if k in FARM_DEFAULTS})
    # 许愿一次 / 十次互斥：前端已经互斥，这里再兜一层，别让旧数据两个都开着
    if data.get("auto_wish_once") and data.get("auto_wish_ten"):
        data["auto_wish_once"] = False
    data, _tip = _apply_wait_rules(data, patch)
    data["_tip"] = _tip
    path = _farm_pref_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in data.items() if not k.startswith("_")}
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    data.update(clean)
    return data


# ---------- 种植任务 ----------
def _begin_farm_task(user: dict, form, resumed: bool = False, resume_at: float = 0.0) -> str | None:
    """按表单（缺省用已保存偏好）启动任务；成功返回 None，失败返回错误文案。"""
    prefs = load_farm_settings(user["id"])

    def pick(name, default, cast=str):
        """表单里没这个字段就用已保存的偏好；有就用表单的值。"""
        if name in form:
            raw = str(form.get(name) or "")
            if raw == "":
                return default
            try:
                return cast(raw)
            except (TypeError, ValueError):
                return default
        saved = prefs.get(name)
        return default if saved is None else saved

    def flag(name):
        if name in form:
            return bool(str(form.get(name) or ""))
        return bool(prefs.get(name))

    device_id = pick("device_id", 0, int)
    crop = pick("crop", prefs.get("crop") or "blue_tinghai")
    custom_name = pick("custom_name", prefs.get("custom_name") or "")
    minutes = float(pick("minutes", prefs.get("minutes") or 60, float))
    interval_ms = float(pick("interval_ms", prefs.get("interval_ms") or 600, float))
    seedbar_scroll_speed = int(pick("seedbar_scroll_speed", prefs.get("seedbar_scroll_speed") or 600, int))
    friend_interval_ms = int(pick("friend_interval_ms", prefs.get("friend_interval_ms") or 100, int))

    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d:
        return "设备不存在，请先在连接向导里绑定手机"
    if not d["hdc_port"]:
        return "请先填写hdc端口"
    try:
        ip = _live_ip(d)
    except Exception as exc:
        return str(exc)

    interval = max(0.05, min(3.0, float(interval_ms) / 1000.0))
    crop_name = (custom_name or "").strip() or crop

    close_star = flag("close_star")
    friend_on = flag("friend")
    harvest_first = bool(flag("harvest_first")) and close_star and friend_on
    # 成熟前休眠必须能自己把元服务拉回来，这里自动带上「自动打开」，不再要求用户手动勾。
    auto_open = flag("auto_open") or close_star
    if close_star and friend_on and not harvest_first:
        # 二选一：只看休眠。想两样都要，用户会勾「先采集好友、再休眠」。
        friend_on = False
    screen_mode = (prefs.get("screen_mode") or "").strip().lower()
    if screen_mode not in ("awake", "off", "blink"):
        screen_mode = "off" if prefs.get("screen_off") else "awake"

    settings = {
        "crop": crop_name,
        "minutes": minutes,
        "interval": interval,
        "device_batch": flag("device_batch"),
        "auto_open": auto_open,
        "auto_recover": flag("auto_recover"),
        "grid_model_beta": flag("grid_model_beta"),
        "auto_orders": flag("auto_orders"),
        "auto_tree": flag("auto_tree"),
        "auto_friends": flag("auto_friends"),
        "auto_dex": flag("auto_dex"),
        "auto_wish_once": flag("auto_wish_once"),
        "auto_wish_ten": flag("auto_wish_ten"),
        "auto_fertilize": flag("auto_fertilize"),
        "friend": friend_on,
        "friend_interval_ms": max(50, min(3000, int(friend_interval_ms))),
        "slow": flag("slow"),
        "overlay_when_closed": False,
        "close_star": close_star,
        "harvest_first": harvest_first,
        "screen_mode": screen_mode,
        "keep_awake": screen_mode == "awake",
        "blink": screen_mode == "blink",
        "screen_off": screen_mode in ("off", "blink"),
        "seedbar_scroll_speed": max(100, min(2000, int(seedbar_scroll_speed))),
    }
    # 许愿一次 / 十次互斥：两个都开着时保留十次，避免语义打架
    if settings["auto_wish_once"] and settings["auto_wish_ten"]:
        settings["auto_wish_once"] = False
    save_farm_settings(user["id"], {
        "crop": crop, "custom_name": custom_name.strip(), "minutes": minutes,
        "interval_ms": interval_ms, "seedbar_scroll_speed": settings["seedbar_scroll_speed"],
        "device_batch": settings["device_batch"], "auto_open": settings["auto_open"],
        "auto_recover": settings["auto_recover"], "grid_model_beta": settings["grid_model_beta"],
        "auto_orders": settings["auto_orders"],
        "auto_tree": settings["auto_tree"],
        "auto_friends": settings["auto_friends"],
        "auto_dex": settings["auto_dex"],
        "auto_wish_once": settings["auto_wish_once"],
        "auto_wish_ten": settings["auto_wish_ten"],
        "auto_fertilize": settings["auto_fertilize"],
        "friend": settings["friend"],
        "friend_interval_ms": settings["friend_interval_ms"], "slow": settings["slow"],
        "overlay_when_closed": settings["overlay_when_closed"], "close_star": settings["close_star"],
        "harvest_first": settings["harvest_first"], "screen_mode": screen_mode,
        "keep_awake": settings["keep_awake"], "blink": settings["blink"],
        "screen_off": settings["screen_off"],
        "device_id": device_id,
    })

    data_dir = config.USER_DATA_ROOT / str(user["id"])
    data_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = _farm_pref_path(user["id"])
    template_name = CROP_PRESETS.get(canonical_crop_name(crop_name), (0, ""))[1]
    seed = Path(config.ASSETS_DIR) / "farm" / template_name if template_name else None
    paths = {"hdc": config.HDC_BIN, "ocr": config.OCR_BIN, "data": data_dir,
             "ip": ip, "seed_template": str(seed) if seed and seed.is_file() else "",
             "endpoint": hdcpool.endpoint_for(user["id"], config.HDC_BIN),
             "prefs": str(prefs_path)}
    try:
        task_manager.start(user["id"], d, settings, paths, resumed=resumed, resume_at=resume_at)
    except ServerBusy as exc:
        return str(exc)
    except Exception as exc:
        return str(exc)
    return None


@app.post("/task/start")
async def task_start(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    wants_json = "application/json" in (request.headers.get("accept") or "")
    err = _begin_farm_task(user, dict(await request.form()))
    if err:
        if wants_json:
            return JSONResponse({"ok": False, "msg": err}, status_code=409)
        return RedirectResponse(f"/console?err={err}", status_code=303)
    if wants_json:
        session = task_manager.get(user["id"])
        return JSONResponse({"ok": True, "state": session.state if session else "starting"})
    return RedirectResponse("/console", status_code=303)


@app.get("/api/capacity")
def api_capacity():
    """当前并发名额：给前端显示「并发 3/8」，也方便直接看服务有没有满。"""
    info = task_manager.capacity()
    info["hdc_channels"] = hdcpool.stats()
    return JSONResponse({"ok": True, **info})


@app.get("/api/farm-settings")
def api_farm_settings(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True, "settings": load_farm_settings(user["id"])})


@app.post("/api/farm-settings")
async def api_save_farm_settings(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    try:
        patch = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求体不是 JSON"})
    if not isinstance(patch, dict):
        return JSONResponse({"ok": False, "msg": "请求体不是对象"})
    saved = save_farm_settings(user["id"], patch)
    session = task_manager.get(user["id"])
    apply = ""
    if session is not None and (getattr(session, "waiting", False)
                                or session.state in ("starting", "running", "stopping")):
        # 运行中的任务会在下一轮开工前自己发现偏好变了并重建，不需要停止再开始。
        apply = "下一轮自动生效"
    return JSONResponse({"ok": True, "settings": saved, "tip": saved.get("_tip") or "",
                         "apply": apply})


@app.post("/task/stop")
def task_stop(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    task_manager.stop(user["id"])
    if "application/json" in (request.headers.get("accept") or ""):
        session = task_manager.get(user["id"])
        return JSONResponse({"ok": True, "state": session.state if session else "stopped"})
    return RedirectResponse("/console", status_code=303)


def _tail_log(user_id: int, limit: int = 300) -> list:
    """任务没在跑的时候也要能看到上一次的日志，不然刷新页面就全空了。"""
    path = config.USER_DATA_ROOT / str(user_id) / "task.log"
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            # 只读尾部 128KB，日志涨到几十 MB 也不会拖慢接口
            if size > 131072:
                fh.seek(size - 131072)
                fh.readline()  # 丢掉被截断的半行
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = [line for line in raw.splitlines() if line.strip()]
    cleaned = lines[-limit:]
    # 落盘的行带日期，网页上只留时间，跟内存里的格式对齐
    return [re.sub(r"^\[\d{4}-\d{2}-\d{2} ", "[", line) for line in cleaned]


@app.get("/api/task")
def task_status(request: Request, limit: int = 300):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    limit = max(20, min(2000, int(limit)))
    session = task_manager.get(user["id"])
    if not session:
        logs = _tail_log(user["id"], limit)
        return JSONResponse({"ok": True, "state": "idle" if not logs else "stopped",
                             "error": "", "logs": logs, "saved": bool(logs)})
    snapshot = session.snapshot()
    snapshot["logs"] = snapshot.get("logs", [])[-limit:]
    snapshot["saved"] = True
    return JSONResponse({"ok": True, **snapshot})


# ---------- 好友采集 / WOL / 通知 ----------
def _user_device(user, *, snapshot=True):
    """按用户当前绑定的手机临时建一个 Device（用于 WOL 检测/配对，不进任务队列）。"""
    d = db.q1("SELECT * FROM devices WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user["id"],))
    if not d:
        raise RuntimeError("还没有绑定手机，先去连接向导绑定")
    if not d["hdc_port"]:
        raise RuntimeError("设备还没填 hdc 端口")
    ip = _live_ip(d)
    endpoint = hdcpool.endpoint_for(user["id"], config.HDC_BIN)
    dev = Device(config.HDC_BIN, config.OCR_BIN, f"{ip}:{int(d['hdc_port'])}",
                 config.USER_DATA_ROOT / str(user["id"]),
                 env=endpoint.env, lock=endpoint.lock, tag=f"-{user['id']}",
                 wol_port=WOL_PORT_BASE + user["id"] % 500)
    dev.connect(snapshot=snapshot)
    return dev


_FRIEND_DEVICES = {}


def _friend_device(user):
    """好友添加要连着跑好几个账号，别每次都新建 hdc 连接（冷启动要 20 多秒）。"""
    cached = _FRIEND_DEVICES.get(user["id"])
    if cached is not None:
        try:
            cached.check_connection(cached.device or cached.address, timeout=5)
            return cached
        except Exception:
            _FRIEND_DEVICES.pop(user["id"], None)
    dev = _user_device(user, snapshot=False)
    _FRIEND_DEVICES[user["id"]] = dev
    return dev


def _job_view(row):
    return {"id": row["id"], "account": row["account"], "status": row["status"],
            "result": row["result"], "tries": row["tries"], "updated_at": row["updated_at"]}


@app.get("/api/friend/jobs")
def api_friend_jobs(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    rows = db.q("SELECT * FROM friend_jobs WHERE user_id=? ORDER BY id", (user["id"],))
    groups = {"pending": [], "error": [], "uncertain": [], "done": []}
    for row in rows:
        groups.setdefault(row["status"], []).append(_job_view(row))
    shared = bool(user.get("share_friends"))
    return JSONResponse({"ok": True, "groups": groups, "total": len(rows),
                         "share_friends": shared})


@app.post("/api/friend/jobs")
async def api_friend_jobs_add(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式不对"}, status_code=400)
    raw = str(body.get("ids") or "")
    rows_in = [item for item in re.split(r"[\s,，;；]+", raw) if item]
    if not rows_in:
        return JSONResponse({"ok": False, "msg": "先填好友 ID"})
    added = 0
    skipped = []
    for account in rows_in[:200]:
        if not re.fullmatch(r"\d{6,14}", account):
            skipped.append(account)
            continue
        exists = db.q1("SELECT id FROM friend_jobs WHERE user_id=? AND account=?",
                       (user["id"], account))
        if exists:
            db.ex("UPDATE friend_jobs SET status='pending', result='', updated_at=? WHERE id=?",
                  (db.now(), exists["id"]))
            added += 1
            continue
        db.ex("INSERT INTO friend_jobs (user_id, account, status, result, tries, updated_at) "
              "VALUES (?,?,'pending','',0,?)", (user["id"], account, db.now()))
        added += 1
    # 同时留在「我的好友」清单里，公共仓库按需沉淀
    for account in rows_in[:200]:
        if re.fullmatch(r"\d{6,14}", account):
            db.ex("INSERT INTO user_friends (user_id, friend_id, note, created_at) "
                  "VALUES (?,?,?,?) ON CONFLICT(user_id, friend_id) DO NOTHING",
                  (user["id"], account, "", db.now()))
    msg = f"已加入 {added} 个"
    if skipped:
        msg += f"，{len(skipped)} 个格式不对已跳过"
    return JSONResponse({"ok": True, "msg": msg, "added": added, "skipped": skipped})


@app.post("/api/friend/jobs/{jid}/run")
def api_friend_job_run(jid: int, request: Request):
    """在手机上真正执行一次加好友；同步返回结果，前端逐个排队调用。"""
    from worker.friend_add import AccountProblem, ConfirmationUncertain, FriendAdder

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    row = db.q1("SELECT * FROM friend_jobs WHERE id=? AND user_id=?", (jid, user["id"]))
    if not row:
        return JSONResponse({"ok": False, "msg": "记录不存在"})
    current = task_manager.get(user["id"])
    if current is not None and current.snapshot().get("state") in ("running", "starting"):
        return JSONResponse({"ok": False, "msg": "种植任务正在占用手机，先暂停再添加好友"})
    status, verdict = "error", ""
    try:
        dev = _friend_device(user)
        verdict = FriendAdder(dev).add(row["account"])
        status = "done"
    except ConfirmationUncertain as exc:
        status, verdict = "uncertain", f"结果待确认：{exc}"
    except AccountProblem as exc:
        status, verdict = "error", f"异常跳过：{exc}"
    except Exception as exc:
        status, verdict = "error", f"异常跳过：{exc}"
    db.ex("UPDATE friend_jobs SET status=?, result=?, tries=tries+1, updated_at=? WHERE id=?",
          (status, verdict[:300], db.now(), jid))
    if status == "done" and user.get("share_friends"):
        db.ex("INSERT INTO friend_pool (friend_id, note, source, created_by, uses, created_at) "
              "VALUES (?,?,?,?,0,?) ON CONFLICT(friend_id) DO NOTHING",
              (row["account"], "好友添加成功", "friend_add", user["id"], db.now()))
    return JSONResponse({"ok": status == "done", "status": status, "result": verdict})


@app.post("/api/friend/jobs/{jid}/reset")
def api_friend_job_reset(jid: int, request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    db.ex("UPDATE friend_jobs SET status='pending', result='', updated_at=? WHERE id=? AND user_id=?",
          (db.now(), jid, user["id"]))
    return JSONResponse({"ok": True, "msg": "已放回待处理"})


@app.delete("/api/friend/jobs/{jid}")
def api_friend_job_del(jid: int, request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    db.ex("DELETE FROM friend_jobs WHERE id=? AND user_id=?", (jid, user["id"]))
    return JSONResponse({"ok": True, "msg": "已删除"})


@app.post("/api/friend/share")
async def api_friend_share(request: Request):
    """共享好友开关：只有打开的账号，加成功的好友才会进公共仓库。"""
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式不对"}, status_code=400)
    on = bool(body.get("on"))
    db.ex("UPDATE users SET share_friends=? WHERE id=?", (1 if on else 0, user["id"]))
    return JSONResponse({"ok": True, "msg": "已开启共享" if on else "已关闭共享"})


def _wol_snapshot(user) -> dict:
    from wol_push import PairingStore
    from douyin_monitor import WolTcp

    data_dir = config.USER_DATA_ROOT / str(user["id"])
    out = {"ok": True, "phone_ok": False, "phone": "", "forward_ok": False, "forward": "",
           "protocol_ok": False, "protocol": "", "paired": False, "paired_phone": "",
           "pair_hint": ""}
    try:
        pairing = PairingStore(data_dir).load()
        out["paired"] = bool(pairing)
        out["paired_phone"] = pairing.target if pairing else ""
    except Exception as exc:
        out["pair_hint"] = f"配对信息读取失败：{exc}"
    if not out["paired"] and not out["pair_hint"]:
        out["pair_hint"] = "未配对：填入手机 WOL 的 32 位密钥"

    dev = None
    try:
        dev = _user_device(user, snapshot=False)
        out["phone_ok"] = True
        out["phone"] = dev.device or dev.address
        port = dev.ensure_wol_forward()
        out["forward_ok"] = True
        out["forward"] = f"tcp:{port} → 手机 {dev.WOL_REMOTE_PORT}"
        tcp = WolTcp(threading.Event(), port=int(port), timeout=4)
        ping = tcp.request("ping")
        ok = bool(ping.get("ok")) and ping.get("protocol") == 2
        out["protocol_ok"] = ok
        out["protocol"] = "protocol 2" if ok else str(ping.get("errorCode") or "不支持安全协议")
    except Exception as exc:
        out["error"] = str(exc)
        if not out["phone"]:
            out["phone"] = str(exc)
        if out["phone_ok"] and not out["protocol_ok"]:
            # 转发通了但手机把连接重置，基本是 WOL 应用不在前台/没开通知服务
            low = str(exc).lower()
            if any(k in low for k in ("reset", "refused", "timed out", "timeout", "回执")):
                out["protocol"] = "未响应（手机端 WOL 应用需在前台）"
    return out


@app.get("/api/wol/status")
def api_wol_status(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "请先登录"}, status_code=401)
    return JSONResponse(_wol_snapshot(user))


@app.post("/api/wol/pair")
async def api_wol_pair(request: Request):
    from wol_notifications import pair_phone

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str((body or {}).get("key") or "").strip().lower()
    if not key:
        return JSONResponse({"ok": False, "msg": "请填写配对密钥"})

    data_dir = config.USER_DATA_ROOT / str(user["id"])
    stop = threading.Event()
    box: dict = {}

    def work():
        try:
            dev = _user_device(user, snapshot=False)
            port = dev.ensure_wol_forward()
            pair_phone(data_dir, dev.hdc, dev.device or "", key, stop,
                       env=getattr(dev, "env", None), local_port=port)
            box["ok"] = True
        except Exception as exc:
            box["error"] = str(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(45)
    if thread.is_alive():
        stop.set()
        return JSONResponse({"ok": False, "msg": "配对超时（45 秒），请确认手机解锁、WOL 在前台后重试"})
    if box.get("ok"):
        return JSONResponse({"ok": True, "msg": "配对成功，手机应开始接收推送"})
    return JSONResponse({"ok": False, "msg": box.get("error") or "配对失败"})


_QR_JOBS: dict = {}
_QR_LOCK = threading.Lock()


def _qr_gc() -> None:
    now = time.time()
    with _QR_LOCK:
        for sid, job in list(_QR_JOBS.items()):
            if now - job["started"] > 900:
                job["stop"].set()
                _QR_JOBS.pop(sid, None)


@app.post("/api/wol/pair/qr/start")
def api_wol_qr_start(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    _qr_gc()
    from wol_qr_pairing import pair_phone_with_qr

    sid = secrets.token_hex(8)
    stop = threading.Event()
    job = {"user": user["id"], "state": "starting", "payload": "", "error": "",
           "stop": stop, "started": time.time(), "mono_deadline": time.monotonic() + 130}
    with _QR_LOCK:
        _QR_JOBS[sid] = job

    def work() -> None:
        try:
            dev = _user_device(user, snapshot=False)
            port = dev.ensure_wol_forward()

            def on_ready(payload, deadline):
                job["payload"] = payload
                job["mono_deadline"] = deadline
                job["state"] = "ready"

            pair_phone_with_qr(config.USER_DATA_ROOT / str(user["id"]), dev.hdc,
                               dev.device or "", stop, on_ready,
                               env=getattr(dev, "env", None), local_port=port, timeout=20)
            job["state"] = "approved"
        except InterruptedError:
            job["state"] = "cancelled"
        except Exception as exc:
            if stop.is_set():
                job["state"] = "cancelled"
            else:
                job["state"] = "failed"
                job["error"] = str(exc)

    threading.Thread(target=work, daemon=True).start()
    return JSONResponse({"ok": True, "sid": sid})


@app.get("/api/wol/pair/qr/{sid}")
def api_wol_qr_status(sid: str, request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    job = _QR_JOBS.get(sid)
    if not job or job["user"] != user["id"]:
        return JSONResponse({"ok": False, "state": "expired", "error": "配对会话已失效，请重新生成"})
    ttl = int(max(0, job["mono_deadline"] - time.monotonic()))
    return JSONResponse({"ok": True, "state": job["state"], "error": job.get("error", ""), "ttl": ttl})


@app.get("/api/wol/pair/qr/{sid}/qr.png")
def api_wol_qr_png(sid: str, request: Request):
    user = current_user(request)
    if not user:
        return Response(status_code=401)
    job = _QR_JOBS.get(sid)
    if not job or job["user"] != user["id"] or not job["payload"]:
        return Response(status_code=404)
    from wol_qr_pairing import qr_image

    buf = io.BytesIO()
    qr_image(job["payload"]).save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/wol/pair/qr/{sid}/cancel")
def api_wol_qr_cancel(sid: str, request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    job = _QR_JOBS.get(sid)
    if job and job["user"] == user["id"]:
        job["stop"].set()
        job["state"] = "cancelled"
    return JSONResponse({"ok": True})


@app.post("/api/wol/unpair")
def api_wol_unpair(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    path = config.USER_DATA_ROOT / str(user["id"]) / "wol_pairing.bin"
    try:
        path.unlink(missing_ok=True)
        return JSONResponse({"ok": True, "msg": "已清除本机配对"})
    except OSError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)})


@app.post("/api/notify/test")
def api_notify_test(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    from . import notify_hub

    rows = db.q("SELECT * FROM notify_channels WHERE user_id=? AND enabled=1 ORDER BY id", (user["id"],))
    if not rows:
        return JSONResponse({"ok": False, "msg": "还没有收件邮箱，先在下面添加一个"})
    sent = []
    for row in rows:
        ok, msg = notify_hub.send(row, "星友助手 · 测试推送", "收到这条说明邮件通道可用。")
        db.ex("UPDATE notify_channels SET last_at=?, last_ok=?, last_msg=? WHERE id=?",
              (db.now(), 1 if ok else 0, msg[:180], row["id"]))
        sent.append(f"{notify_hub.KINDS.get(row['kind'], row['kind'])}：{'成功' if ok else msg}")
    ok_all = all("成功" in item for item in sent)
    return JSONResponse({"ok": ok_all, "msg": "；".join(sent)})


# ---------- 管理员：SMTP ----------
@app.get("/api/admin/smtp")
def api_admin_smtp_get(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员能改发信设置"}, status_code=403)
    return JSONResponse({"ok": True, "config": mailer.settings(), "ready": mailer.configured()})


@app.post("/api/admin/smtp")
async def api_admin_smtp_save(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员能改发信设置"}, status_code=403)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "msg": "请求体不是对象"})
    cfg = mailer.save(body)
    return JSONResponse({"ok": True, "config": cfg, "ready": mailer.configured(),
                         "msg": "已保存，立即生效"})


@app.post("/api/admin/smtp/test")
async def api_admin_smtp_test(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员能发测试邮件"}, status_code=403)
    body = await request.json()
    to = (body.get("to") or user["email"] or "").strip()
    ok, msg = mailer.send(to, "星友助手 · SMTP 测试", "收到这条说明 SMTP 配置可用。")
    return JSONResponse({"ok": ok, "msg": msg if not ok else f"已发送到 {to}"})


# ---------- 视觉模型（作物栏识别） ----------
@app.get("/api/admin/vision")
def api_admin_vision_get(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员能改视觉模型"}, status_code=403)
    import vision_api

    return JSONResponse({"ok": True, "config": vision_api.settings(),
                         "ready": vision_api.configured()})


@app.post("/api/admin/vision")
async def api_admin_vision_save(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员能改视觉模型"}, status_code=403)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "msg": "请求体不是对象"})
    import vision_api

    cfg = vision_api.save(body)
    return JSONResponse({"ok": True, "config": cfg, "ready": vision_api.configured(),
                         "msg": "已保存，下一轮校准生效"})


@app.post("/api/admin/vision/test")
def api_admin_vision_test(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    if not _is_admin(user):
        return JSONResponse({"ok": False, "msg": "只有管理员能测视觉模型"}, status_code=403)
    import vision_api

    ok, msg = vision_api.probe()
    return JSONResponse({"ok": ok, "msg": msg})



# ---------- 外部推送渠道（只保留邮件） ----------
CHANNEL_KINDS = ("email",)
DEFAULT_EVENTS = ["blocked", "disconnect", "paused", "harvest"]


def _ensure_default_email_channel(user):
    """一个账号只有一个收件邮箱：没有就补注册邮箱，多出来的清掉。"""
    rows = db.q("SELECT * FROM notify_channels WHERE user_id=? AND kind='email' ORDER BY id",
                (user["id"],))
    email = (user["email"] if user is not None else "") or ""
    email = email.strip().lower()
    live = [r for r in rows if (r.get("endpoint") or "").strip().lower() == email]
    if live:
        for extra in rows:
            if extra is not live[0]:
                db.ex("DELETE FROM notify_channels WHERE id=?", (extra["id"],))
        return
    if not email:
        return
    if rows:
        db.ex("UPDATE notify_channels SET endpoint=?, enabled=1 WHERE id=?",
              (email, rows[0]["id"]))
        for extra in rows[1:]:
            db.ex("DELETE FROM notify_channels WHERE id=?", (extra["id"],))
        return
    db.ex("INSERT INTO notify_channels (user_id, kind, endpoint, secret, events, enabled, created_at) "
          "VALUES (?,?,?,?,?,1,?)",
          (user["id"], "email", email, "", json.dumps(DEFAULT_EVENTS), db.now()))


@app.get("/api/notify/channels")
def api_notify_channels(request: Request):
    from . import notify_hub

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    rows = db.q("SELECT * FROM notify_channels WHERE user_id=? ORDER BY id", (user["id"],))
    _ensure_default_email_channel(user)
    rows = db.q("SELECT * FROM notify_channels WHERE user_id=? ORDER BY id", (user["id"],))
    items = []
    for row in rows:
        try:
            events = json.loads(row.get("events") or "[]")
        except ValueError:
            events = []
        items.append({
            "id": row["id"],
            "kind": row["kind"],
            "kind_name": notify_hub.KINDS.get(row["kind"], row["kind"]),
            "endpoint": notify_hub.mask(row["endpoint"]),
            "events": events,
            "enabled": bool(row["enabled"]),
            "last_at": row["last_at"],
            "last_ok": bool(row["last_ok"]),
            "last_msg": row["last_msg"],
        })
    return JSONResponse({"ok": True, "items": items, "kinds": notify_hub.KINDS,
                         "events": notify_hub.EVENTS, "user_email": user.get("email") or ""})


@app.post("/api/notify/channels")
async def api_notify_channel_add(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式不对"}, status_code=400)
    kind = str(body.get("kind") or "").strip().lower()
    endpoint = str(body.get("endpoint") or "").strip()
    secret = str(body.get("secret") or "").strip()
    events = body.get("events") or []
    if kind not in CHANNEL_KINDS:
        return JSONResponse({"ok": False, "msg": "现在只支持邮件推送"})
    if kind == "email" and ("@" not in endpoint or "." not in endpoint.split("@")[-1]):
        return JSONResponse({"ok": False, "msg": "收件邮箱格式不正确"})
    events = [e for e in events if e in ("blocked", "disconnect", "paused", "harvest")]
    if kind == "email":
        if db.q1("SELECT id FROM notify_channels WHERE user_id=? AND kind='email'", (user["id"],)):
            return JSONResponse({"ok": False,
                                 "msg": "一个账号只保留一个收件邮箱，换绑请用下面的「换绑邮箱」并验证"})
    count = db.q1("SELECT COUNT(*) AS n FROM notify_channels WHERE user_id=?", (user["id"],))
    if count and count["n"] >= 8:
        return JSONResponse({"ok": False, "msg": "最多 8 个渠道"})
    cid = db.ex("INSERT INTO notify_channels (user_id, kind, endpoint, secret, events, enabled, created_at) "
                "VALUES (?,?,?,?,?,1,?)", (user["id"], kind, endpoint, secret, json.dumps(events), db.now()))
    return JSONResponse({"ok": True, "id": cid, "msg": "已添加"})


@app.post("/api/friend/sample/frame")
def api_friend_sample_frame(request: Request):
    """截一张手机当前画面，供用户在网页上点选目标作物、生成采集样本。"""
    import base64

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        dev = _user_device(user, snapshot=False)
        image = dev.screenshot("friend_sample_src")
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"取手机画面失败：{exc}"})
    data_dir = config.USER_DATA_ROOT / str(user["id"])
    data_dir.mkdir(parents=True, exist_ok=True)
    src = data_dir / "friend_sample_src.png"
    image.save(src)
    width, height = image.size
    small = image.resize((720, int(height * 720 / width)))
    buffer = io.BytesIO()
    small.save(buffer, "JPEG", quality=82)
    return JSONResponse({
        "ok": True, "w": width, "h": height,
        "image": "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode(),
    })


@app.post("/api/friend/sample/save")
async def api_friend_sample_save(request: Request):
    """把用户点选位置周围的成熟作物裁成 36×28 样本，采集作物选择才会真正生效。"""
    from PIL import Image
    import numpy as np

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式不对"}, status_code=400)
    crop = str(body.get("crop") or "").strip()
    if crop not in CROP_PRESETS:
        return JSONResponse({"ok": False, "msg": "先选一个具体作物（不能是「全部作物」）"})
    data_dir = config.USER_DATA_ROOT / str(user["id"])
    src = data_dir / "friend_sample_src.png"
    if not src.is_file():
        return JSONResponse({"ok": False, "msg": "先取一张手机画面"})
    try:
        cx = int(round(float(body.get("x"))))
        cy = int(round(float(body.get("y"))))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "msg": "点击位置无效"})
    with Image.open(src) as image:
        image = image.convert("RGB")
        width, height = image.size
        if not (0 <= cx < width and 0 <= cy < height):
            return JSONResponse({"ok": False, "msg": "点击位置超出画面"})
        box = (cx - 18, cy - 14, cx + 18, cy + 14)
        if box[0] < 0 or box[1] < 0 or box[2] > width or box[3] > height:
            return JSONResponse({"ok": False, "msg": "太靠边了，点作物中心再试"})
        sample = image.crop(box)
    arr = np.asarray(sample)
    if float(arr.std(axis=(0, 1)).max()) < 12:
        return JSONResponse({"ok": False, "msg": "这一小块几乎是纯色，没对准作物，重新点一次"})
    out_dir = data_dir / "friend_crop_templates"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / CROP_PRESETS[crop][1]
    sample.save(target)
    return JSONResponse({"ok": True, "msg": f"已保存「{crop}」的采集样本，下一轮采集生效",
                         "file": target.name})


@app.post("/api/notify/email/code")
async def api_notify_email_code(request: Request):
    """换绑收件邮箱：先给新邮箱发验证码，验证通过才换。"""
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式不对"}, status_code=400)
    email = (body.get("email") or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        return JSONResponse({"ok": False, "msg": "邮箱格式不正确"})
    if email == (user.get("email") or "").strip().lower():
        return JSONResponse({"ok": False, "msg": "这就是当前的收件邮箱"})
    if db.q1("SELECT id FROM users WHERE email=? AND id<>?", (email, user["id"])):
        return JSONResponse({"ok": False, "msg": "该邮箱已被其他账号使用"})
    if not mailer.configured():
        return JSONResponse({"ok": False, "msg": "管理员还没有配置发信邮箱"})
    row = _code_row(email, "rebind")
    now = db.now()
    if row and now - int(row["created_at"]) < 60:
        return JSONResponse({"ok": False, "msg": f"发得太快了，{60 - (now - int(row['created_at']))} 秒后再试"})
    code = f"{secrets.randbelow(900000) + 100000}"
    db.ex(
        "INSERT INTO email_codes(email, code, purpose, expires_at, tries, created_at) "
        "VALUES (?,?,'rebind',?,0,?) "
        "ON CONFLICT(email) DO UPDATE SET code=excluded.code, purpose='rebind', "
        "expires_at=excluded.expires_at, tries=0, created_at=excluded.created_at",
        (email, code, now + 600, now),
    )
    ok, msg = mailer.send_code(email, code)
    if not ok:
        return JSONResponse({"ok": False, "msg": f"发信失败：{msg}"})
    return JSONResponse({"ok": True, "msg": "验证码已发到新邮箱，10 分钟内有效"})


@app.post("/api/notify/email/rebind")
async def api_notify_email_rebind(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求格式不对"}, status_code=400)
    email = (body.get("email") or "").strip().lower()
    code = str(body.get("code") or "").strip()
    if "@" not in email or "." not in email.split("@")[-1]:
        return JSONResponse({"ok": False, "msg": "邮箱格式不正确"})
    if db.q1("SELECT id FROM users WHERE email=? AND id<>?", (email, user["id"])):
        return JSONResponse({"ok": False, "msg": "该邮箱已被其他账号使用"})
    row = _code_row(email, "rebind")
    if not row:
        return JSONResponse({"ok": False, "msg": "请先获取验证码"})
    if int(row["expires_at"]) < db.now():
        return JSONResponse({"ok": False, "msg": "验证码已过期，请重新获取"})
    if int(row["tries"]) >= 6:
        return JSONResponse({"ok": False, "msg": "验证码错误次数过多，请重新获取"})
    if not secrets.compare_digest(str(row["code"]), code):
        db.ex("UPDATE email_codes SET tries = tries + 1 WHERE email = ?", (email,))
        return JSONResponse({"ok": False, "msg": "验证码不正确"})
    db.ex("UPDATE users SET email=? WHERE id=?", (email, user["id"]))
    db.ex("DELETE FROM email_codes WHERE email=?", (email,))
    fresh = db.q1("SELECT * FROM users WHERE id=?", (user["id"],))
    _ensure_default_email_channel(fresh)
    return JSONResponse({"ok": True, "msg": "收件邮箱已换绑，后续推送发到新邮箱"})


@app.post("/api/notify/channels/{cid}/test")
def api_notify_channel_test(cid: int, request: Request):
    from . import notify_hub

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    row = db.q1("SELECT * FROM notify_channels WHERE id=? AND user_id=?", (cid, user["id"]))
    if not row:
        return JSONResponse({"ok": False, "msg": "渠道不存在"})
    ok, msg = notify_hub.send(row, "星友助手 · 测试推送", "收到这条说明渠道可用。")
    db.ex("UPDATE notify_channels SET last_at=?, last_ok=?, last_msg=? WHERE id=?",
          (db.now(), 1 if ok else 0, msg[:180], cid))
    return JSONResponse({"ok": ok, "msg": msg})


@app.delete("/api/notify/channels/{cid}")
def api_notify_channel_del(cid: int, request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    db.ex("DELETE FROM notify_channels WHERE id=? AND user_id=?", (cid, user["id"]))
    return JSONResponse({"ok": True, "msg": "已删除"})


# ---------- 磁盘清理：日志与诊断图 ----------
DIAG_KEEP_FILES = 60          # 每用户最多留 60 个诊断图（含标注图/JSON）
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP_LINES = 2000


def _trim_user_dir(uid_dir: Path) -> dict:
    """裁剪一个用户目录：日志封顶、诊断图只留最近 60 个。返回删了多少字节。"""
    freed = 0
    log = uid_dir / "task.log"
    try:
        if log.is_file() and log.stat().st_size > LOG_MAX_BYTES:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
            tmp = log.with_suffix(".log.tmp")
            tmp.write_text("\n".join(lines[-LOG_KEEP_LINES:]) + "\n", encoding="utf-8")
            before = log.stat().st_size
            tmp.replace(log)
            freed += max(0, before - log.stat().st_size)
    except OSError:
        pass

    diag = uid_dir / "farm_diagnostics"
    if diag.is_dir():
        try:
            files = sorted((f for f in diag.iterdir() if f.is_file()),
                           key=lambda f: f.stat().st_mtime, reverse=True)
            for old in files[DIAG_KEEP_FILES:]:
                try:
                    size = old.stat().st_size
                    old.unlink()
                    freed += size
                except OSError:
                    pass
        except OSError:
            pass

    for pattern in ("*.tmp", "*.bak"):
        for stale in uid_dir.rglob(pattern):
            try:
                freed += stale.stat().st_size
                stale.unlink()
            except OSError:
                pass
    return {"freed": freed}


def _janitor_once() -> int:
    root = config.USER_DATA_ROOT
    total = 0
    if not root.is_dir():
        return 0
    for uid_dir in root.iterdir():
        if uid_dir.is_dir() and uid_dir.name.isdigit():
            total += _trim_user_dir(uid_dir)["freed"]
    return total


def _janitor_loop(interval: int = 6 * 3600) -> None:
    while True:
        try:
            freed = _janitor_once()
            if freed:
                print(f"[janitor] 清理 {freed / 1048576:.1f} MB")
        except Exception as exc:
            print(f"[janitor] 失败：{exc}")
        time.sleep(interval)


@app.on_event("startup")
def _start_janitor() -> None:
    threading.Thread(target=_janitor_loop, name="sfa-janitor", daemon=True).start()


@app.post("/api/storage/cleanup")
def api_storage_cleanup(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    freed = _trim_user_dir(config.USER_DATA_ROOT / str(user["id"]))["freed"]
    return JSONResponse({"ok": True, "freed": freed, "msg": f"已清理 {freed / 1048576:.1f} MB"})


@app.get("/healthz")
def healthz():
    return {"ok": True}



