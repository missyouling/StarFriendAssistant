/* 主题切换：写 localStorage + 更新 aria-pressed。首屏由 base.html 内联脚本处理。 */
(function () {
  var KEY = 'sfa-theme';
  var buttons = document.querySelectorAll('[data-theme-set]');

  function apply(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    try { localStorage.setItem(KEY, theme); } catch (e) { /* 忽略 */ }
    buttons.forEach(function (btn) {
      btn.setAttribute('aria-pressed', String(btn.dataset.themeSet === theme));
    });
  }

  var current = document.documentElement.getAttribute('data-theme') || 'orbital';
  buttons.forEach(function (btn) {
    btn.setAttribute('aria-pressed', String(btn.dataset.themeSet === current));
    btn.addEventListener('click', function () { apply(btn.dataset.themeSet); });
  });
})();
