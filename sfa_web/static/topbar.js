/* 极简顶栏：单按钮双主题切换（星穹温室 ↔ 鸿蒙晴昼），与 App 双主题一致。
 * 外置脚本，遵守 CSP script-src 'self'；首屏防闪烁由 theme-boot.js 负责。
 * 顶栏不再承载任何状态胶囊（在线/活动/业务全部回归「服务状态」页内）。
 */
(function () {
  'use strict';

  var KEY = 'sfa-theme';
  var NAMES = { orbital: '星穹温室', daylight: '鸿蒙晴昼' };
  var root = document.documentElement;
  var btn = document.querySelector('[data-theme-toggle]');
  var label = document.getElementById('themeToggleLabel');

  function current() {
    return root.getAttribute('data-theme') === 'daylight' ? 'daylight' : 'orbital';
  }

  function other(theme) {
    return theme === 'daylight' ? 'orbital' : 'daylight';
  }

  function paint(theme) {
    var next = other(theme);
    if (btn) {
      btn.setAttribute('title', '切换到' + NAMES[next]);
      btn.setAttribute('aria-label',
        '当前主题 ' + NAMES[theme] + '，点击切换到' + NAMES[next]);
      btn.setAttribute('aria-pressed', String(theme === 'daylight'));
    }
    if (label) { label.textContent = NAMES[theme]; }
  }

  function apply(theme) {
    root.setAttribute('data-theme', theme);
    try { localStorage.setItem(KEY, theme); } catch (e) { /* 隐私模式忽略 */ }
    paint(theme);
    try {
      document.dispatchEvent(new CustomEvent('sfa-theme-change', { detail: { theme: theme } }));
    } catch (e) { /* 旧浏览器忽略 */ }
  }

  paint(current());
  if (btn) {
    btn.addEventListener('click', function () { apply(other(current())); });
  }
})();
