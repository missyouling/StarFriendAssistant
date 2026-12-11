"""Casdoor OIDC 客户端：注册和登录都交给 auth.mozuiapp.com，SFA 只做本地账号映射。"""
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import config

ISSUER = (config.CASDOOR_ISSUER or "").rstrip("/")
API_BASE = (config.CASDOOR_API_BASE or ISSUER).rstrip("/")
CLIENT_ID = config.CASDOOR_CLIENT_ID
CLIENT_SECRET = config.CASDOOR_CLIENT_SECRET
REDIRECT_URI = config.CASDOOR_REDIRECT_URI

TIMEOUT = 15
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")


class CasdoorError(Exception):
    """Casdoor 返回的错误，消息可以直接展示给用户。"""


def configured() -> bool:
    return bool(ISSUER and CLIENT_ID and CLIENT_SECRET and REDIRECT_URI)


def _endpoint(path: str) -> str:
    return f"{ISSUER}{path}"


def _api(path: str) -> str:
    return f"{API_BASE}{path}"


def authorize_url(state: str, signup: bool = False) -> str:
    """拼授权地址；signup=True 走 Casdoor 的注册入口，注册完同样带 code 回来。"""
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
    """授权码换 access_token。"""
    payload = _post_form(_api("/api/login/oauth/access_token"), {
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
    """授权码 → 用户信息；至少带 sub 和 email。"""
    token = exchange(code)
    info = _get_json(_api("/api/userinfo"), token)
    if not info.get("sub"):
        raise CasdoorError("Casdoor 没有返回用户标识")
    return info
