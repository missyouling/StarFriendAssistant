/* Gate 10F · 深空认证门面交互：验证码 60 秒倒计时 / 邀请码 ?invite= 预填 / 免责声明与赞赏弹窗。
 * 外置脚本，遵守 CSP script-src 'self'；零内联、零外部依赖。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  /* ---------------------------------------------------------------- 验证码 60 秒倒计时 */
  var btn = $('codeBtn');
  var msg = $('msg');
  var left = 0;
  var timer = null;

  function show(text, good) {
    if (!msg) { return; }
    msg.textContent = text;
    msg.className = 'auth-msg show' + (good ? ' ok' : '');
  }

  function tick() {
    if (left <= 0) {
      clearInterval(timer);
      timer = null;
      if (btn) {
        btn.disabled = false;
        btn.textContent = '获取验证码';
      }
      return;
    }
    left -= 1;
    if (btn) { btn.textContent = left + ' 秒后重试'; }
  }

  if (btn) {
    btn.addEventListener('click', function () {
      var input = document.querySelector(btn.getAttribute('data-target') || '#email');
      var email = input ? input.value.trim() : '';
      if (!email) {
        show('请先填写邮箱', false);
        if (input) { input.focus(); }
        return;
      }
      btn.disabled = true;
      btn.textContent = '发送中…';

      fetch('/api/v1/email-code', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: email, purpose: btn.getAttribute('data-purpose') })
      }).then(function (res) {
        return res.json().catch(function () { return { ok: false, msg: '服务返回异常' }; });
      }).then(function (data) {
        if (data && data.ok) {
          left = data.cooldown || 60;
          btn.textContent = left + ' 秒后重试';
          if (timer) { clearInterval(timer); }
          timer = setInterval(tick, 1000);
          show('验证码已发送，请查收邮箱（含垃圾箱）', true);
        } else {
          btn.disabled = false;
          btn.textContent = '获取验证码';
          show((data && data.msg) || '发送失败，请稍后再试', false);
        }
      }).catch(function () {
        btn.disabled = false;
        btn.textContent = '获取验证码';
        show('网络异常，请稍后再试', false);
      });
    });
  }

  /* ---------------------------------------------------------------- 邀请码 ?invite= 预填 */
  try {
    var inviteInput = $('invite');
    if (inviteInput) {
      var params = new URLSearchParams(window.location.search || '');
      var fromUrl = (params.get('invite') || '').trim();
      if (fromUrl && !inviteInput.value) {
        inviteInput.value = fromUrl.toUpperCase();
      }
    }
  } catch (e) { /* 旧浏览器忽略 */ }

  /* ---------------------------------------------------------------- 弹窗：免责声明 / 赞赏 */
  var disclaimerModal = $('disclaimerModal');
  var donateModal = $('donateModal');
  var agreeBox = $('agreeBox');
  var agreeMsg = $('agreeMsg');
  var registerForm = $('registerForm');
  var lastTrigger = null;

  function openModal(modal, trigger) {
    if (!modal) { return; }
    lastTrigger = trigger || null;
    modal.hidden = false;
    var focusEl = modal.querySelector('.auth-modal-close');
    if (focusEl && focusEl.focus) {
      try { focusEl.focus(); } catch (e) { /* ignore */ }
    }
  }

  function closeModal(modal) {
    if (!modal || modal.hidden) { return; }
    modal.hidden = true;
    if (lastTrigger && lastTrigger.focus) {
      try { lastTrigger.focus(); } catch (e) { /* ignore */ }
    }
    lastTrigger = null;
  }

  var openButtons = [$('btnDisclaimerOpen'), $('btnDisclaimerOpenFoot')];
  openButtons.forEach(function (el) {
    if (el) {
      el.addEventListener('click', function () { openModal(disclaimerModal, el); });
    }
  });

  var closeBtn = $('btnDisclaimerClose');
  if (closeBtn) {
    closeBtn.addEventListener('click', function () { closeModal(disclaimerModal); });
  }

  var agreeBtn = $('btnDisclaimerAgree');
  if (agreeBtn) {
    agreeBtn.addEventListener('click', function () {
      if (agreeBox) { agreeBox.checked = true; }
      if (agreeMsg) { agreeMsg.className = 'auth-msg'; agreeMsg.textContent = ''; }
      closeModal(disclaimerModal);
    });
  }

  var donateOpen = $('btnDonateOpen');
  if (donateOpen && donateModal) {
    donateOpen.addEventListener('click', function () { openModal(donateModal, donateOpen); });
  }
  var donateClose = $('btnDonateClose');
  if (donateClose) {
    donateClose.addEventListener('click', function () { closeModal(donateModal); });
  }

  /* 点击遮罩关闭 + Esc 关闭 */
  [disclaimerModal, donateModal].forEach(function (modal) {
    if (!modal) { return; }
    modal.addEventListener('click', function (ev) {
      if (ev.target === modal) { closeModal(modal); }
    });
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape' && ev.key !== 'Esc') { return; }
    if (disclaimerModal && !disclaimerModal.hidden) {
      closeModal(disclaimerModal);
      ev.preventDefault();
    } else if (donateModal && !donateModal.hidden) {
      closeModal(donateModal);
      ev.preventDefault();
    }
  });

  /* 未勾选强同意：阻止提交并打开免责声明弹窗 */
  if (registerForm) {
    registerForm.addEventListener('submit', function (ev) {
      if (agreeBox && !agreeBox.checked) {
        ev.preventDefault();
        if (agreeMsg) {
          agreeMsg.textContent = '请先阅读并勾选同意《免责声明》';
          agreeMsg.className = 'auth-msg show';
        }
        openModal(disclaimerModal, agreeBox);
      }
    });
  }
})();
