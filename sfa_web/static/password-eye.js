/* Gate 16C：全站密码输入框统一 Apple 风格纯矢量单色眼睛显隐切换。
 *  - 自动接管页面内所有 input[type="password"]（/admin 登录页 + 设置页全部密码框）；
 *  - 闭眼图标（默认密文）↔ 睁眼图标（明文），纯 SVG fill=currentColor，随主题 Token 变色；
 *  - 外置脚本，遵守 CSP script-src 'self'，零内联 / 零外部字体。
 */
(function () {
  'use strict';

  var EYE_CLOSED = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">' +
    '<path fill="currentColor" d="M12 5.5c-4.7 0-8.6 3-10 6.5 1.4 3.5 5.3 6.5 10 6.5s8.6-3 10-6.5c-1.4-3.5-5.3-6.5-10-6.5Zm0 10.8a4.3 4.3 0 1 1 0-8.6 4.3 4.3 0 0 1 0 8.6Zm0-6.9a2.6 2.6 0 1 0 0 5.2 2.6 2.6 0 0 0 0-5.2Z"/>' +
    '<path fill="currentColor" d="M4.2 3.1 2.9 4.4l16.7 16.7 1.3-1.3L4.2 3.1Z"/></svg>';
  var EYE_OPEN = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">' +
    '<path fill="currentColor" d="M12 5.5c-4.7 0-8.6 3-10 6.5 1.4 3.5 5.3 6.5 10 6.5s8.6-3 10-6.5c-1.4-3.5-5.3-6.5-10-6.5Zm0 10.8a4.3 4.3 0 1 1 0-8.6 4.3 4.3 0 0 1 0 8.6Zm0-6.9a2.6 2.6 0 1 0 0 5.2 2.6 2.6 0 0 0 0-5.2Z"/></svg>';

  function enhance(input) {
    if (!input || input.getAttribute('data-pwd-eye') === '1') { return; }
    if (!input.parentNode) { return; }
    input.setAttribute('data-pwd-eye', '1');
    var wrap = document.createElement('span');
    wrap.className = 'pwd-eye-wrap';
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'pwd-eye-btn';
    btn.setAttribute('aria-label', '显示密码');
    btn.setAttribute('title', '显示密码');
    btn.innerHTML = EYE_CLOSED;
    btn.addEventListener('click', function () {
      var reveal = input.type === 'password';
      input.type = reveal ? 'text' : 'password';
      btn.innerHTML = reveal ? EYE_OPEN : EYE_CLOSED;
      btn.setAttribute('aria-label', reveal ? '隐藏密码' : '显示密码');
      btn.setAttribute('title', reveal ? '隐藏密码' : '显示密码');
      btn.classList.toggle('on', reveal);
      try { input.focus(); } catch (e) { /* 忽略 */ }
    });
    wrap.appendChild(btn);
  }

  function scan() {
    var list = document.querySelectorAll('input[type="password"]');
    Array.prototype.forEach.call(list, enhance);
  }

  scan();
  document.addEventListener('DOMContentLoaded', scan);
  // 动态显示的弹窗密码框（视觉模型 / SMTP / AGC 等后续渲染）也能自动挂上眼睛
  if (window.MutationObserver) {
    var mo = new MutationObserver(function () {
      var list = document.querySelectorAll('input[type="password"]:not([data-pwd-eye])');
      if (list.length) { Array.prototype.forEach.call(list, enhance); }
    });
    try { mo.observe(document.documentElement, { childList: true, subtree: true }); } catch (e) { /* 忽略 */ }
  }
})();
