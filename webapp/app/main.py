"""星友助手 Web 服务端 —— 注册/登录、手机入网（WireGuard）、设备绑定、hdc 连通性检查。"""
import io
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import config, db, tailscale, wg

# 让 worker 能 import 仓库根目录的 farm.py / page_positions.py
WEBAPP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = WEBAPP_ROOT.parent
for _p in (str(WEBAPP_ROOT), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from worker.runner import manager as task_manager  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
ph = PasswordHasher()

# WireGuard 入网的设备在 devices 表里用这个固定 node_name 标记
WG_NODE = "wireguard"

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
        out = subprocess.run(
            [config.HDC_BIN, "tconn", target], capture_output=True, text=True, timeout=20
        )
        ok = "Connect OK" in (out.stdout + out.stderr)
        return JSONResponse({"ok": ok, "msg": (out.stdout + out.stderr).strip()[:300], "target": target})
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

        dev = Device(
            config.HDC_BIN,
            config.OCR_BIN,
            f"{_live_ip(d)}:{d['hdc_port'] or 0}",
            config.USER_DATA_ROOT / str(user["id"]),
        )
        dev.connect()
        im = dev.screenshot("web-preview")
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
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
    """优先用 WireGuard 分配的地址，没有则回落到 tailnet。"""
    peer = db.q1("SELECT ip FROM wg_peers WHERE user_id = ?", (device_row["user_id"],))
    if peer:
        return peer["ip"]
    info = next((x for x in tailscale.phone_devices() if x["name"] == device_row["node_name"]), None)
    if not info:
        raise RuntimeError("设备不在线：WireGuard 未连接，tailnet 里也找不到")
    return info["ip"]


def _hdc(args: list[str], timeout: int = 60) -> tuple[int, str]:
    p = subprocess.run(
        [config.HDC_BIN] + args, capture_output=True, text=True, timeout=timeout,
        encoding="utf-8", errors="replace",
    )
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def _install_worker(job_id: str, target: str, hap_path: str) -> None:
    job = JOBS[job_id]

    def log(msg: str) -> None:
        job["log"].append(msg)

    try:
        job["state"] = "running"
        log(f"目标设备 {target}")
        log("1/3 建立 hdc TCP 连接…")
        rc, out = _hdc(["tconn", target], timeout=30)
        log(f"    {out or '无输出'}")
        if "Connect OK" not in out and "connected" not in out.lower():
            raise RuntimeError(f"hdc tconn 失败：{out or '无输出'}")

        log("2/3 校验目标…")
        rc, out = _hdc(["-t", target, "shell", "echo", "sfa-online"], timeout=30)
        log(f"    {out or '无输出'}")
        if "sfa-online" not in out:
            raise RuntimeError("设备无响应 hdc shell")

        log(f"3/3 安装 {Path(hap_path).name}（{Path(hap_path).stat().st_size / 1048576:.1f} MB）…")
        rc, out = _hdc(["-t", target, "install", "-r", hap_path], timeout=900)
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
    JOBS[job_id] = {"state": "queued", "log": [], "started": db.now(), "name": name}
    threading.Thread(target=_install_worker, args=(job_id, target, str(dest)), daemon=True).start()
    return JSONResponse({"ok": True, "job": job_id})


@app.get("/api/job/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return JSONResponse({"ok": False, "msg": "任务不存在"})
    return JSONResponse({"ok": True, "state": job["state"], "log": job["log"]})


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
    if not d["hdc_port"]:
        steps.append({"name": "hdc 端口", "ok": False, "detail": "未填写无线调试端口"})
        return JSONResponse({"ok": True, "steps": steps})
    target = f"{ip}:{d['hdc_port']}"
    steps.append({"name": "hdc 端口", "ok": True, "detail": target})
    try:
        rc, out = _hdc(["tconn", target], timeout=30)
        steps.append({"name": "hdc tconn", "ok": "Connect OK" in out, "detail": out or "无输出"})
    except Exception as exc:
        steps.append({"name": "hdc tconn", "ok": False, "detail": str(exc)})
    try:
        rc, out = _hdc(["-t", target, "shell", "echo", "sfa-online"], timeout=30)
        steps.append({"name": "shell 通道", "ok": "sfa-online" in out, "detail": out[:200]})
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


# ---------- 种植任务 ----------
@app.post("/task/start")
def task_start(request: Request, device_id: int = Form(...), crop: str = Form("blue_tinghai"),
               minutes: float = Form(60), interval: float = Form(0.6),
               friend: str = Form(""), slow: str = Form("")):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    d = db.q1("SELECT * FROM devices WHERE id = ? AND user_id = ?", (device_id, user["id"]))
    if not d:
        return RedirectResponse("/dashboard?err=设备不存在", status_code=303)
    if not d["hdc_port"]:
        return RedirectResponse("/dashboard?err=请先填写hdc端口", status_code=303)
    try:
        ip = _live_ip(d)
    except Exception as exc:
        return RedirectResponse(f"/dashboard?err={exc}", status_code=303)

    data_dir = config.USER_DATA_ROOT / str(user["id"])
    data_dir.mkdir(parents=True, exist_ok=True)
    seed = Path(config.ASSETS_DIR) / "farm" / f"{crop}.png"
    settings = {"crop": crop, "minutes": minutes, "interval": interval,
                "friend": bool(friend), "slow": bool(slow)}
    paths = {"hdc": config.HDC_BIN, "ocr": config.OCR_BIN, "data": data_dir,
             "ip": ip, "seed_template": str(seed) if seed.is_file() else ""}
    try:
        task_manager.start(user["id"], d, settings, paths)
    except Exception as exc:
        return RedirectResponse(f"/dashboard?err={exc}", status_code=303)
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/task/stop")
def task_stop(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    task_manager.stop(user["id"])
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/api/task")
def task_status(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    session = task_manager.get(user["id"])
    if not session:
        return JSONResponse({"ok": True, "state": "idle", "logs": []})
    return JSONResponse({"ok": True, **session.snapshot()})


@app.get("/healthz")
def healthz():
    return {"ok": True}



