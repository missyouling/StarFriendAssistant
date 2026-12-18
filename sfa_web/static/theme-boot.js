/* 首屏防闪烁：在样式表之前同步恢复主题（原内联脚本被 CSP script-src 'self' 拦截）。
 * Gate 9A：登录态由服务端按用户设置注入 data-theme-source="user"，以服务端为准（跨设备同步）；
 * 游客页（登录/注册/免责声明）沿用 localStorage 里的上次主题。 */
(function () {
  try {
    var root = document.documentElement;
    if (root.getAttribute('data-theme-source') === 'user') { return; }
    var t = localStorage.getItem('sfa-theme');
    if (t === 'orbital' || t === 'daylight') {
      root.setAttribute('data-theme', t);
    }
  } catch (e) { /* 隐私模式禁用 localStorage 时静默降级 */ }
})();
