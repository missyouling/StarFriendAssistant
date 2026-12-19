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
  var forms = document.querySelectorAll('form[data-confirm-unbind]');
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

  function open(form) {
    pending = form;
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
