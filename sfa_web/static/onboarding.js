/* 连接向导（Gate 10C）：双通道切换 + 通道 A（UDID / 二维码显隐 / 解除绑定）+ 通道 B（TOML）+ 设备体检。
 * 外置脚本，遵守 CSP script-src 'self'；零内联脚本。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var UDID_RE = /^[0-9A-Za-z]{64}$/;
  var root = $('onboardingRoot');

  function setHint(el, text, kind) {
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint' + (kind ? ' ' + kind : '');
    if (text) { el.hidden = false; }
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

  /* ---------------------------------------------------------------- 双通道切换 */
  var tabs = document.querySelectorAll('[data-channel-tab]');
  var panels = document.querySelectorAll('[data-channel-panel]');

  function showChannel(name) {
    var target = name === 'frp' ? 'frp' : 'app';
    Array.prototype.forEach.call(tabs, function (tab) {
      var on = tab.getAttribute('data-channel-tab') === target;
      tab.classList.toggle('on', on);
      tab.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    Array.prototype.forEach.call(panels, function (panel) {
      panel.hidden = panel.getAttribute('data-channel-panel') !== target;
    });
    try { localStorage.setItem('sfa_channel_tab', target); } catch (e) { /* ignore */ }
  }

  Array.prototype.forEach.call(tabs, function (tab) {
    tab.addEventListener('click', function () {
      if (tab.disabled) { return; }
      showChannel(tab.getAttribute('data-channel-tab'));
    });
  });

  function paintQuota(left, limit) {
    var badge = $('quotaBadge');
    if (badge) { badge.textContent = '剩余 ' + left + ' / ' + limit; }
    var full = $('channelAFull');
    var tabA = $('channelA');
    if (full) { full.hidden = left > 0; }
    if (tabA) {
      tabA.classList.toggle('full', left <= 0);
      tabA.setAttribute('aria-disabled', left <= 0 ? 'true' : 'false');
    }
    if (root) {
      root.setAttribute('data-quota-left', String(left));
      root.setAttribute('data-quota-limit', String(limit));
    }
  }

  function refreshQuota() {
    fetch('/api/v1/onboarding/status', {
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    }).then(function (r) { return r.json().catch(function () { return null; }); })
      .then(function (d) {
        if (!d || !d.ok) { return; }
        if (typeof d.app_quota_left === 'number') {
          paintQuota(d.app_quota_left, d.app_quota_limit);
        }
      }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 二维码倒计时（未绑定态） */
  var qrBox = $('bindQrBox');
  var countdown = $('countdown');
  var refreshLink = $('qrRefresh');
  if (qrBox) {
    var expires = parseInt(qrBox.getAttribute('data-expires'), 10) || 0;
    var qrDone = false;
    var qrTimer = null;
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    var tickQr = function () {
      var secs = expires - Math.floor(Date.now() / 1000);
      if (secs <= 0) {
        if (countdown) { countdown.textContent = '已过期'; }
        if (refreshLink) { refreshLink.hidden = false; }
        if (!qrDone) { qrDone = true; clearInterval(qrTimer); }
        return;
      }
      if (countdown) { countdown.textContent = pad(Math.floor(secs / 60)) + ':' + pad(secs % 60); }
    };
    if (!qrBox.hidden) {
      tickQr();
      qrTimer = setInterval(tickQr, 1000);
    }
  }

  /* ---------------------------------------------------------------- 解除绑定（二次确认后展开二维码） */
  var unbindForm = $('unbindForm');
  if (unbindForm) {
    unbindForm.addEventListener('submit', function (ev) {
      if (!window.confirm('解除绑定后原客户端将立即离线，需要重新扫码绑定。确认解除吗？')) {
        ev.preventDefault();
      }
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
    var labels = { signed: '已签发', signing: '签发中', queued: '排队中', queued_manual: '待人工处理' };
    var cls = data.status === 'signed' ? 'online' : 'waiting';
    if (udidBadge) {
      udidBadge.textContent = labels[data.status] || data.status || '--';
      udidBadge.className = 'badge ' + cls;
    }
    if (udidMessage) { udidMessage.textContent = data.message || ''; }
  }

  function sendUdid(value, confirmSwitch) {
    setHint(udidHint, '正在提交…', '');
    if (btnSubmit) { btnSubmit.disabled = true; }
    postJson('/api/v1/onboarding/udid', { udid: value, confirm_switch: !!confirmSwitch })
      .then(function (res) {
        var b = res.body || {};
        if (b.ok) {
          paintUdidStatus(b);
          setHint(udidHint, b.idempotent ? '已复用此前结果' : '已提交', 'ok');
          if (typeof b.app_quota_left === 'number') {
            paintQuota(b.app_quota_left, b.app_quota_limit);
          }
        } else if (b.need_confirm) {
          if (window.confirm('切换通道将使原客户端（frp助手）立即离线，确认切换吗？')) {
            return sendUdid(value, true);
          }
          setHint(udidHint, '已取消切换', '');
        } else {
          setHint(udidHint, b.msg || b.error || '提交失败', 'err');
        }
      })
      .catch(function () { setHint(udidHint, '网络异常，请重试', 'err'); })
      .then(function () { if (btnSubmit) { btnSubmit.disabled = false; } });
  }

  function submitUdid() {
    var value = (udidInput && udidInput.value || '').trim();
    if (!UDID_RE.test(value)) {
      setHint(udidHint, 'UDID 需为 64 位字母或数字', 'err');
      return;
    }
    sendUdid(value, false);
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

  function fetchToml(confirmSwitch) {
    var port = Number(portInput && portInput.value);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      setHint(frpHint, '端口需为 1024~65535 的整数', 'err');
      return;
    }
    setHint(frpHint, '正在生成…', '');
    if (btnToml) { btnToml.disabled = true; }
    var url = '/api/v1/link/frp-toml?local_port=' + encodeURIComponent(String(port)) +
      (confirmSwitch ? '&confirm_switch=true' : '');
    fetch(url, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
      .then(function (r) {
        return r.json().catch(function () { return null; }).then(function (d) {
          return { status: r.status, body: d };
        });
      })
      .then(function (res) {
        var d = res.body || {};
        if (d.ok) {
          if (frpToml) { frpToml.textContent = d.toml || ''; }
          if (frpResult) { frpResult.hidden = false; }
          setHint(frpHint, '已生成', 'ok');
        } else if (d.need_confirm) {
          if (window.confirm('切换通道将使原客户端（星空助手 App）立即离线，确认切换吗？')) {
            return fetchToml(true);
          }
          setHint(frpHint, '已取消切换', '');
        } else {
          setHint(frpHint, d.msg || d.error || '生成失败', 'err');
        }
      })
      .catch(function () { setHint(frpHint, '网络异常，请重试', 'err'); })
      .then(function () { if (btnToml) { btnToml.disabled = false; } });
  }

  function copyToml() {
    var text = (frpToml && frpToml.textContent) || '';
    if (!text) { return; }
    var done = function () { setHint(frpCopyHint, '已复制', 'ok'); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(function () {
        setHint(frpCopyHint, '复制失败，请手动复制', 'err');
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
      setHint(frpCopyHint, '复制失败，请手动复制', 'err');
    }
  }

  function resetToken() {
    if (btnReset) { btnReset.disabled = true; }
    postJson('/api/v1/link/reset-token', {})
      .then(function (res) {
        if (res.body && res.body.ok) {
          setHint(frpHint, '凭证已重置，正在重新生成…', 'ok');
          fetchToml(false);
        } else {
          setHint(frpHint, (res.body && (res.body.msg || res.body.error)) || '重置失败', 'err');
        }
      })
      .catch(function () { setHint(frpHint, '网络异常，请重试', 'err'); })
      .then(function () { if (btnReset) { btnReset.disabled = false; } });
  }

  if (btnToml) { btnToml.addEventListener('click', function () { fetchToml(false); }); }
  if (btnCopy) { btnCopy.addEventListener('click', copyToml); }
  if (btnReset) { btnReset.addEventListener('click', resetToken); }

  /* ---------------------------------------------------------------- 设备体检 */
  function runPreflight() {
    var badge = $('preflight-badge');
    var logs = $('preflight-logs');
    var hint = $('preflight-hint');
    if (!badge || !logs) { return; }
    badge.textContent = '体检中…';
    badge.className = 'badge waiting';
    logs.textContent = '正在执行只读体检，请稍候…';
    postJson('/api/v1/recognition/preflight', {})
      .then(function (res) {
        var d = res.body || {};
        var lines = (d.logs || []).slice();
        if (d.ok) {
          badge.textContent = '通过';
          badge.className = 'badge ok';
          lines.push('体检通过：4 步只读检查全部正常。');
          if (hint) { hint.textContent = '可前往自动种植'; }
        } else {
          badge.textContent = '未通过';
          badge.className = 'badge danger';
          lines.push((d.msg || '体检失败') + (d.target ? '（环节：' + d.target + '）' : ''));
          if (hint) { hint.textContent = '按提示修复后可重试'; }
        }
        logs.textContent = lines.join('\n') || '无输出';
      })
      .catch(function () {
        badge.textContent = '异常';
        badge.className = 'badge danger';
        logs.textContent = '网络异常，体检请求未完成';
      });
  }

  var btnPreflight = $('btn-preflight');
  if (btnPreflight) { btnPreflight.addEventListener('click', runPreflight); }

  /* ---------------------------------------------------------------- 安装包可用性 */
  function refreshReleaseInfo() {
    fetch('/api/v1/app/release/latest', {
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    }).then(function (r) { return r.json().catch(function () { return null; }); })
      .then(function (d) {
        if (!d || !d.ok) { return; }
        var rel = d.release || {};
        var btn = $('btnHapDownload');
        if (btn) { btn.hidden = !rel.available; }
      }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 初始化 */
  if (root) {
    var defaultChannel = root.getAttribute('data-default-channel') || 'app';
    var saved = '';
    try { saved = localStorage.getItem('sfa_channel_tab') || ''; } catch (e) { saved = ''; }
    var initial = (root.getAttribute('data-quota-left') === '0') ? 'frp' : (saved || defaultChannel);
    showChannel(initial);
    if (root.getAttribute('data-quota-left') === '0') {
      var tabA = $('channelA');
      if (tabA) { tabA.disabled = true; }
    }
  }
  refreshQuota();
  refreshReleaseInfo();
})();
