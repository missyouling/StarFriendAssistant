"""Casdoor 客户端：登录/建号走服务端 API，OAuth 仅保留作备用入口。"""
import http.cookiejar
import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

from . import config

ISSUER = (config.CASDOOR_ISSUER or "").rstrip("/")
API_BASE = (config.CASDOOR_API_BASE or ISSUER).rstrip("/")
CLIENT_ID = config.CASDOOR_CLIENT_ID
CLIENT_SECRET = config.CASDOOR_CLIENT_SECRET
REDIRECT_URI = config.CASDOOR_REDIRECT_URI
APP = config.CASDOOR_APP
ORG = config.CASDOOR_ORG
ADMIN_USER = config.CASDOOR_ADMIN_USER
ADMIN_PASSWORD = config.CASDOOR_ADMIN_PASSWORD

TIMEOUT = 15
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")


class CasdoorError(Exception):
    """Casdoor 返回的错误，消息可以直接展示给用户。"""


def configured() -> bool:
    """OAuth 备用入口需要的完整配置。"""
    return bool(ISSUER and CLIENT_ID and CLIENT_SECRET and REDIRECT_URI)


def api_ready() -> bool:
    """站内登录/注册只需要应用和组织。"""
    return bool(ISSUER and APP and ORG)


def _endpoint(path: str) -> str:
    return f"{ISSUER}{path}"


def _opener():
    jar = http.cookiejar.CookieJar()
    return build_opener(HTTPCookieProcessor(jar))


def _json(opener, path: str, data: dict | None = None) -> dict:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
    req = Request(API_BASE + path, data=body, method="POST" if data is not None else "GET", headers={
        "Accept": "application/json",
        "User-Agent": UA,
        **({"Content-Type": "application/json"} if data is not None else {}),
    })
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise CasdoorError(f"Casdoor 返回 {exc.code}：{detail}") from exc
    except (URLError, TimeoutError) as exc:
        raise CasdoorError(f"连不上 Casdoor：{exc}") from exc
    except ValueError as exc:
        raise CasdoorError("Casdoor 返回的不是 JSON") from exc


def login(username: str, password: str) -> dict:
    """用 Casdoor 账号密码登录，返回 Casdoor 用户对象。"""
    if not api_ready():
        raise CasdoorError("管理员还没有配置 Casdoor 登录")
    opener = _opener()
    payload = _json(opener, "/api/login", {
        "application": APP,
        "organization": ORG,
        "username": username,
        "password": password,
        "autoSignin": True,
        "type": "login",
    })
    if payload.get("status") != "ok":
        code = payload.get("code") or ""
        if code in ("wrong-password", "user-not-found"):
            raise CasdoorError("邮箱或密码错误")
        raise CasdoorError(payload.get("msg") or "Casdoor 登录失败")
    uid = str(payload.get("data") or "")
    if not uid:
        raise CasdoorError("Casdoor 没有返回用户")
    account = _json(opener, "/api/get-account?id=" + quote(uid, safe=""))
    user = account.get("data") or {}
    if account.get("status") != "ok" or not user.get("id"):
        raise CasdoorError("Casdoor 账号信息读取失败")
    return user


def _admin_login():
    if not ADMIN_PASSWORD:
        raise CasdoorError("注册服务暂时不可用，请联系管理员")
    opener = _opener()
    payload = _json(opener, "/api/login", {
        "application": "app-built-in",
        "organization": "built-in",
        "username": ADMIN_USER or "admin",
        "password": ADMIN_PASSWORD,
        "autoSignin": True,
        "type": "login",
    })
    if payload.get("status") != "ok":
        raise CasdoorError("Casdoor 管理员登录失败，注册暂时不可用")
    return opener


def find_user_by_email(email: str) -> dict | None:
    """在 SFA 组织里按邮箱找 Casdoor 用户。"""
    email = (email or "").strip().lower()
    if not email:
        return None
    opener = _admin_login()
    payload = _json(opener, f"/api/get-users?owner={quote(ORG, safe='')}&pageSize=1000")
    for item in payload.get("data") or []:
        if str(item.get("email") or "").strip().lower() == email:
            return item
    return None


def add_user(username: str, email: str, display_name: str, password: str) -> dict:
    """用 Casdoor 管理 API 建号；密码由 Casdoor 按组织策略哈希。"""
    if not api_ready():
        raise CasdoorError("注册服务暂时不可用，请联系管理员")
    opener = _admin_login()
    payload = _json(opener, "/api/add-user", {
        "owner": ORG,
        "name": username,
        "displayName": display_name or username,
        "email": email,
        "password": password,
        "signupApplication": APP,
        "emailVerified": True,
        "type": "normal-user",
    })
    if payload.get("status") != "ok":
        msg = str(payload.get("msg") or "")
        low = msg.lower()
        if "already" in low or "exist" in low or "duplicate" in low:
            raise CasdoorError("用户名或邮箱已被注册")
        raise CasdoorError(f"创建账号失败：{msg[:100] or '未知错误'}")
    user_id = quote(f"{ORG}/{username}", safe="")
    found = _json(opener, "/api/get-user?id=" + user_id)
    user = found.get("data") or {}
    if found.get("status") != "ok" or not user.get("id"):
        raise CasdoorError("账号已创建，但读取账号信息失败，请直接登录")
    return user


# ---------- OAuth 备用入口（保留，不再从页面跳转） ----------
def authorize_url(state: str, signup: bool = False) -> str:
    if not configured():
        raise CasdoorError("Casdoor 还没有配置")
    path = "/signup/oauth/authorize" if signup else "/login/oauth/authorize"
    query = urlencode({
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": "openid profile email",
        "state": state,
    })
    return f"{_endpoint(path)}?{query}"


def _post_form(url: str, data: dict) -> dict:
    body = urlencode(data).encode()
    req = Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": UA,
    })
    try:
        with urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise CasdoorError(f"Casdoor 返回 {exc.code}：{detail}") from exc
    except (URLError, TimeoutError) as exc:
        raise CasdoorError(f"连不上 Casdoor：{exc}") from exc
    except ValueError as exc:
        raise CasdoorError("Casdoor 返回的不是 JSON") from exc


def _get_json(url: str, token: str) -> dict:
    req = Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": UA,
    })
    try:
        with urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise CasdoorError(f"Casdoor 返回 {exc.code}：{detail}") from exc
    except (URLError, TimeoutError) as exc:
        raise CasdoorError(f"连不上 Casdoor：{exc}") from exc
    except ValueError as exc:
        raise CasdoorError("Casdoor 返回的不是 JSON") from exc


def exchange(code: str) -> str:
    payload = _post_form(f"{API_BASE}/api/login/oauth/access_token", {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    })
    if payload.get("error"):
        raise CasdoorError(payload.get("error_description") or payload["error"])
    token = payload.get("access_token") or ""
    if not token:
        raise CasdoorError("Casdoor 没有返回 access_token")
    return token


def profile(code: str) -> dict:
    token = exchange(code)
    info = _get_json(f"{API_BASE}/api/userinfo", token)
    if not info.get("sub"):
        raise CasdoorError("Casdoor 没有返回用户标识")
    return info
