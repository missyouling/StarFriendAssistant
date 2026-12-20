/* 首屏防闪烁：在样式表之前同步恢复主题（原内联脚本被 CSP script-src 'self' 拦截）。
 * Gate 9A：登录态由服务端按用户设置注入 data-theme-source="user"，以服务端为准（跨设备同步）；
 * 游客页（登录/注册/免责声明）沿用 localStorage 里的上次主题。
 * Gate 11B：三态主题 —— orbital / daylight / auto（自动日夜自适应：06:00~18:59 浅色，19:00~05:59 深色）。
 *   data-theme-pref 保留偏好原值，data-theme 为实际渲染主题。 */
(function () {
  try {
    var root = document.documentElement;
    var source = root.getAttribute('data-theme-source');
    var pref = root.getAttribute('data-theme-pref') || '';
    var t = '';
    if (source !== 'user') {
      try { t = localStorage.getItem('sfa-theme') || ''; } catch (e2) { t = ''; }
      if (t === 'orbital' || t === 'daylight' || t === 'auto') {
        pref = t;
        root.setAttribute('data-theme-pref', t);
      }
    }
    if (pref === 'auto') {
      var hour = new Date().getHours();
      root.setAttribute('data-theme', (hour >= 6 && hour < 19) ? 'daylight' : 'orbital');
    } else if (pref === 'orbital' || pref === 'daylight') {
      root.setAttribute('data-theme', pref);
    }
  } catch (e) { /* 隐私模式禁用 localStorage 时静默降级 */ }
})();
