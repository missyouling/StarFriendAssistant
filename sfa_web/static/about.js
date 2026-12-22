/* Gate 14H · /about 公开项目介绍页交互：
 *  - 点击任意配图弹出灯箱放大预览（点击空白 / 图片 / Esc / × 关闭）；
 *  - 顶部主题切换（晴昼浅色 ⇄ 暗夜深色），沿用 localStorage `sfa-theme`；
 *  - 外置脚本遵守 CSP script-src 'self'，零内联脚本。
 */
(function () {
  'use strict';

  var root = document.documentElement;

  /* ---------------------------------------------------------------- 灯箱 */
  var box = document.getElementById('aboutLightbox');
  var boxImg = document.getElementById('aboutLightboxImg');
  var boxCap = document.getElementById('aboutLightboxCap');
  var boxClose = document.getElementById('aboutLightboxClose');

  function openLightbox(img) {
    if (!box || !boxImg) { return; }
    var src = img.getAttribute('src') || '';
    if (!src) { return; }
    boxImg.setAttribute('src', src);
    boxImg.setAttribute('alt', img.getAttribute('alt') || '');
    var cap = img.getAttribute('data-lightbox-cap') || img.getAttribute('data-lightbox') || img.getAttribute('alt') || '';
    if (boxCap) { boxCap.textContent = cap; }
    box.hidden = false;
    document.body.classList.add('about-lightbox-open');
  }

  function closeLightbox() {
    if (!box || box.hidden) { return; }
    box.hidden = true;
    document.body.classList.remove('about-lightbox-open');
    if (boxImg) { boxImg.removeAttribute('src'); }
  }

  document.addEventListener('click', function (ev) {
    var t = ev.target;
    if (t && t.tagName === 'IMG' && t.hasAttribute('data-lightbox')) {
      openLightbox(t);
      return;
    }
    if (box && !box.hidden) {
      // 点击遮罩空白、放大的图片或关闭按钮都收起
      if (t === box || t === boxImg || t === boxClose) { closeLightbox(); }
    }
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && box && !box.hidden) { closeLightbox(); }
  });

  /* ---------------------------------------------------------------- 主题切换 */
  var toggle = document.getElementById('aboutThemeToggle');
  var KEY = 'sfa-theme';

  function actual() {
    return root.getAttribute('data-theme') === 'orbital' ? 'orbital' : 'daylight';
  }

  function apply(theme) {
    var next = theme === 'orbital' ? 'orbital' : 'daylight';
    root.setAttribute('data-theme', next);
    root.setAttribute('data-theme-pref', next);
    try { localStorage.setItem(KEY, next); } catch (e) { /* 隐私模式忽略 */ }
    if (toggle) {
      toggle.setAttribute('aria-pressed', String(next === 'orbital'));
      toggle.setAttribute('title', next === 'orbital' ? '切换到晴昼浅色' : '切换到暗夜深色');
    }
  }

  if (toggle) {
    apply(actual());
    toggle.addEventListener('click', function () {
      apply(actual() === 'orbital' ? 'daylight' : 'orbital');
    });
  }
})();
