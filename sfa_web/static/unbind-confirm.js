/* Gate 10H：Web 全部「解除绑定」入口统一页内二次确认弹窗。
 * 任何带 data-confirm-unbind 的表单提交前先弹出 #unbindConfirmModal：
 *   - 点击「取消」/ × / 遮罩 / Esc：关闭弹窗，绝不发请求；
 *   - 仅点击「确认解除」才放行原始提交（或调用 form.submit()）。
 * 外置脚本，遵守 CSP script-src 'self'。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var modal = $('unbindConfirmModal');
  // Gate 16C：同时接管「解除绑定」与「重新扫码绑定」两类表单
  var forms = document.querySelectorAll('form[data-confirm-unbind], form[data-confirm-rebind]');
  if (!forms.length) { return; }
  if (!modal) {
    // 弹窗缺失时兜底：阻止直接提交，避免误触即解绑
    forms.forEach(function (form) {
      form.addEventListener('submit', function (ev) {
        ev.preventDefault();
      });
    });
    return;
  }

  var pending = null;
  var btnCancel = $('btnUnbindCancel');
  var btnCancelX = $('btnUnbindCancelX');
  var btnConfirm = $('btnUnbindConfirm');

  var titleEl = $('unbindConfirmTitle');
  var textEl = modal ? modal.querySelector('.unbind-confirm-text') : null;
  var defaultTitle = titleEl ? titleEl.textContent : '';
  var defaultText = textEl ? textEl.textContent : '';
  var defaultConfirm = btnConfirm ? btnConfirm.textContent : '';

  function open(form) {
    pending = form;
    var rebind = form.hasAttribute('data-confirm-rebind');
    var boundChannel = form.getAttribute('data-channel') || '';
    if (titleEl) { titleEl.textContent = rebind ? '重新扫码绑定' : defaultTitle; }
    if (textEl) {
      if (rebind && boundChannel === 'frp') {
        textEl.textContent = '当前已绑定「通道 B · frp助手」，切换到「通道 A · 星空助手」将先解绑原通道并中断现有隧道，确认继续吗？';
      } else if (rebind) {
        textEl.textContent = '将立即作废旧手机凭证并生成新的绑定二维码，扫码后旧连接失效、自动种植暂停，是否继续？';
      } else {
        textEl.textContent = defaultText;
      }
    }
    if (btnConfirm) { btnConfirm.textContent = rebind ? '确认重新绑定' : defaultConfirm; }
    modal.hidden = false;
    if (btnCancel) { btnCancel.focus(); }
  }

  function close() {
    pending = null;
    modal.hidden = true;
  }

  forms.forEach(function (form) {
    form.addEventListener('submit', function (ev) {
      if (form.dataset.confirmed === '1') {
        return;
      }
      ev.preventDefault();
      open(form);
    });
  });

  if (btnCancel) { btnCancel.addEventListener('click', close); }
  if (btnCancelX) { btnCancelX.addEventListener('click', close); }
  modal.addEventListener('click', function (ev) {
    if (ev.target === modal) { close(); }
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && !modal.hidden) { close(); }
  });
  if (btnConfirm) {
    btnConfirm.addEventListener('click', function () {
      var form = pending;
      if (!form) { close(); return; }
      form.dataset.confirmed = '1';
      close();
      // 使用原生 submit，绕过 submit 监听器（confirmed 标记已置位，双重保险）
      if (typeof form.requestSubmit === 'function') {
        form.requestSubmit();
      } else {
        form.submit();
      }
    });
  }
})();
