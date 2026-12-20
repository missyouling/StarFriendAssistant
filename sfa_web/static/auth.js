/* Gate 10F/11B · 深空认证门面交互：
 *   - 同页无刷新切换「登录 / 注册」面板（history.pushState 同步 URL，不重载背景与 cosmos.js 画布）；
 *   - 验证码 60 秒倒计时（登录与注册两个面板各自独立按钮）；
 *   - 注册态「获取验证码」默认禁用，勾选《免责声明》后立即激活，取消勾选重新禁用；
 *   - 邀请码 ?invite= 预填 / 免责声明与赞赏弹窗。
 * 外置脚本，遵守 CSP script-src 'self'；零内联、零外部依赖。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var card = $('authCard');

  /* ---------------------------------------------------------------- 同页面板切换 */
  var tabs = document.querySelectorAll('[data-auth-tab]');
  var panels = document.querySelectorAll('[data-auth-panel]');

  function currentMode() {
    if (card) { return card.getAttribute('data-auth-mode') === 'register' ? 'register' : 'login'; }
    return 'login';
  }

  function paintMode(mode) {
    var target = mode === 'register' ? 'register' : 'login';
    if (card) { card.setAttribute('data-auth-mode', target); }
    Array.prototype.forEach.call(tabs, function (tab) {
      if (!tab.classList.contains('auth-tab')) { return; }
      var on = tab.getAttribute('data-auth-tab') === target;
      tab.classList.toggle('on', on);
      if (on) { tab.setAttribute('aria-current', 'page'); }
      else { tab.removeAttribute('aria-current'); }
    });
    Array.prototype.forEach.call(panels, function (panel) {
      panel.hidden = panel.getAttribute('data-auth-panel') !== target;
    });
    try { document.title = (target === 'register' ? '注册' : '登录') + ' · ' + document.title.split(' · ').slice(1).join(' · '); } catch (e) { /* ignore */ }
  }

  function switchMode(mode, pushUrl) {
    var target = mode === 'register' ? 'register' : 'login';
    paintMode(target);
    if (pushUrl) {
      try {
        var url = target === 'register' ? '/register' : '/login';
        if (window.location.pathname !== url) {
          window.history.pushState({ authMode: target }, '', url);
        }
      } catch (e) { /* 旧浏览器忽略 */ }
    }
  }

  Array.prototype.forEach.call(tabs, function (tab) {
    tab.addEventListener('click', function (ev) {
      // 链接保留 href 以便新标签页打开；普通点击只切面板不整页跳转
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button === 1) { return; }
      ev.preventDefault();
      switchMode(tab.getAttribute('data-auth-tab'), true);
    });
  });
  window.addEventListener('popstate', function () {
    var path = window.location.pathname;
    switchMode(path.indexOf('/register') === 0 ? 'register' : 'login', false);
  });

  /* ---------------------------------------------------------------- 提示消息（按面板隔离） */
  function showMsg(panel, text, good) {
    var el = document.querySelector('[data-auth-msg="' + panel + '"]');
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'auth-msg' + (text ? ' show' : '') + (good ? ' ok' : '');
  }

  /* ---------------------------------------------------------------- 验证码 60 秒倒计时（每面板独立） */
  function bindCodeButton(btn, panel) {
    if (!btn) { return; }
    var left = 0;
    var timer = null;
    var purpose = btn.getAttribute('data-purpose') || panel;
    var isRegister = purpose === 'register';

    function setDisabled(disabled) {
      // 注册态还要叠加「已勾选免责声明」门禁
      if (isRegister && !(agreeBox && agreeBox.checked)) {
        btn.disabled = true;
        return;
      }
      btn.disabled = !!disabled;
    }

    function tick() {
      if (left <= 0) {
        clearInterval(timer);
        timer = null;
        setDisabled(false);
        btn.textContent = '获取验证码';
        return;
      }
      left -= 1;
      btn.textContent = left + ' 秒后重试';
    }

    btn.addEventListener('click', function () {
      if (btn.disabled) { return; }
      var input = document.querySelector(btn.getAttribute('data-target') || '#loginEmail');
      var email = input ? input.value.trim() : '';
      if (!email) {
        showMsg(panel, '请先填写邮箱', false);
        if (input) { input.focus(); }
        return;
      }
      btn.disabled = true;
      btn.textContent = '发送中…';

      fetch('/api/v1/email-code', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: email, purpose: purpose })
      }).then(function (res) {
        return res.json().catch(function () { return { ok: false, msg: '服务返回异常' }; });
      }).then(function (data) {
        if (data && data.ok) {
          left = data.cooldown || 60;
          btn.textContent = left + ' 秒后重试';
          if (timer) { clearInterval(timer); }
          timer = setInterval(tick, 1000);
          showMsg(panel, '验证码已发送，请查收邮箱（含垃圾箱）', true);
        } else {
          setDisabled(false);
          btn.textContent = '获取验证码';
          showMsg(panel, (data && data.msg) || '发送失败，请稍后再试', false);
        }
      }).catch(function () {
        setDisabled(false);
        btn.textContent = '获取验证码';
        showMsg(panel, '网络异常，请稍后再试', false);
      });
    });
  }

  /* ---------------------------------------------------------------- 弹窗：免责声明 / 赞赏 */
  var disclaimerModal = $('disclaimerModal');
  var donateModal = $('donateModal');
  var agreeBox = $('agreeBox');
  var agreeMsg = $('agreeMsg');
  var registerForm = $('registerForm');
  var lastTrigger = null;

  /* ---------------------------------------------------------------- 注册态：先勾免责声明再激活「获取验证码」 */
  function syncRegisterGate() {
    var codeBtn = $('registerCodeBtn');
    if (!codeBtn) { return; }
    var checked = !!(agreeBox && agreeBox.checked);
    if (checked) {
      codeBtn.disabled = false;
    } else {
      codeBtn.disabled = true;
      if (codeBtn.textContent !== '获取验证码' && codeBtn.textContent.indexOf('秒后重试') < 0) {
        codeBtn.textContent = '获取验证码';
      }
    }
  }

  if (agreeBox) {
    agreeBox.addEventListener('change', function () {
      if (agreeBox.checked && agreeMsg) {
        agreeMsg.className = 'auth-msg';
        agreeMsg.textContent = '';
      }
      syncRegisterGate();
    });
  }
  syncRegisterGate();

  bindCodeButton($('loginCodeBtn'), 'login');
  bindCodeButton($('registerCodeBtn'), 'register');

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
  // 当前 URL 是 /register 但由服务端按 /login 渲染（例如直接访问 /login?invite=xxx）时同步面板
  try {
    if (window.location.pathname === '/register' && currentMode() !== 'register') {
      switchMode('register', false);
    }
  } catch (e) { /* ignore */ }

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
      syncRegisterGate();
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
