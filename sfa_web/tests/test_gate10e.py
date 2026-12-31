"""Gate 10E：Web 白屏紧急热修 + App v0.2.12（versionCode 1000013）体验修复与界面精简。

覆盖：
  1. Web 白屏根因：存量用户 disclaimer_version 仍是旧版 → /app/* 被 303 到 /disclaimer，
     disclaimer.html 只定义 block body（已登录只渲染 block content）→ 主内容区空白；
     修复后 /disclaimer 对登录用户渲染完整内容 + 「我已阅读并同意」表单，同意后回到 /app；
  2. CSP：允许 Cloudflare Web Analytics beacon，不拦截边缘注入脚本；仍保持 script-src 不含 unsafe-inline；
  3. 回归拦截：各 /app/* 页面 HTML 非空且含主内容区节点（main/.shell/topbar 3 图标/无 h1/无内联脚本）；
  4. App：SettingsPage 仅纯返回图标 + 移除外观主题 + 底部独立通栏「解除隧道绑定」；
     ConnectTab 右上角设置齿轮左侧新增日/月切换图标（深色太阳 / 浅色月亮）与「在线时长」统计格；
     LogCard 工具栏新增复制图标（pasteboard 写入剪贴板 + Toast 条数）；
     FarmTab 移除「重新检测地块 / 按当前花园状态继续 / 清点订单」三个按钮（Web 端保留）；
  5. 版本 0.2.12 / 1000013、新增 ic_sun/ic_moon/ic_copy 纯 fill SVG、5 项零回归基线、手册同步。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
MEDIA = HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _code(path: Path) -> str:
    """去掉注释后的源码：只校验真实代码，注释里提到被移除的旧文案不算残留。"""
    lines = []
    for line in _text(path).splitlines():
        stripped = line.strip()
        if stripped.startswith(("//", "*", "/*", "*/")):
            continue
        lines.append(line)
    return "\n".join(lines)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text


# ================================================================ 1) Web 白屏根因与修复
def test_disclaimer_template_renders_for_logged_in_user(client, helpers):
    """存量用户免责声明版本旧于当前版本：/app/* 303 到 /disclaimer 后主内容区不能为空。"""
    _register(client, helpers, "g10e-legacy@example.com")
    # 模拟线上存量账号：免责声明版本停留在旧值 '2026-12-15'
    from sfa_web import db

    db.ex("UPDATE users SET disclaimer_version = '2026-12-15' WHERE email = ?",
          ("g10e-legacy@example.com",))
    resp = client.get("/app/status", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/disclaimer"
    page = client.get("/disclaimer")
    assert page.status_code == 200
    html = page.text
    # 已登录用户渲染外壳 + block content：主内容区必须包含免责声明正文与同意表单
    assert 'class="shell"' in html and '<main class="main">' in html
    assert 'class="card legal"' in html
    assert "免责声明" in html and "高权限远程控制" in html
    assert 'action="/disclaimer/ack"' in html and "我已阅读并同意" in html
    assert len(html) > 2000
    # 游客访问 /disclaimer 仍渲染 block body（无侧栏外壳）
    client.post("/logout", follow_redirects=False)
    guest = client.get("/disclaimer")
    assert guest.status_code == 200
    assert 'class="card legal"' in guest.text and "高权限远程控制" in guest.text
    assert 'class="shell"' not in guest.text


def test_disclaimer_ack_returns_to_app_and_unblocks(client, helpers):
    _register(client, helpers, "g10e-ack@example.com")
    from sfa_web import db

    db.ex("UPDATE users SET disclaimer_version = '2026-12-15' WHERE email = ?",
          ("g10e-ack@example.com",))
    page = client.get("/disclaimer").text
    assert 'action="/disclaimer/ack"' in page
    ack = client.post("/disclaimer/ack", follow_redirects=False)
    assert ack.status_code == 303 and ack.headers["location"] == "/app"
    row = db.q1("SELECT disclaimer_version FROM users WHERE email = ?", ("g10e-ack@example.com",))
    assert row["disclaimer_version"] == "v1.0"
    # 同意后 /app/* 不再被重定向到免责声明
    status = client.get("/app/status", follow_redirects=False)
    assert status.status_code == 200
    assert 'id="deviceInfoPanel"' in status.text


def test_csp_allows_cloudflare_beacon_but_no_unsafe_inline_script(client):
    resp = client.get("/login")
    csp = resp.headers.get("content-security-policy", "")
    assert "script-src 'self' https://static.cloudflareinsights.com" in csp
    assert "connect-src 'self' https://cloudflareinsights.com" in csp
    # 仍不允许内联脚本与内联事件
    script_src = csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "unsafe-inline" not in script_src
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "img-src 'self' data:" in csp
    # 所有模板依旧零内联 <script>
    for path in (ROOT / "sfa_web" / "templates").glob("*.html"):
        assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", _text(path)) == [], path.name


def test_all_app_pages_render_main_content(client, helpers):
    _register(client, helpers, "g10e-pages@example.com", bind=True)
    for path in ("/app/onboarding", "/app/status", "/app/farm", "/app/logs", "/app/settings"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 200, f"{path} 状态码 {resp.status_code}"
        html = resp.text
        assert len(html) > 1500, f"{path} HTML 过短"
        assert 'class="shell"' in html and '<main class="main">' in html
        assert html.count('class="icon-btn') >= 3, f"{path} 顶栏缺少 3 个图标按钮"
        assert "<h1" not in html, f"{path} 存在大标题"
        # 主内容区非空：main 与 footer 之间必须存在 panel/section/card 节点
        main = html.split('<main class="main">', 1)[1].split("</main>", 1)[0]
        assert ("<section" in main or 'class="card' in main or 'class="panel' in main), path
        assert 'class="site-foot"' in html and "仅供个人使用" in html
        # Gate 11A：底部「免责声明」改为页内统一弹窗入口（不再跳转 /disclaimer）
        assert 'id="btnDisclaimerFooter"' in html and 'id="siteDisclaimerModal"' in html


# ================================================================ 2) App 设置页与主题迁移
def test_settings_page_back_icon_only_and_no_theme_card():
    src = _code(ETS / "view" / "SettingsPage.ets")
    # 纯返回图标：无文字按钮、无大标题、无 router 依赖
    assert "Text('返回')" not in src and "Text('设置')" not in src
    assert "router." not in src and "replaceUrl" not in src
    # 外观主题整张卡片已删除，相关回调不再存在
    assert "外观主题" not in src and "星穹温室" not in src and "鸿蒙晴昼" not in src
    assert "onThemeChange" not in src and "ThemeStore" not in src
    # 点击热区与即时返回（Gate 10G：去按钮外壳，纯左箭头 + 40×40 热区）
    assert "AppIcon({ kind: 'arrowLeft'" in src
    assert ".width(40)" in src and ".height(40)" in src
    assert ".backgroundColor(Color.Transparent)" in src
    assert ".hitTestBehavior(HitTestMode.Block)" in src
    assert ".onClick(() => { this.onBack(); })" in src


def test_settings_page_unbind_is_bottom_fullwidth_standalone():
    src = _text(ETS / "view" / "SettingsPage.ets")
    assert "Text('解除隧道绑定')" in src
    assert "private confirmUnbind(): void" in src
    assert "AlertDialog.show({" in src and "title: '解除隧道绑定'" in src
    assert "value: '确认解除'" in src and "value: '取消'" in src
    assert "this.onUnbind();" in src
    # Gate 14G：解除隧道绑定移入 Scroll 内容最下方（不再吸底遮挡），全宽 100% 通栏
    idx = src.index("Text('解除隧道绑定')")
    assert idx < src.index(".scrollBar(BarState.Off)")
    seg = src[max(0, idx - 260):idx + 520]
    assert "if (this.bound) {" in seg
    assert ".width('100%')" in seg and ".height(48)" in seg
    assert "borderRadius(Radius.card)" not in seg


def test_index_back_returns_immediately_and_toggles_theme():
    src = _text(ETS / "pages" / "Index.ets")
    # 返回：先关设置页并回连接页，再持久化/重启隧道
    block = src[src.index("private async handleSettingsBack"):src.index("private async syncWindowChrome")]
    assert "this.showSettings = false;" in block and "this.tab = 0;" in block
    assert block.index("this.showSettings = false;") < block.index("await this.persist();")
    assert "if (this.showSettings) {" in src
    # 连接页主题切换
    assert "private async toggleTheme(): Promise<void>" in src
    assert "ThemeStore.prefName()" in src and "next = 'auto'" in src
    assert "onToggleTheme: () => { this.toggleTheme(); }," in src
    assert "themeKey: this.themeKey," in src
    assert "await this.syncWindowChrome();" in src


def test_connect_tab_topbar_sun_moon_left_of_settings_and_online_duration():
    src = _text(ETS / "view" / "ConnectTab.ets")
    # 右上角顺序：扫码（未绑定）→ 日月 → 设置 → 电源
    i_scan = src.index("kind: 'scan'")
    i_theme = src.index("kind: this.themeGlyphKind(),")
    i_settings = src.index("kind: 'settings'")
    i_power = src.index("kind: 'power'")
    assert i_scan < i_theme < i_settings < i_power
    assert "onToggleTheme: () => void = () => {};" in src
    assert "@Prop themeKey: string;" in src
    # Gate 15B：Bento 顺序「在线时长 → 累计副行 → 隧道流量」保持不变
    i_online = src.index("Text('在线时长')")
    i_total = src.index("Text('累计 ' + this.totalDurationText())")
    i_down = src.index("Text('隧道流量')")
    assert i_online < i_total < i_down
    assert "Text(this.sessionDurationText())" in src
    # 实时刷新：监控定时器驱动；Gate 24B 起连接页不再有任务状态倒计时 ticker
    assert "startMonitor()" in src
    assert "startCountdown()" not in src


def test_icons_registry_and_new_fill_only_svgs():
    icons = _text(ETS / "view" / "Icons.ets")
    for token in ("if (this.kind === 'sun')", "if (this.kind === 'moon')", "if (this.kind === 'copy')",
                  "$r('app.media.ic_sun')", "$r('app.media.ic_moon')", "$r('app.media.ic_copy')"):
        assert token in icons, f"Icons.ets 缺少 {token}"
    for name in ("ic_sun.svg", "ic_moon.svg", "ic_copy.svg"):
        content = _text(MEDIA / name)
        assert "fill=" in content, f"{name} 缺少 fill"
        assert "stroke=" not in content, f"{name} 含 stroke"
    # 全部 ic_*.svg 纯 fill（Gate 10G 新增 ic_arrow_left，共 17 个）
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 17, f"ic_*.svg 数量不应少于 17，实际 {len(svgs)}"
    for path in svgs:
        content = _text(path)
        assert "fill=" in content, f"{path.name} 缺少 fill"
        assert "stroke=" not in content, f"{path.name} 出现 stroke"


# ================================================================ 3) App 日志复制 / 种植页精简
def test_logs_copy_icon_uses_pasteboard_and_toast():
    # Gate 10G：三个圆形图标按钮（暂停/继续、复制、清屏）统一移到日志页顶栏右上角
    tab = _text(ETS / "view" / "LogsTab.ets")
    card = _text(ETS / "view" / "LogCard.ets")
    assert "import { AppIcon } from './Icons';" in tab
    assert "this.CircleTool('copy', '复制日志', false, () => { this.copyLogs(); })" in tab
    assert "this.CircleTool(" in tab
    assert "AppIcon({ kind: kind, iconSize: 15" in tab
    assert "Button({ type: ButtonType.Circle })" in tab
    # 复制图标位于暂停/继续与清屏之间
    i_pause = tab.index("this.autoScroll ? 'pause' : 'play'")
    i_copy = tab.index("this.CircleTool('copy'")
    i_clear = tab.index("this.CircleTool('trash'")
    assert i_pause < i_copy < i_clear
    # 日志卡片内部不再放按钮行
    assert "Button(" not in card and "onCopy" not in card and "onToggleScroll" not in card
    assert "import { pasteboard } from '@kit.BasicServicesKit';" in tab
    assert "import { promptAction } from '@kit.ArkUI';" in tab
    assert "pasteboard.createData(pasteboard.MIMETYPE_TEXT_PLAIN, text)" in tab
    assert "pasteboard.getSystemPasteboard()" in tab
    assert "await board.setData(data);" in tab
    assert "'已复制 ' + this.lines.length + ' 条日志'" in tab


def test_farm_tab_removed_three_buttons_web_keeps_them():
    app = _code(ETS / "view" / "FarmTab.ets")
    for gone in ("重新检测地块", "按当前花园状态继续", "清点订单", "countOrders", "restartTask"):
        assert gone not in app, f"FarmTab 仍含已移除项 {gone}"
    # 开始/停止仍保留（Gate 24：一键启停主控 toggleTask + 离线防护）
    assert "await this.api.startTask();" in app and "await this.api.stopTask();" in app
    assert "private async toggleTask(): Promise<void>" in app
    # Gate 12A/12B：Web 端 /app/farm 顶栏瘦身 —— 删除「按当前花园状态继续」与「清点订单」，
    # 「重新检测地块」迁至识别管理页
    web = _template("farm.html")
    assert 'id="btn-count-orders"' not in web and "清点订单" not in web
    assert "按当前花园状态继续" not in web and 'id="btn-resume"' not in web
    assert 'id="btn-redetect"' not in web
    recog = _template("_settings_samples.html")
    assert 'id="btnSampleRedetect"' in recog and "地块识别诊断" in recog


# ================================================================ 4) 版本 / 5 项基线 / 手册
def test_version_0_2_12_bumped():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000013  # Gate 10H 已升至 1000015
    assert app["app"]["versionName"]
    assert app["app"]["icon"] == "$media:app_icon"


def test_zero_regression_baselines():
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest
    keepalive = _text(ETS / "service" / "KeepAlive.ets")
    for token in ("STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS", "avSession.createAVSession",
                  "BG_MODE_AUDIO: string = 'audioPlayback'", "BG_MODE_LOCATION: string = 'location'"):
        assert token in keepalive, f"KeepAlive 基线被破坏：缺少 {token}"
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge
    for path in (HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
                 MEDIA / "app_icon.png"):
        with Image.open(path) as img:
            assert img.size == (1024, 1024) and img.mode == "RGBA"
            px = img.convert("RGBA")
            for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
                assert px.getpixel(xy) == (255, 255, 255, 219)
    assert (ETS / "service" / "AppLifecycle.ets").is_file()
    assert (ETS / "service" / "TunnelWatchdog.ets").is_file()


def test_manuals_synced_for_gate10e():
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 10E", "0.2.12", "1000013", "disclaimer", "block content",
                  "ic_sun", "ic_moon", "ic_copy", "在线时长", "解除隧道绑定"):
        assert token in doc1, f"手册 01 缺少 {token}"
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 10E", "0.2.12", "1000013"):
        assert token in readme, f"手册 README 缺少 {token}"


# ================================================================ 5) 真实服务无头 Chromium 巡检
def _find_playwright_modules() -> Path | None:
    """定位 playwright-core（VM 预装；CI/本地无依赖或无权限时返回 None 跳过真实浏览器用例）。"""
    import os

    candidates = [
        os.environ.get("SFA_PLAYWRIGHT_DIR", ""),
        "/root/sfa-headless",
        "/tmp/pwcheck",
    ]
    for item in candidates:
        if not item:
            continue
        base = Path(item)
        try:
            if (base / "node_modules" / "playwright-core").is_dir():
                return base
        except OSError:
            # CI runner 等非 root 环境无权访问 /root/*：视为不可用
            continue
    return None


def _find_chrome() -> str | None:
    import glob
    import os

    explicit = os.environ.get("SFA_CHROME_PATH", "")
    try:
        if explicit and Path(explicit).is_file():
            return explicit
        hits = sorted(glob.glob("/root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"))
        return hits[-1] if hits else None
    except OSError:
        return None


def test_real_server_headless_chromium_zero_errors(env, client, helpers, tmp_path):
    """真实 uvicorn（含全部中间件与 CSP）下，无头 Chromium 访问 6 个页面零报错且主内容区非空。"""
    import json
    import shutil
    import socket
    import subprocess
    import threading
    import time

    import pytest
    import uvicorn
    from sfa_web import db, security
    from sfa_web.app import create_app

    node = shutil.which("node") or "/usr/local/node22/bin/node"
    pw_base = _find_playwright_modules()
    chrome = _find_chrome()
    if not (node and Path(node).exists() and pw_base and chrome):
        pytest.skip("VM 缺少 node / playwright-core / chromium，跳过真实浏览器巡检")

    _register(client, helpers, "g10e-headless@example.com", bind=True)
    db.ex("UPDATE users SET disclaimer_version = '2026-12-15' WHERE email = ?",
          ("g10e-headless@example.com",))
    user = db.q1("SELECT id, session_ver FROM users WHERE email = ?", ("g10e-headless@example.com",))
    cookie = security.issue_session(int(user["id"]), int(user["session_ver"]))

    # 真实服务：新应用实例 + uvicorn（含 security_headers / 限频 / 全部中间件）
    app = create_app()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(80):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "uvicorn 未启动"

    out_dir = tmp_path / "shots"

    def run_pages(pages):
        cfg = {
            "base": f"http://127.0.0.1:{port}",
            "cookieName": "sfa_session",
            "cookieValue": cookie,
            "cookieDomain": "127.0.0.1",
            "outDir": str(out_dir),
            "chromePath": chrome,
            "requireFrom": str(pw_base / "index.js"),
            "pages": pages,
        }
        proc = subprocess.run(
            [node, str(ROOT / "tools" / "headless" / "page_audit.mjs"), json.dumps(cfg)],
            capture_output=True, text=True, timeout=180, check=False,
        )
        assert proc.returncode == 0, proc.stderr[-800:]
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True
        return {item["path"]: item for item in payload["pages"]}

    try:
        # 阶段一：存量账号（免责声明版本旧）→ /app/* 被守卫 303 到 /disclaimer，
        # 此时免责声明页必须完整渲染正文与同意按钮，而不是空白。
        legacy = run_pages(["/disclaimer"])
        item = legacy["/disclaimer"]
        assert item["status"] == 200, f"HTTP {item['status']}"
        assert item["errors"] == [], f"/disclaimer 存在浏览器报错：{item['errors']}"
        info = item["info"]
        assert info["url"] == "/disclaimer"
        assert "免责声明" in info["title"]
        assert info["mainLen"] > 100, "免责声明页主内容区为空（白屏）"
        assert info["shell"] is True and info["topbarBtns"] >= 3
        assert Path(item["screenshot"]).stat().st_size > 10000

        # 阶段二：同意免责声明后（版本更新为当前），全部 /app/* 页面正常渲染
        db.ex("UPDATE users SET disclaimer_version = ? WHERE email = ?",
              ("v1.0", "g10e-headless@example.com"))
        routes = ["/app/onboarding", "/app/status", "/app/farm", "/app/logs", "/app/settings"]
        pages = run_pages(routes)
        for route in routes:
            item = pages[route]
            assert item["status"] == 200, f"{route} HTTP {item['status']}"
            assert item["errors"] == [], f"{route} 存在浏览器报错：{item['errors']}"
            info = item["info"]
            assert info["url"] == route, f"{route} 被重定向到 {info['url']}"
            assert info["mainLen"] > 0, f"{route} 主内容区为空（白屏）"
            assert info["shell"] is True, f"{route} 缺少侧栏外壳"
            assert info["topbarBtns"] >= 3, f"{route} 右上角图标不足 3 个"
            assert info["h1"] == 0, f"{route} 出现大标题 h1"
            assert Path(item["screenshot"]).stat().st_size > 10000, f"{route} 截图异常"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
