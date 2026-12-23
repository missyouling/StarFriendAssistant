/* Gate 11A/11B：全站页内 UI 组件（严格 CSP：外置脚本，零内联/零 onclick/零浏览器原生确认框）。
 *   1. SfaConfirm：统一危险操作二次确认弹窗（支持危险红确认按钮），
 *      供解绑、切通道、停止种植、推送升级、撤销邀请码、清屏/清空日志、退出登录复用；
 *   2. 底部「免责声明」统一页内模态弹窗（#siteDisclaimerModal）；
 *   3. 顶栏「退出登录」二次确认（form[data-confirm-logout]）；
 *   4. Gate 11B：全站 ? 提示图标即时气泡（鼠标移入立即显示，零延迟，替代浏览器 title 的约 1 秒延迟）。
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

  /* ---------------------------------------------------------------- Gate 14I：赞赏支持弹窗
   * 修复：base.html 页脚「赞赏支持」按钮此前无任何点击绑定（只有登录页 auth.js 绑过），
   * 配置 donate_qr_url 后点击无响应。这里统一绑定：
   *   - 默认页脚 #btnDonateOpen；
   *   - 自定义页脚 HTML 内的 [data-open-donate] 元素（事件委托，支持动态内容）。 */
  var donateModal = $('donateModal');
  function openDonate(ev) {
    if (ev) { ev.preventDefault(); }
    if (donateModal) { donateModal.hidden = false; }
  }
  function closeDonate() {
    if (donateModal) { donateModal.hidden = true; }
  }
  if (donateModal) {
    var donateOpen = $('btnDonateOpen');
    if (donateOpen) { donateOpen.addEventListener('click', openDonate); }
    document.addEventListener('click', function (ev) {
      var target = ev.target && ev.target.closest ? ev.target.closest('[data-open-donate]') : null;
      if (target) { openDonate(ev); }
    });
    var donateClose = $('btnDonateClose');
    if (donateClose) { donateClose.addEventListener('click', closeDonate); }
    donateModal.addEventListener('click', function (ev) {
      if (ev.target === donateModal) { closeDonate(); }
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !donateModal.hidden) { closeDonate(); }
    });
  }

  /* ---------------------------------------------------------------- Gate 11B：? 图标即时气泡 */
  var tipEl = null;
  function ensureTip() {
    if (tipEl) { return tipEl; }
    tipEl = document.createElement('div');
    tipEl.className = 'q-tip';
    tipEl.setAttribute('role', 'tooltip');
    tipEl.hidden = true;
    document.body.appendChild(tipEl);
    return tipEl;
  }

  function placeTip(target, text) {
    var el = ensureTip();
    el.textContent = text;
    el.hidden = false;
    el.classList.add('show');
    var rect = target.getBoundingClientRect();
    var tipRect = el.getBoundingClientRect();
    var left = rect.left + rect.width / 2 - tipRect.width / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tipRect.width - 8));
    var top = rect.bottom + 8;
    if (top + tipRect.height > window.innerHeight - 8) {
      top = Math.max(8, rect.top - tipRect.height - 8);
    }
    el.style.left = left + 'px';
    el.style.top = top + 'px';
  }

  function hideTip() {
    if (!tipEl) { return; }
    tipEl.classList.remove('show');
    tipEl.hidden = true;
  }

  function tipTarget(node) {
    if (!node || !node.closest) { return null; }
    // Gate 17C：任何带 data-tip 的帮助图标（含 .env-q）共用同一套 Apple 风格即时 Tooltip
    var q = node.closest('[data-tip], .q[title]');
    if (!q) { return null; }
    var text = q.getAttribute('data-tip') || q.getAttribute('title') || '';
    if (!text) { return null; }
    // 把原生 title 迁移到 data-tip，避免浏览器原生气泡延迟与双重显示
    if (q.hasAttribute('title')) {
      q.setAttribute('data-tip', text);
      q.removeAttribute('title');
    }
    return q;
  }

  document.addEventListener('mouseover', function (ev) {
    var q = tipTarget(ev.target);
    if (q) { placeTip(q, q.getAttribute('data-tip')); }
  });
  document.addEventListener('mouseout', function (ev) {
    var q = tipTarget(ev.target);
    if (!q) { return; }
    if (ev.relatedTarget && q.contains(ev.relatedTarget)) { return; }
    hideTip();
  });
  document.addEventListener('focusin', function (ev) {
    var q = tipTarget(ev.target);
    if (q) { placeTip(q, q.getAttribute('data-tip')); }
  });
  document.addEventListener('focusout', function () { hideTip(); });
  window.addEventListener('scroll', hideTip, true);
  window.addEventListener('resize', hideTip);
})();
