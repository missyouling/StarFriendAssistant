/* 首屏防闪烁：在样式表之前同步恢复主题（原内联脚本被 CSP script-src 'self' 拦截）。 */
(function () {
  try {
    var t = localStorage.getItem('sfa-theme');
    if (t !== 'orbital' && t !== 'daylight') { t = 'orbital'; }
    document.documentElement.setAttribute('data-theme', t);
  } catch (e) { /* 隐私模式禁用 localStorage 时静默降级 */ }
})();
