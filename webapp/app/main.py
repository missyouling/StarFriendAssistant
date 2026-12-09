"""星友助手 Web 服务端 —— 注册/登录、Tailscale 密钥签发、设备认领、hdc 连通性检查。"""
import subprocess
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import config, db, tailscale

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
ph = PasswordHasher()

app = FastAPI(title="星友助手")
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, max_age=86400 * 7)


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
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)

    key_row = db.q1(
        "SELECT * FROM auth_keys WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user["id"],)
    )
    mine = db.q("SELECT * FROM devices WHERE user_id = ? ORDER BY id DESC", (user["id"],))
    live = {d["name"]: d for d in tailscale.phone_devices()}
    for d in mine:
        info = live.get(d["node_name"]) or {}
        d["online"] = info.get("online", False)
        d["ip"] = info.get("ip") or d["node_ip"] or ""
        d["live"] = bool(info)

    claimed = {d["node_name"] for d in mine}
    unclaimed = [d for n, d in live.items() if n not in claimed]

    return render(
        request,
        "dashboard.html",
        key=key_row["key_text"] if key_row else None,
        key_time=key_row["created_at"] if key_row else None,
        devices=mine,
        unclaimed=unclaimed,
        tailnet=config.TAILNET_NAME,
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


@app.post("/device/{device_id}/delete")
def delete_device(request: Request, device_id: int):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    db.ex("DELETE FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/api/device/{device_id}/test")
def test_conn(request: Request, device_id: int):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d or not d["hdc_port"]:
        return JSONResponse({"ok": False, "msg": "请先填写 hdc 端口"})
    info = next((x for x in tailscale.phone_devices() if x["name"] == d["node_name"]), None)
    if not info:
        return JSONResponse({"ok": False, "msg": "设备不在线或已离开 tailnet"})
    if not Path(config.HDC_BIN).exists():
        return JSONResponse({"ok": False, "msg": "服务端 hdc 尚未就绪"})
    target = f"{info['ip']}:{d['hdc_port']}"
    try:
        out = subprocess.run(
            [config.HDC_BIN, "tconn", target], capture_output=True, text=True, timeout=20
        )
        ok = "Connect OK" in (out.stdout + out.stderr)
        return JSONResponse({"ok": ok, "msg": (out.stdout + out.stderr).strip()[:300], "target": target})
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"执行失败: {exc}"})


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


@app.get("/healthz")
def healthz():
    return {"ok": True}
