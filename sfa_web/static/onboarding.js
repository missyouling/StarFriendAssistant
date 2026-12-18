/* 新手向导：通道 A 录入 UDID 触发自动签发；通道 B 生成/复制专属 TOML、重置隧道凭证。
 * 外置脚本，遵守 CSP script-src 'self'；零内联脚本。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var UDID_RE = /^[0-9A-Za-z]{64}$/;

  function setHint(el, text, kind) {
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint' + (kind ? ' ' + kind : '');
  }

  function postJson(path, body) {
    return fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.json().catch(function () { return null; }).then(function (b) {
        return { status: r.status, body: b };
      });
    });
  }

  /* ---------------------------------------------------------------- 通道 A：UDID */
  var udidInput = $('udidInput');
  var udidHint = $('udidHint');
  var udidStatus = $('udidStatus');
  var udidBadge = $('udidBadge');
  var udidMessage = $('udidMessage');
  var btnSubmit = $('btnUdidSubmit');

  function paintUdidStatus(data) {
    if (!udidStatus) { return; }
    udidStatus.hidden = false;
    var labels = {
      signed: '已签发',
      signing: '签发中',
      queued: '排队中',
      queued_manual: '待人工处理'
    };
    var cls = data.status === 'signed' ? 'online'
      : (data.status === 'queued_manual' ? 'waiting' : 'waiting');
    if (udidBadge) {
      udidBadge.textContent = labels[data.status] || data.status || '--';
      udidBadge.className = 'badge ' + cls;
    }
    if (udidMessage) { udidMessage.textContent = data.message || ''; }
  }

  function submitUdid() {
    var value = (udidInput && udidInput.value || '').trim();
    if (!UDID_RE.test(value)) {
      setHint(udidHint, 'UDID 必须是 64 位字母或数字（当前 ' + value.length + ' 位）', 'err');
      return;
    }
    setHint(udidHint, '正在提交，请稍候…', '');
    if (btnSubmit) { btnSubmit.disabled = true; }
    postJson('/api/v1/onboarding/udid', { udid: value })
      .then(function (res) {
        if (res.body && res.body.ok) {
          paintUdidStatus(res.body);
          setHint(udidHint, res.body.idempotent ? '该设备此前已完成签发，直接复用结果' : '已提交，状态见下方', 'ok');
        } else {
          var msg = (res.body && (res.body.msg || res.body.error)) || '提交失败';
          setHint(udidHint, msg, 'err');
        }
      })
      .catch(function () { setHint(udidHint, '网络异常，请稍后重试', 'err'); })
      .then(function () { if (btnSubmit) { btnSubmit.disabled = false; } });
  }

  if (btnSubmit) { btnSubmit.addEventListener('click', submitUdid); }
  if (udidInput) {
    udidInput.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { submitUdid(); }
    });
  }

  /* ---------------------------------------------------------------- 通道 B：TOML */
  var portInput = $('frpLocalPort');
  var frpHint = $('frpHint');
  var frpResult = $('frpResult');
  var frpToml = $('frpToml');
  var frpCopyHint = $('frpCopyHint');
  var btnToml = $('btnFrpToml');
  var btnCopy = $('btnFrpCopy');
  var btnReset = $('btnFrpReset');

  function fetchToml() {
    var port = Number(portInput && portInput.value);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      setHint(frpHint, '端口必须是 1024~65535 的整数', 'err');
      return;
    }
    setHint(frpHint, '正在生成专属配置…', '');
    if (btnToml) { btnToml.disabled = true; }
    fetch('/api/v1/link/frp-toml?local_port=' + encodeURIComponent(String(port)), {
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    })
      .then(function (r) { return r.json().catch(function () { return null; }); })
      .then(function (d) {
        if (d && d.ok) {
          if (frpToml) { frpToml.textContent = d.toml || ''; }
          if (frpResult) { frpResult.hidden = false; }
          setHint(frpHint, '已生成（含你专属的独立隧道令牌，请勿转发）', 'ok');
        } else {
          setHint(frpHint, (d && (d.msg || d.error)) || '生成失败', 'err');
        }
      })
      .catch(function () { setHint(frpHint, '网络异常，请稍后重试', 'err'); })
      .then(function () { if (btnToml) { btnToml.disabled = false; } });
  }

  function copyToml() {
    var text = (frpToml && frpToml.textContent) || '';
    if (!text) { return; }
    var done = function () { setHint(frpCopyHint, '已复制到剪贴板', 'ok'); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(function () {
        setHint(frpCopyHint, '复制失败，请手动全选复制', 'err');
      });
      return;
    }
    try {
      var range = document.createRange();
      range.selectNodeContents(frpToml);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      document.execCommand('copy');
      done();
    } catch (e) {
      setHint(frpCopyHint, '复制失败，请手动全选复制', 'err');
    }
  }

  function resetToken() {
    if (btnReset) { btnReset.disabled = true; }
    postJson('/api/v1/link/reset-token', {})
      .then(function (res) {
        if (res.body && res.body.ok) {
          setHint(frpHint, '隧道凭证已重置，正在重新生成 TOML…', 'ok');
          fetchToml();
        } else {
          setHint(frpHint, (res.body && (res.body.msg || res.body.error)) || '重置失败', 'err');
        }
      })
      .catch(function () { setHint(frpHint, '网络异常，请稍后重试', 'err'); })
      .then(function () { if (btnReset) { btnReset.disabled = false; } });
  }

  if (btnToml) { btnToml.addEventListener('click', fetchToml); }
  if (btnCopy) { btnCopy.addEventListener('click', copyToml); }
  if (btnReset) { btnReset.addEventListener('click', resetToken); }
})();
