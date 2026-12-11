"""配置：优先读环境变量，其次读 ~/.config/sfa/secrets.env"""
import os
from pathlib import Path

SECRETS = Path(os.environ.get("SFA_SECRETS", str(Path.home() / ".config/sfa/secrets.env")))


def _load_secrets() -> None:
    if not SECRETS.exists():
        return
    for line in SECRETS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_secrets()

TAILSCALE_API_KEY = os.environ.get("TAILSCALE_API_KEY", "")
TAILSCALE_TAILNET = os.environ.get("TAILSCALE_TAILNET", "-") or "-"
PHONE_TAG = os.environ.get("TAILSCALE_TAG", "tag:phone")
TAILNET_NAME = os.environ.get("TAILNET_NAME", "arm-game.tailea6ed.ts.net")

# frp 内网穿透（主线方案：手机侧 frpc 主动外连，云端本地端口直连）
FRP_SERVER = os.environ.get("SFA_FRP_SERVER", "129.225.138.42")
FRP_APP_HINT = os.environ.get("SFA_FRP_APP_HINT", "frp助手")

# 好友仓库管理员（逗号分隔的注册邮箱）
ADMIN_EMAILS = os.environ.get("SFA_ADMIN_EMAILS", "86756610@qq.com")

SECRET_KEY = os.environ.get("SFA_SECRET_KEY", "dev-change-me")
DB_PATH = os.environ.get("SFA_DB", str(Path.home() / ".local/share/sfa/sfa.db"))
HDC_BIN = os.environ.get("SFA_HDC", "/opt/sfa/bin/hdc")

# Casdoor 身份服务：注册、登录都走 auth.mozuiapp.com
CASDOOR_ISSUER = os.environ.get("SFA_CASDOOR_ISSUER", "https://auth.mozuiapp.com")
CASDOOR_CLIENT_ID = os.environ.get("SFA_CASDOOR_CLIENT_ID", "")
CASDOOR_CLIENT_SECRET = os.environ.get("SFA_CASDOOR_CLIENT_SECRET", "")
CASDOOR_REDIRECT_URI = os.environ.get(
    "SFA_CASDOOR_REDIRECT_URI", "http://129.225.138.42:8100/auth/casdoor/callback"
)
# 服务端换 token / 取用户信息可走本机，避开 Cloudflare 对脚本请求的拦截；留空则用 issuer
CASDOOR_API_BASE = os.environ.get("SFA_CASDOOR_API_BASE", "")
CASDOOR_APP = os.environ.get("SFA_CASDOOR_APP", "app-sfa")
CASDOOR_ORG = os.environ.get("SFA_CASDOOR_ORG", "sfa")
# 站内注册建号用的 Casdoor 管理账号（只在本机 API 使用）
CASDOOR_ADMIN_USER = os.environ.get("SFA_CASDOOR_ADMIN_USER", "admin")
CASDOOR_ADMIN_PASSWORD = os.environ.get("SFA_CASDOOR_ADMIN_PASSWORD", "")

# 手机端 Tailscale 客户端（HarmoTail）下载地址，页面二维码指向它
HARTAIL_URL = os.environ.get("HARTAIL_URL", "https://file.mozuiapp.com/f/sgvnfno53l")

# 服务端 OCR 与素材根目录
OCR_BIN = os.environ.get("SFA_OCR", "/usr/bin/tesseract")
ASSETS_DIR = os.environ.get("SFA_ASSETS", str(Path.home() / "sfa" / "assets"))
USER_DATA_ROOT = Path(os.environ.get("SFA_USERS", str(Path.home() / ".local/share/sfa/users")))


# WireGuard 入网（服务端 wg0，手机侧只需导入 conf/扫码）
WG_ENDPOINT = os.environ.get("SFA_WG_ENDPOINT", "129.225.138.42:51820")

# 鸿蒙原生 WireGuard 客户端 WGate（维门），华为应用市场已上架
WGATE_URL = os.environ.get(
    "WGATE_URL", "https://appgallery.huawei.com/app/detail?id=com.wgate.app"
)
# 备用：安卓版 WireGuard 官方 APK（在卓易通里装）
ANDROID_WG_URL = os.environ.get("ANDROID_WG_URL", "https://download.wireguard.com/android-client/")
