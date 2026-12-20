/* Gate 11A：全站页内 UI 组件（严格 CSP：外置脚本，零内联/零 onclick/零浏览器原生确认框）。
 *   1. SfaConfirm：统一危险操作二次确认弹窗（支持危险红确认按钮），
 *      供解绑、切通道、停止种植、推送升级、撤销邀请码、清屏/清空日志、退出登录复用；
 *   2. 底部「免责声明」统一页内模态弹窗（#siteDisclaimerModal）；
 *   3. 顶栏「退出登录」二次确认（form[data-confirm-logout]）。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  /* ---------------------------------------------------------------- 统一确认弹窗 */
  var modal = $('sfaConfirmModal');
  var titleEl = $('sfaConfirmTitle');
  var textEl = $('sfaConfirmText');
  var okBtn = $('sfaConfirmOk');
  var cancelBtn = $('sfaConfirmCancel');
  var closeBtn = $('sfaConfirmClose');
  var pending = null;

  function closeConfirm() {
    pending = null;
    if (modal) { modal.hidden = true; }
  }

  function openConfirm(opts) {
    opts = opts || {};
    if (!modal) { return; }
    if (titleEl) { titleEl.textContent = opts.title || '确认操作'; }
    if (textEl) { textEl.textContent = opts.message || ''; }
    if (okBtn) {
      okBtn.textContent = opts.okText || '确认';
      okBtn.className = opts.danger === false ? 'btn primary-solid' : 'btn danger';
    }
    if (cancelBtn) { cancelBtn.textContent = opts.cancelText || '取消'; }
    pending = typeof opts.onConfirm === 'function' ? opts.onConfirm : null;
    modal.hidden = false;
    if (cancelBtn) { cancelBtn.focus(); }
  }

  if (modal) {
    if (cancelBtn) { cancelBtn.addEventListener('click', closeConfirm); }
    if (closeBtn) { closeBtn.addEventListener('click', closeConfirm); }
    modal.addEventListener('click', function (ev) {
      if (ev.target === modal) { closeConfirm(); }
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !modal.hidden) { closeConfirm(); }
    });
    if (okBtn) {
      okBtn.addEventListener('click', function () {
        var fn = pending;
        closeConfirm();
        if (fn) { fn(); }
      });
    }
  }

  window.SfaConfirm = {
    open: openConfirm,
    close: closeConfirm
  };

  /* ---------------------------------------------------------------- 退出登录二次确认 */
  var logoutForm = document.querySelector('form[data-confirm-logout]');
  if (logoutForm) {
    logoutForm.addEventListener('submit', function (ev) {
      if (logoutForm.dataset.confirmed === '1') { return; }
      ev.preventDefault();
      openConfirm({
        title: '退出登录',
        message: '确认退出当前账号？',
        okText: '确认退出',
        cancelText: '取消',
        danger: true,
        onConfirm: function () {
          logoutForm.dataset.confirmed = '1';
          if (typeof logoutForm.requestSubmit === 'function') {
            logoutForm.requestSubmit();
          } else {
            logoutForm.submit();
          }
        }
      });
    });
  }

  /* ---------------------------------------------------------------- 底部免责声明弹窗 */
  var legalModal = $('siteDisclaimerModal');
  var legalOpeners = document.querySelectorAll('#btnDisclaimerFooter, [data-open-disclaimer]');
  if (legalModal && legalOpeners.length) {
    var openLegal = function (ev) {
      if (ev) { ev.preventDefault(); }
      legalModal.hidden = false;
    };
    var closeLegal = function () { legalModal.hidden = true; };
    Array.prototype.forEach.call(legalOpeners, function (el) {
      el.addEventListener('click', openLegal);
    });
    var legalClose = $('btnSiteDisclaimerClose');
    if (legalClose) { legalClose.addEventListener('click', closeLegal); }
    legalModal.addEventListener('click', function (ev) {
      if (ev.target === legalModal) { closeLegal(); }
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !legalModal.hidden) { closeLegal(); }
    });
  }
})();
