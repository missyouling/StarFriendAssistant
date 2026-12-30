"""Gate 10F：2K 高清深空登录页 + 配套注册页 + 免责声明弹窗门面重做。

覆盖：
  1. /login、/register 均 200 且为独立全屏布局（不继承后台侧栏外壳），
     左上角「鸿蒙星空助手」字标 + 透明向日葵 app_icon.png；
  2. 2K 背景：WebP 优先 + JPG 兜底，auth.css 含呼吸缩放动画与 3D 视差变量，
     cosmos.js 为 60fps 无缝粒子层（无起止接缝、visibilitychange 暂停、
     prefers-reduced-motion 降级、DPR 适配）；
  3. 严格 CSP：零内联 <script>、零 onclick=、零外部 CDN；静态资源全部带 ?v= 版本号；
  4. 登录卡/注册卡结构与文案：分段切换、验证码内嵌按钮、全宽主按钮、
     免责声明/赞赏页脚入口、注册强同意默认未勾选；
  5. 邀请码 ?invite= 预填（服务端 + auth.js 兜底）；未勾选注册 400 拦截不变；
  6. 免责声明弹窗：7 条核心声明、上游仓库可点击链接、×/遮罩/Esc 关闭、同意按钮；
  7. 安全响应头与既有 /api/v1/auth 流程不变。
"""
from __future__ import annotations

import re
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "sfa_web" / "static"
TEMPLATES = ROOT / "sfa_web" / "templates"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(STATIC / name)


def _template(name: str) -> str:
    return _text(TEMPLATES / name)


def _register(client, helpers, email: str):
    response, invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    return invite


# ================================================================ 1) 登录/注册页面结构
def test_login_page_renders_fullscreen_cosmos_shell(client):
    resp = client.get("/login")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "登录 · " in html and "<title>登录" in html
    # 独立全屏布局：不使用后台侧栏外壳
    assert 'class="shell"' not in html
    assert '<aside class="rail"' not in html
    assert 'class="auth-stage"' in html and 'class="auth-card"' in html
    # 左上角品牌：透明向日葵图标 + 鸿蒙星空助手字标
    assert 'class="auth-brand"' in html
    assert 'class="auth-brand-logo"' in html
    assert "/static/app_icon.png?v=" in html
    assert "鸿蒙星空助手" in html
    # 2K 背景：WebP 优先、JPG 兜底
    assert "/static/auth_bg_2k.webp?v=" in html
    assert 'type="image/webp"' in html
    assert "/static/auth_bg_2k.jpeg?v=" in html
    # 动效与脚本引用
    assert "/static/auth.css?v=" in html
    assert "/static/cosmos.js?v=" in html
    assert "/static/auth.js?v=" in html
    # 表单要素：邮箱 + 6 位验证码 + 内嵌获取验证码 + 全宽主按钮
    assert 'name="email"' in html and 'name="code"' in html
    assert 'pattern="[0-9]{6}"' in html and 'maxlength="6"' in html
    assert 'class="auth-code-btn"' in html and "获取验证码" in html
    assert 'class="auth-submit"' in html and ">登录</button>" in html
    # 分段切换 登录 / 注册
    assert 'class="auth-tab on" href="/login"' in html
    assert 'class="auth-tab" href="/register"' in html
    # 旧版废话文案已移除
    for gone in ("本系统不设密码", "还没有账号？使用邀请码注册", "登录凭邮箱验证码"):
        assert gone not in html, f"登录页仍残留旧文案 {gone}"


def test_register_page_renders_same_style_shell(client):
    resp = client.get("/register")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'class="auth-stage"' in html and 'class="auth-card"' in html
    assert 'class="shell"' not in html and '<aside class="rail"' not in html
    assert "鸿蒙星空助手" in html
    assert "/static/auth_bg_2k.webp?v=" in html and "/static/auth_bg_2k.jpeg?v=" in html
    assert "/static/cosmos.js?v=" in html and "/static/auth.js?v=" in html
    assert 'class="auth-tab" href="/login"' in html
    assert 'class="auth-tab on" href="/register"' in html
    # 注册字段（Gate 22A-fix5：默认开放注册 → 隐藏邀请码并提示无需邀请码）
    assert 'id="openRegisterNote"' in html and "无需邀请码" in html
    assert 'name="invite"' not in html
    # 开放注册关闭 → 邀请注册模式恢复邀请码必填
    from sfa_web import system_settings

    system_settings.update({"registration_enabled": False})
    invite_html = client.get("/register").text
    assert 'name="invite"' in invite_html and 'id="openRegisterNote"' not in invite_html
    system_settings.update({"registration_enabled": True})
    assert 'name="email"' in html and 'name="code"' in html
    assert 'class="auth-code-btn"' in html and "获取验证码" in html
    assert 'name="agree"' in html and 'id="agreeBox"' in html
    agree_tag = re.search(r'<input[^>]*name="agree"[^>]*>', html).group(0)
    assert "checked" not in agree_tag, "强同意勾选框必须默认未勾选"
    assert 'id="btnDisclaimerOpen"' in html and "《免责声明》" in html
    assert 'class="auth-submit"' in html and "注册并进入" in html
    # 旧版废话文案已移除
    for gone in ("邮箱验证码 + 邀请码注册，登录后按向导接入设备", "已有账号？<a href=\"/\">返回登录</a>"):
        assert gone not in html, f"注册页仍残留旧文案 {gone}"


def test_login_register_no_inline_script_or_handler_and_csp_safe():
    for name in ("login.html", "register.html"):
        body = _template(name)
        inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body)
        assert inline == [], f"{name} 存在被 CSP 拦截的内联脚本: {inline}"
        assert "onclick=" not in body and "onchange=" not in body and "onsubmit=" not in body
        assert "style=" not in body, f"{name} 不应使用内联 style 属性"
        # 严禁加载外部 CDN 资源
        external = re.findall(r'(?:src|href)="(https?://[^"]+)"', body)
        assert external == [], f"{name} 引用了外部资源 {external}"
    # 外置脚本同样无外部依赖
    for js_name in ("auth.js", "cosmos.js"):
        js = _static(js_name)
        assert "http://" not in js and "https://" not in js, f"{js_name} 含外部 URL"


def test_login_register_static_assets_versioned(client):
    for path in ("/login", "/register"):
        body = client.get(path).text
        refs = re.findall(r'(?:href|src|srcset)="(/static/[^"]+)"', body)
        assert refs, f"{path} 未引用任何静态资源"
        for ref in refs:
            assert "?v=" in ref, f"{path} 静态资源缺少版本号：{ref}"


# ================================================================ 2) 2K 背景与动效引擎
def test_auth_background_assets_2k_webp_and_jpeg():
    jpg = STATIC / "auth_bg_2k.jpeg"
    webp = STATIC / "auth_bg_2k.webp"
    assert jpg.is_file() and webp.is_file(), "缺少 2K 背景图（JPG 或 WebP）"
    with Image.open(jpg) as im:
        assert im.size == (2720, 1530)
    with Image.open(webp) as im:
        assert im.size == (2720, 1530), "WebP 必须保持 2720×1530 原分辨率"
        assert im.format == "WEBP"
    # 体积优化：WebP 显著小于 JPG
    assert webp.stat().st_size < jpg.stat().st_size * 0.4
    assert webp.stat().st_size > 50_000, "WebP 过小，疑似压缩过度"


def test_auth_css_has_breathe_parallax_glass_card():
    css = _static("auth.css")
    for token in (
        "object-fit: cover",
        "object-position: 38% center",
        "@keyframes auth-breathe",
        "transform: scale(1.00)",
        "transform: scale(1.035)",
        "36s ease-in-out infinite alternate",
        "var(--px, 0px)",
        "var(--py, 0px)",
        "backdrop-filter: blur(22px) saturate(135%)",
        "-webkit-backdrop-filter: blur(22px) saturate(135%)",
        "rgba(8, 16, 36, 0.56)",
        "rgba(140, 195, 255, 0.22)",
        "width: 392px",
        "prefers-reduced-motion: reduce",
        ".auth-brand",
        ".auth-brand-logo",
        ".auth-brand-name",
        ".auth-card",
        ".auth-tabs",
        ".auth-code-btn",
        ".auth-submit",
        ".auth-modal-mask",
        ".auth-modal",
        "width: min(560px, 100%)",
    ):
        assert token in css, f"auth.css 缺少 {token}"


def test_cosmos_js_seamless_particles_and_perf_guards():
    js = _static("cosmos.js")
    for token in (
        "requestAnimationFrame",
        "devicePixelRatio",
        "visibilitychange",
        "prefers-reduced-motion: reduce",
        "Math.sin(",
        "Math.cos(",
        "createRadialGradient",
        "createLinearGradient",
        "authCosmos",
        "authBgPicture",
        "setProperty('--px'",
        "setProperty('--py'",
        "nextMeteorAt = t + rand(5.0, 9.0)",
        "0.07",
        "Math.max(-10, Math.min(10, nx * 20))",
    ):
        assert token in js, f"cosmos.js 缺少 {token}"
    # 无缝：粒子轨迹使用连续正弦/余弦，不允许用取模回绕制造接缝
    assert "% 1" not in js and "Math.random() * W" not in js
    # 后台暂停必须 cancelAnimationFrame
    assert "cancelAnimationFrame" in js


# ================================================================ 3) 交互脚本与弹窗
def test_auth_js_countdown_invite_prefill_and_modal_controls():
    js = _static("auth.js")
    for token in (
        "/api/v1/email-code",
        "setInterval(tick, 1000)",
        "秒后重试",
        "URLSearchParams",
        "get('invite')",
        "disclaimerModal",
        "btnDisclaimerOpen",
        "btnDisclaimerOpenFoot",
        "btnDisclaimerClose",
        "btnDisclaimerAgree",
        "donateModal",
        "btnDonateOpen",
        "Escape",
        "registerForm",
        "agreeBox",
        "请先阅读并勾选同意《免责声明》",
    ):
        assert token in js, f"auth.js 缺少 {token}"
    # 注册未勾选：前端阻止提交并打开弹窗
    assert "ev.preventDefault()" in js


def test_disclaimer_modal_content_seven_points_and_repo_link(client):
    html = client.get("/register").text
    modal = html[html.index('id="disclaimerModal"'):]
    modal = modal[:modal.index("</div>\n</div>")]
    for token in ("高权限远程控制", "仅限本人合法持有设备", "云端视觉模型", "烧屏风险",
                  "流量费用", "免费公益", "排队延迟", "第三方应用规则", "开源致谢",
                  "https://github.com/weiv123/StarFriendAssistant"):
        assert token in modal, f"免责声明弹窗缺少 {token}"
    assert 'id="btnDisclaimerAgree"' in modal and "我已阅读并同意" in modal
    assert 'id="btnDisclaimerClose"' in modal
    # 登录页同样提供免责声明弹窗（页脚入口）
    login_html = client.get("/login").text
    assert 'id="disclaimerModal"' in login_html
    assert 'id="btnDisclaimerOpen"' in login_html


def test_invite_query_prefill_on_register(client):
    # Gate 22A-fix5：邀请码输入框仅在邀请注册模式（开放注册关闭）展示并预填
    from sfa_web import system_settings

    system_settings.update({"registration_enabled": False})
    html = client.get("/register?invite=abcd1234").text
    assert 'id="invite"' in html
    assert 'value="ABCD1234"' in html, "?invite= 应服务端预填（统一大写）"


# ================================================================ 4) 安全头与注册强同意后端不变
def test_security_headers_and_register_agree_400(client, helpers):
    from sfa_web import admin

    resp = client.get("/login")
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    csp = resp.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp and "script-src 'self'" in csp
    assert "unsafe-inline" not in csp.split("script-src", 1)[1].split(";", 1)[0]

    invite = admin.new_invite()
    email = "g10f-agree@example.com"
    code = helpers.code(client, email, "register")
    # 未勾选免责声明：后端 400 拦截不变
    bad = client.post("/register", data={"email": email, "code": code, "invite": invite},
                      follow_redirects=False)
    assert bad.status_code == 400 and "免责声明" in bad.text
    # 勾选后正常注册并进入 /app
    ok = client.post("/register", data={"email": email, "code": code, "invite": invite,
                                        "agree": "on"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/app"


def test_login_get_returns_200_and_post_flow_unchanged(client, helpers):
    _register(client, helpers, "g10f-login@example.com")
    client.post("/logout", follow_redirects=False)
    assert client.get("/login").status_code == 200
    code = helpers.code(client, "g10f-login@example.com", "login")
    resp = client.post("/login", data={"email": "g10f-login@example.com", "code": code},
                       follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/app"


def test_registration_disabled_copy_on_new_shell(client):
    """Gate 22A-fix5：开放注册关闭 → 仅限邀请码注册（注册页恢复邀请码必填）。"""
    from sfa_web import system_settings

    system_settings.update({"registration_enabled": False})
    login_html = client.get("/login").text
    assert "开放注册已关闭" in login_html
    reg_html = client.get("/register").text
    assert 'name="invite"' in reg_html
    assert 'id="openRegisterNote"' not in reg_html
