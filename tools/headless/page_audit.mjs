// Gate 10E 真实服务无头 Chromium 页面巡检：
// 访问游客页与登录后 /app/* 页面，收集 console.error / pageerror / CSP violation / HTTP 4xx-5xx，
// 返回每个页面的标题、主内容区文本长度、顶栏图标按钮数量，并保存整页截图。
//
// 用法（由 pytest test_gate10e.py 通过 subprocess 调用）：
//   node page_audit.mjs '<json 配置>'
// 配置字段：base, cookieName, cookieValue, pages[], outDir, chromePath
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";

const cfg = JSON.parse(process.argv[2] || "{}");
const require = createRequire(cfg.requireFrom || import.meta.url);
const { chromium } = require("playwright-core");

const BASE = cfg.base;
const OUT = cfg.outDir || "/tmp";
const pages = cfg.pages || [];
fs.mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({
  executablePath: cfg.chromePath,
  args: ["--no-sandbox", "--disable-dev-shm-usage"],
});
const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
if (cfg.cookieName && cfg.cookieValue) {
  await context.addCookies([{
    name: cfg.cookieName,
    value: cfg.cookieValue,
    domain: cfg.cookieDomain || "127.0.0.1",
    path: "/",
    httpOnly: true,
    secure: false,
    sameSite: "Lax",
  }]);
}

const results = [];
for (const item of pages) {
  const route = typeof item === "string" ? item : item.path;
  const page = await context.newPage();
  const errors = [];
  page.on("console", (m) => {
    if (m.type() === "error") {
      errors.push({ kind: "console.error", text: m.text() });
    }
  });
  page.on("pageerror", (e) => {
    errors.push({ kind: "pageerror", text: String(e) });
  });
  // 在页面脚本执行前注册 CSP 违规监听
  await page.addInitScript(() => {
    window.__cspViolations = [];
    document.addEventListener("securitypolicyviolation", (ev) => {
      window.__cspViolations.push({
        directive: ev.violatedDirective,
        blockedURI: ev.blockedURI,
        source: ev.sourceFile || "",
      });
    });
  });
  let status = 0;
  try {
    const resp = await page.goto(BASE + route, { waitUntil: "domcontentloaded", timeout: 30000 });
    status = resp ? resp.status() : 0;
    await page.waitForTimeout(1200);
  } catch (e) {
    errors.push({ kind: "navigation", text: String(e) });
  }
  let info = {};
  try {
    info = await page.evaluate(() => {
      const main = document.querySelector("main");
      const bodyText = (document.body && document.body.innerText || "").trim();
      return {
        url: location.pathname,
        title: document.title,
        mainLen: (main && main.innerText || "").trim().length,
        shell: !!document.querySelector(".shell"),
        topbarBtns: document.querySelectorAll(".topbar .icon-btn").length,
        h1: document.querySelectorAll("h1").length,
        bodyLen: bodyText.length,
        csp: (window.__cspViolations || []),
      };
    });
  } catch (e) {
    errors.push({ kind: "evaluate", text: String(e) });
  }
  for (const v of (info.csp || [])) {
    errors.push({ kind: "csp", text: JSON.stringify(v) });
  }
  delete info.csp;
  const shot = path.join(OUT, "page_" + route.replace(/[^a-zA-Z0-9]+/g, "_") + ".png");
  try {
    await page.screenshot({ path: shot, fullPage: true });
  } catch (e) {
    // 截图失败不影响错误统计
  }
  results.push({ path: route, status, info, errors, screenshot: shot });
  await page.close();
}

await browser.close();
console.log(JSON.stringify({ ok: true, pages: results }, null, 1));
