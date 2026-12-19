(function () {
  var btn = document.getElementById('codeBtn');
  if (!btn) return;

  var msg = document.getElementById('msg');
  var left = 0;
  var timer = null;

  function show(text, good) {
    if (!msg) return;
    msg.textContent = text;
    msg.className = 'msg show' + (good ? ' ok' : '');
  }

  function tick() {
    if (left <= 0) {
      clearInterval(timer);
      btn.disabled = false;
      btn.textContent = '获取验证码';
      return;
    }
    left -= 1;
    btn.textContent = left + ' 秒后重试';
  }

  btn.addEventListener('click', function () {
    var input = document.querySelector(btn.getAttribute('data-target') || '#email');
    var email = input ? input.value.trim() : '';
    if (!email) {
      show('请先填写邮箱', false);
      if (input) input.focus();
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
      if (data.ok) {
        left = data.cooldown || 60;
        btn.textContent = left + ' 秒后重试';
        timer = setInterval(tick, 1000);
        show('验证码已发送，请查收邮箱（含垃圾箱）', true);
      } else {
        btn.disabled = false;
        btn.textContent = '获取验证码';
        show(data.msg || '发送失败，请稍后再试', false);
      }
    }).catch(function () {
      btn.disabled = false;
      btn.textContent = '获取验证码';
      show('网络异常，请稍后再试', false);
    });
  });
})();
/* Gate 10C：注册页免责声明弹窗（默认未勾选，必须主动勾选）与页脚赞赏弹窗 */
(function () {
  'use strict';
  function byId(id) { return document.getElementById(id); }

  var modal = byId('disclaimerModal');
  var openBtn = byId('btnDisclaimerOpen');
  var closeBtn = byId('btnDisclaimerClose');
  var agreeBtn = byId('btnDisclaimerAgree');
  var agreeBox = byId('agreeBox');
  var agreeMsg = byId('agreeMsg');
  var form = byId('registerForm');

  function openModal() { if (modal) { modal.hidden = false; } }
  function closeModal() { if (modal) { modal.hidden = true; } }

  if (openBtn) { openBtn.addEventListener('click', openModal); }
  if (closeBtn) { closeBtn.addEventListener('click', closeModal); }
  if (agreeBtn) {
    agreeBtn.addEventListener('click', function () {
      if (agreeBox) { agreeBox.checked = true; }
      closeModal();
    });
  }
  if (modal) {
    modal.addEventListener('click', function (ev) {
      if (ev.target === modal) { closeModal(); }
    });
  }
  if (form) {
    form.addEventListener('submit', function (ev) {
      if (agreeBox && !agreeBox.checked) {
        ev.preventDefault();
        if (agreeMsg) {
          agreeMsg.textContent = '请先阅读并勾选同意《免责声明》';
          agreeMsg.className = 'msg show';
        }
        openModal();
      }
    });
  }

  var donateModal = byId('donateModal');
  var donateOpen = byId('btnDonateOpen');
  var donateClose = byId('btnDonateClose');
  if (donateOpen && donateModal) {
    donateOpen.addEventListener('click', function () { donateModal.hidden = false; });
  }
  if (donateClose && donateModal) {
    donateClose.addEventListener('click', function () { donateModal.hidden = true; });
  }
  if (donateModal) {
    donateModal.addEventListener('click', function (ev) {
      if (ev.target === donateModal) { donateModal.hidden = true; }
    });
  }
})();
