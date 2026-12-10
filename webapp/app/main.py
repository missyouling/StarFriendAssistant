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
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import config, db, frp, tailscale, wg

# 让 worker 能 import 仓库根目录的 farm.py / page_positions.py
WEBAPP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = WEBAPP_ROOT.parent
for _p in (str(WEBAPP_ROOT), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from worker.runner import ServerBusy  # noqa: E402
from worker.runner import manager as task_manager  # noqa: E402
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
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "index.html")


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return render(request, "register.html", error=None)


@app.post("/register", response_class=HTMLResponse)
def register(request: Request, email: str = Form(...), password: str = Form(...)):
    email = email.strip().lower()
    if len(password) < 8:
        return render(request, "register.html", error="密码至少 8 位")
    if "@" not in email:
        return render(request, "register.html", error="邮箱格式不正确")
    if db.q1("SELECT id FROM users WHERE email = ?", (email,)):
        return render(request, "register.html", error="该邮箱已注册")

    uid = db.ex(
        "INSERT INTO users(email, password_hash, created_at) VALUES (?,?,?)",
        (email, ph.hash(password), db.now()),
    )
    request.session["uid"] = uid
    try:
        key_id, key_text = tailscale.create_phone_key(f"user-{uid} {email}")
        db.ex(
            "INSERT INTO auth_keys(user_id, key_id, key_text, created_at) VALUES (?,?,?,?)",
            (uid, key_id, key_text, db.now()),
        )
    except Exception as exc:  # 密钥签发失败不阻塞注册
        print("create_phone_key failed:", exc)
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html", error=None)


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, email: str = Form(...), password: str = Form(...)):
    row = db.q1("SELECT * FROM users WHERE email = ?", (email.strip().lower(),))
    if not row:
        return render(request, "login.html", error="账号或密码错误")
    try:
        ph.verify(row["password_hash"], password)
    except VerifyMismatchError:
        return render(request, "login.html", error="账号或密码错误")
    request.session["uid"] = row["id"]
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    # 旧的 WireGuard 向导已退役，统一走 frp 向导
    return RedirectResponse("/setup", status_code=303)


def _legacy_dashboard(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)

    key_row = db.q1(
        "SELECT * FROM auth_keys WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user["id"],)
    )
    peer = wg.ensure_peer(user["id"]) if config.WG_ENDPOINT else None
    wg_status = wg.peer_status(peer["pub"]) if peer else {"connected": False, "age": None}

    mine = db.q("SELECT * FROM devices WHERE user_id = ? ORDER BY id DESC", (user["id"],))
    live = {d["name"]: d for d in tailscale.phone_devices()}
    for d in mine:
        if d["node_name"] == WG_NODE and peer:
            d["ip"] = peer["ip"]
            d["online"] = bool(wg_status.get("connected"))
            d["live"] = True
            continue
        info = live.get(d["node_name"]) or {}
        d["online"] = info.get("online", False)
        d["ip"] = info.get("ip") or d["node_ip"] or ""
        d["live"] = bool(info)

    claimed = {d["node_name"] for d in mine}
    unclaimed = [d for n, d in live.items() if n not in claimed]

    crops = sorted(p.stem for p in (Path(config.ASSETS_DIR) / "farm").glob("*.png"))
    return render(
        request,
        "dashboard.html",
        crops=crops,
        wg_ip=peer["ip"] if peer else None,
        wg_pub=peer["pub"] if peer else None,
        wg_server_pub=wg.server_pubkey() if peer else None,
        wg_status=wg_status,
        wg_bound=WG_NODE in claimed,
        wg_endpoint=config.WG_ENDPOINT,
        key=key_row["key_text"] if key_row else None,
        key_time=key_row["created_at"] if key_row else None,
        devices=mine,
        unclaimed=unclaimed,
        tailnet=config.TAILNET_NAME,
    )


def _dash_devices(user_id: int, peer: dict | None, wg_state: dict) -> list[dict]:
    mine = db.q("SELECT * FROM devices WHERE user_id = ? ORDER BY id DESC", (user_id,))
    live = {d["name"]: d for d in tailscale.phone_devices()}
    for d in mine:
        if d["node_name"] == frp.FRP_NODE:
            d["ip"] = d["node_ip"] or "127.0.0.1"
            d["online"] = frp.online(d["hdc_port"] or 0)
            continue
        if d["node_name"] == WG_NODE and peer:
            d["ip"] = peer["ip"]
            d["online"] = bool(wg_state.get("connected"))
            continue
        info = live.get(d["node_name"]) or {}
        d["online"] = info.get("online", False)
        d["ip"] = info.get("ip") or d["node_ip"] or ""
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
    """连接自检通过后的全功能控制台：布局与桌面版对齐（侧栏 + 顶栏 + 底部日志）。"""
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    peer = db.q1("SELECT * FROM wg_peers WHERE user_id = ?", (user["id"],))
    wg_state = wg.peer_status(peer["pub"]) if peer else {"connected": False, "age": None}
    devices = _dash_devices(user["id"], peer, wg_state)
    session = task_manager.get(user["id"])
    tab = (request.query_params.get("tab") or "farm").strip() or "farm"
    if tab == "wol":
        # 电脑唤醒（WOL）已弃用：推送改走群机器人，悬浮窗不再是必需。
        return RedirectResponse("/console", status_code=303)
    return render(
        request,
        "console.html",
        devices=devices,
        wg_ip=peer["ip"] if peer else None,
        wg_status=wg_state,
        crops=[{"name": n, "minutes": m} for n, (m, _f) in CROP_PRESETS.items()],
        friend_crops=list(FRIEND_CROP_CHOICES),
        prefs=load_farm_settings(user["id"]),
        task=session.snapshot() if session else None,
        version=config.VERSION if hasattr(config, "VERSION") else "",
        err=request.query_params.get("err", ""),
        tab=tab,
        user_email=user["email"],
        is_admin=_is_admin(user),
        friends=_my_friends(user["id"]) if tab == "friend" else [],
        pool=_pool_list() if tab == "friend" else [],
        pool_total=_pool_count() if tab == "friend" else 0,
        local_model=_local_model_status(),
        logs=_tail_log(user["id"], 300) if tab == "device" else [],
    )


# ---------- 动作 ----------
@app.post("/key/regenerate")
def regenerate(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    key_id, key_text = tailscale.create_phone_key(f"user-{user['id']} {user['email']}")
    db.ex(
        "INSERT INTO auth_keys(user_id, key_id, key_text, created_at) VALUES (?,?,?,?)",
        (user["id"], key_id, key_text, db.now()),
    )
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/device/claim")
def claim(request: Request, node_name: str = Form(...)):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    info = next((d for d in tailscale.phone_devices() if d["name"] == node_name), None)
    if info:
        db.ex(
            "INSERT OR IGNORE INTO devices(user_id, node_name, node_ip, created_at) VALUES (?,?,?,?)",
            (user["id"], node_name, info["ip"], db.now()),
        )
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/device/{device_id}/port")
def set_port(request: Request, device_id: int, hdc_port: int = Form(...)):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    db.ex(
        "UPDATE devices SET hdc_port = ? WHERE id = ? AND user_id = ?",
        (hdc_port, device_id, user["id"]),
    )
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/device/bind-wg")
def bind_wg(request: Request):
    """把当前账号的 WireGuard 入网设备绑成一台可操作的手机。"""
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not config.WG_ENDPOINT:
        return RedirectResponse("/dashboard?err=服务端未启用WireGuard", status_code=303)
    peer = wg.ensure_peer(user["id"])
    row = db.q1(
        "SELECT * FROM devices WHERE user_id = ? AND node_name = ?", (user["id"], WG_NODE)
    )
    if row:
        db.ex("UPDATE devices SET node_ip = ? WHERE id = ?", (peer["ip"], row["id"]))
    else:
        db.ex(
            "INSERT INTO devices(user_id, node_name, node_ip, created_at) VALUES (?,?,?,?)",
            (user["id"], WG_NODE, peer["ip"], db.now()),
        )
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/device/{device_id}/delete")
def delete_device(request: Request, device_id: int):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    db.ex("DELETE FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    return RedirectResponse("/dashboard", status_code=303)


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


@app.get("/api/wg-status")
def wg_status_api(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    peer = db.q1("SELECT * FROM wg_peers WHERE user_id = ?", (user["id"],))
    if not peer:
        return JSONResponse({"ok": True, "connected": False, "age": None, "ip": None})
    st = wg.peer_status(peer["pub"])
    return JSONResponse({"ok": True, "ip": peer["ip"], **st})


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
    return JSONResponse({"ok": True, "devices": tailscale.phone_devices()})


@app.get("/harmotail-qr.svg")
def harmotail_qr():
    """HarmoTail 下载二维码：现场生成 SVG，不依赖外网 CDN 和图片文件。"""
    import io

    import qrcode
    from qrcode.image.svg import SvgPathImage

    img = qrcode.make(config.HARTAIL_URL, image_factory=SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(
        buf.getvalue(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/wgate-qr.svg")
def wgate_qr():
    """WGate（鸿蒙原生 WireGuard）应用市场详情页二维码。"""
    import qrcode
    from qrcode.image.svg import SvgPathImage

    img = qrcode.make(config.WGATE_URL, image_factory=SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(
        buf.getvalue(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------- hap 远程安装 / 设备自检 ----------
HAP_DIR = Path.home() / ".local/share/sfa/hap"
JOBS: dict[str, dict] = {}


def _live_ip(device_row: dict) -> str:
    """frp 设备固定走 127.0.0.1 上的远程端口；其余回落到 WireGuard / tailnet。"""
    if device_row.get("node_name") == frp.FRP_NODE:
        return device_row.get("node_ip") or "127.0.0.1"
    peer = db.q1("SELECT ip FROM wg_peers WHERE user_id = ?", (device_row["user_id"],))
    if peer:
        return peer["ip"]
    info = next((x for x in tailscale.phone_devices() if x["name"] == device_row["node_name"]), None)
    if not info:
        raise RuntimeError("设备不在线：WireGuard 未连接，tailnet 里也找不到")
    return info["ip"]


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


# ---------- WireGuard 入网 ----------
@app.get("/wg.conf")
def wg_conf(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    peer = wg.ensure_peer(user["id"])
    return Response(
        wg.conf_text(peer),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="sfa-phone.conf"'},
    )


@app.get("/wg-qr.svg")
def wg_qr(request: Request):
    user = current_user(request)
    if not user:
        return Response(status_code=401)
    peer = wg.ensure_peer(user["id"])
    return Response(wg.conf_qr_svg(peer), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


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
    "local_seedbar_model": False,
    "slow": False,
    "friend": False,
    "friend_interval_ms": 100,
    "friend_crop": ALL_FRIEND_CROPS,
    "friend_fast_mode": False,
    "screen_off": False,
    "notify_planting_blocked": True,
    "notify_disconnect": True,
    "notify_paused": False,
    "notify_harvest": True,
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
    return data


def save_farm_settings(user_id: int, patch: dict) -> dict:
    data = load_farm_settings(user_id)
    data.update({k: v for k, v in patch.items() if k in FARM_DEFAULTS})
    path = _farm_pref_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


# ---------- 种植任务 ----------
@app.post("/task/start")
async def task_start(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)

    form = await request.form()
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
        return RedirectResponse("/console?err=设备不存在，请先在连接向导里绑定手机", status_code=303)
    if not d["hdc_port"]:
        return RedirectResponse("/console?err=请先填写hdc端口", status_code=303)
    try:
        ip = _live_ip(d)
    except Exception as exc:
        return RedirectResponse(f"/console?err={exc}", status_code=303)

    interval = max(0.05, min(3.0, float(interval_ms) / 1000.0))
    crop_name = (custom_name or "").strip() or crop

    close_star = flag("close_star")
    friend_on = flag("friend")
    # 成熟前休眠必须能自己把元服务拉回来，这里自动带上「自动打开」，不再要求用户手动勾。
    auto_open = flag("auto_open") or close_star
    if close_star and friend_on:
        # 休眠期间元服务是关掉的，采集好友跑不了：以休眠为准，不阻塞任务启动。
        friend_on = False

    settings = {
        "crop": crop_name,
        "minutes": minutes,
        "interval": interval,
        "device_batch": flag("device_batch"),
        "auto_open": auto_open,
        "auto_recover": flag("auto_recover"),
        "grid_model_beta": flag("grid_model_beta"),
        "local_seedbar_model": flag("local_seedbar_model"),
        "friend": friend_on,
        "friend_interval_ms": max(50, min(3000, int(friend_interval_ms))),
        "slow": flag("slow"),
        "overlay_when_closed": False,
        "close_star": close_star,
        "seedbar_scroll_speed": max(100, min(2000, int(seedbar_scroll_speed))),
    }
    save_farm_settings(user["id"], {
        "crop": crop, "custom_name": custom_name.strip(), "minutes": minutes,
        "interval_ms": interval_ms, "seedbar_scroll_speed": settings["seedbar_scroll_speed"],
        "device_batch": settings["device_batch"], "auto_open": settings["auto_open"],
        "auto_recover": settings["auto_recover"], "grid_model_beta": settings["grid_model_beta"],
        "local_seedbar_model": settings["local_seedbar_model"], "friend": settings["friend"],
        "friend_interval_ms": settings["friend_interval_ms"], "slow": settings["slow"],
        "overlay_when_closed": settings["overlay_when_closed"], "close_star": settings["close_star"],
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
        task_manager.start(user["id"], d, settings, paths)
    except ServerBusy as exc:
        return RedirectResponse(f"/console?err={exc}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/console?err={exc}", status_code=303)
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
    return JSONResponse({"ok": True, "settings": save_farm_settings(user["id"], patch)})


@app.post("/task/stop")
def task_stop(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    task_manager.stop(user["id"])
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
    from wol_notifications import WolGardenAlerts

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
    from . import notify_hub

    rows = db.q("SELECT * FROM notify_channels WHERE user_id=? AND enabled=1 ORDER BY id", (user["id"],))
    if not rows:
        return JSONResponse({"ok": False, "msg": "还没有推送渠道，先在下面添加一个群机器人地址"})
    if rows:
        sent = []
        for row in rows:
            ok, msg = notify_hub.send(row, "星友助手 · 测试推送", "收到这条说明渠道可用。")
            db.ex("UPDATE notify_channels SET last_at=?, last_ok=?, last_msg=? WHERE id=?",
                  (db.now(), 1 if ok else 0, msg[:180], row["id"]))
            sent.append(f"{notify_hub.KINDS.get(row['kind'], row['kind'])}：{'成功' if ok else msg}")
        ok_all = all("成功" in item for item in sent)
        return JSONResponse({"ok": ok_all, "msg": "；".join(sent)})

    data_dir = config.USER_DATA_ROOT / str(user["id"])
    dev = None
    alerts = None
    try:
        dev = _user_device(user)
        alerts = WolGardenAlerts(data_dir, lambda m: print("[notify]", m))
        alerts.bind(dev.hdc, dev.device or "")
        alerts.warn("种植受阻", "网页端测试推送：收到说明推送通道正常。")
        delivered = alerts.flush(40)
        if not delivered:
            return JSONResponse({"ok": False, "msg": "手机未在 40 秒内确认收到，检查 WOL 通知权限与配对"})
        return JSONResponse({"ok": True, "msg": "手机已确认收到测试推送"})
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": str(exc)})
    finally:
        if alerts is not None:
            try:
                alerts.close()
            except Exception:
                pass



# ---------- 外部推送渠道（飞书 / 钉钉 / 企微 / ntfy / Webhook） ----------
CHANNEL_KINDS = ("feishu", "dingtalk", "wecom", "ntfy", "webhook")


@app.get("/api/notify/channels")
def api_notify_channels(request: Request):
    from . import notify_hub

    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "请先登录"}, status_code=401)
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
    return JSONResponse({"ok": True, "items": items, "kinds": notify_hub.KINDS, "events": notify_hub.EVENTS})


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
        return JSONResponse({"ok": False, "msg": "不支持的渠道类型"})
    if not endpoint.lower().startswith(("http://", "https://")):
        return JSONResponse({"ok": False, "msg": "地址要以 http:// 或 https:// 开头"})
    events = [e for e in events if e in ("blocked", "disconnect", "paused", "harvest")]
    count = db.q1("SELECT COUNT(*) AS n FROM notify_channels WHERE user_id=?", (user["id"],))
    if count and count["n"] >= 8:
        return JSONResponse({"ok": False, "msg": "最多 8 个渠道"})
    cid = db.ex("INSERT INTO notify_channels (user_id, kind, endpoint, secret, events, enabled, created_at) "
                "VALUES (?,?,?,?,?,1,?)", (user["id"], kind, endpoint, secret, json.dumps(events), db.now()))
    return JSONResponse({"ok": True, "id": cid, "msg": "已添加"})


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



