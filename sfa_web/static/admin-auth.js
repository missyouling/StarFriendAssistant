/* Gate 13B · 管理员登录页（/admin）：账密登录 / 忘记密码视图切换 + 重置验证码 60 秒倒计时。
 * 外置脚本，遵守 CSP script-src 'self'；零内联、零外部依赖。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var loginPanel = $('adminLoginPanel');
  var forgotPanel = $('adminForgotPanel');
  var card = $('adminAuthCard');
  var msg = $('adminMsg');

  function showMsg(text) {
    if (!msg) { return; }
    msg.textContent = text || '';
    msg.className = 'auth-msg' + (text ? ' show' : '');
  }

  function paintMode(mode) {
    var forgot = mode === 'forgot';
    if (loginPanel) { loginPanel.hidden = forgot; }
    if (forgotPanel) { forgotPanel.hidden = !forgot; }
    if (card) { card.setAttribute('data-admin-mode', forgot ? 'forgot' : 'login'); }
    showMsg('');
  }

  var forgotBtn = $('btnAdminForgot');
  if (forgotBtn) {
    forgotBtn.addEventListener('click', function () {
      var loginEmail = $('adminEmail') ? $('adminEmail').value.trim() : '';
      if (loginEmail && $('forgotEmail') && !$('forgotEmail').value) {
        $('forgotEmail').value = loginEmail;
      }
      paintMode('forgot');
    });
  }
  var backBtn = $('btnAdminBackLogin');
  if (backBtn) { backBtn.addEventListener('click', function () { paintMode('login'); }); }

  var codeBtn = $('forgotCodeBtn');
  if (codeBtn) {
    var left = 0;
    var timer = null;
    function tick() {
      if (left <= 0) {
        clearInterval(timer);
        timer = null;
        codeBtn.disabled = false;
        codeBtn.textContent = '发送重置码';
        return;
      }
      left -= 1;
      codeBtn.textContent = left + ' 秒后重试';
    }
    codeBtn.addEventListener('click', function () {
      if (codeBtn.disabled) { return; }
      var email = $('forgotEmail') ? $('forgotEmail').value.trim() : '';
      if (!email) {
        showMsg('请先填写管理员邮箱');
        return;
      }
      codeBtn.disabled = true;
      codeBtn.textContent = '发送中…';
      fetch('/api/v1/admin/password/forgot/code', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ new_email: email })
      }).then(function (res) {
        return res.json().catch(function () { return { ok: false, msg: '服务返回异常' }; });
      }).then(function (data) {
        if (data && data.ok) {
          left = data.cooldown || 60;
          codeBtn.textContent = left + ' 秒后重试';
          if (timer) { clearInterval(timer); }
          timer = setInterval(tick, 1000);
          showMsg((data && data.msg) || '若该邮箱为管理员账号，重置验证码已发送');
        } else {
          codeBtn.disabled = false;
          codeBtn.textContent = '发送重置码';
          showMsg((data && data.msg) || '发送失败，请稍后再试');
        }
      }).catch(function () {
        codeBtn.disabled = false;
        codeBtn.textContent = '发送重置码';
        showMsg('网络异常，请稍后再试');
      });
    });
  }

  /* 重置表单提交走 JSON 接口，成功后跳转管理员登录 */
  var resetForm = $('adminForgotForm');
  if (resetForm) {
    resetForm.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var email = $('forgotEmail') ? $('forgotEmail').value.trim() : '';
      var code = $('forgotCode') ? $('forgotCode').value.trim() : '';
      var pwd = $('forgotNewPassword') ? $('forgotNewPassword').value : '';
      showMsg('正在重置密码…');
      fetch('/api/v1/admin/password/forgot/reset', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ new_email: email, code: code, new_password: pwd })
      }).then(function (res) {
        return res.json().catch(function () { return { ok: false, msg: '服务返回异常' }; });
      }).then(function (data) {
        if (data && data.ok) {
          showMsg('密码已重置，请使用新密码登录');
          paintMode('login');
          showMsg('密码已重置，请使用新密码登录');
          if ($('adminEmail')) { $('adminEmail').value = email; }
          if ($('adminPassword')) { $('adminPassword').focus(); }
        } else {
          showMsg((data && data.msg) || '重置失败，请检查验证码与密码强度');
        }
      }).catch(function () { showMsg('网络异常，请稍后再试'); });
    });
  }
})();
