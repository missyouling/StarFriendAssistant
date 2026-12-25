/* 连接向导（Gate 10C）：双通道切换 + 通道 A（UDID / 二维码显隐 / 解除绑定）+ 通道 B（TOML）+ 设备体检。
 * 外置脚本，遵守 CSP script-src 'self'；零内联脚本。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var UDID_RE = /^[0-9A-Za-z]{64}$/;
  var root = $('onboardingRoot');

  /* Gate 19D：已绑定态安装引导默认收起为一行轻量展开条，点击顺滑展开 / 收起 */
  var installToggle = $('installGuideToggle');
  var installBody = $('autoInstallBody');
  if (installToggle && installBody) {
    installToggle.addEventListener('click', function () {
      var open = installBody.hidden;
      installBody.hidden = !open;
      installToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      var card = $('autoInstallCard');
      if (card) { card.classList.toggle('is-collapsed', !open); }
      var label = $('installGuideToggleLabel');
      if (label) { label.textContent = open ? '收起安装引导' : '展开安装引导'; }
    });
  }

  function setHint(el, text, kind) {
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint' + (kind ? ' ' + kind : '');
    if (text) { el.hidden = false; }
  }

  var CHANNEL_LABELS = { app: '通道 A · 星空助手', frp: '通道 B · frp助手' };

  /* Gate 16C：绑定的通道（data-bound=1 时有效；存量 bound 且 channel 为空按通道 A 处理） */
  function boundChannel() {
    var root = $('onboardingRoot');
    if (!root || root.getAttribute('data-bound') !== '1') { return ''; }
    var ch = root.getAttribute('data-channel') || '';
    return ch === 'frp' ? 'frp' : 'app';
  }

  function switchMessage(target) {
    var cur = boundChannel();
    return '当前已绑定「' + (CHANNEL_LABELS[cur] || cur) + '」，切换到「' +
      (CHANNEL_LABELS[target] || target) + '」将先解绑原通道并中断现有隧道，确认继续吗？';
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

  function channelShown(name) {
    return document.querySelector('[data-channel-panel="' + name + '"]') !== null;
  }

  function showChannel(name) {
    var target = name === 'frp' ? 'frp' : 'app';
    // Gate 14B：连接向导按邀请码通道裁剪后可能只渲染单一通道，缺失目标时回落实际存在的通道
    if (!channelShown(target)) {
      target = target === 'frp' ? 'app' : 'frp';
    }
    if (!channelShown(target)) { return; }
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
      // Gate 12A：通道 A 在未配置 AGC / 名额已满时灰态不可选
      if (tab.getAttribute('data-channel-tab') === 'app' && channelAUnavailable()) {
        showChannel('frp');
        return;
      }
      showChannel(tab.getAttribute('data-channel-tab'));
    });
  });

  function paintQuota(left, limit) {
    var badge = $('quotaBadge');
    if (badge) { badge.textContent = '剩余 ' + left + ' / ' + limit; }
    var agc = root ? (root.getAttribute('data-agc-configured') !== '0') : true;
    var allowedFrp = root ? (root.getAttribute('data-allowed-channel') === 'frp'
      || root.getAttribute('data-show-channel-a') === '0') : false;
    var available = agc && left > 0 && !allowedFrp;
    var full = $('channelAFull');
    var tabA = $('channelA');
    if (full) {
      full.hidden = available;
      if (allowedFrp) { full.textContent = '当前账号仅限 FRP 通道，请使用通道 B（frp助手）接入'; }
      else if (!agc) { full.textContent = '未配置 AGC 自动签发，请使用通道 B'; }
      else if (left <= 0) { full.textContent = '名额已满'; }
    }
    if (tabA) {
      tabA.classList.toggle('full', !available);
      tabA.setAttribute('aria-disabled', available ? 'false' : 'true');
    }
    if (root) {
      root.setAttribute('data-quota-left', String(left));
      root.setAttribute('data-quota-limit', String(limit));
      root.setAttribute('data-app-available', available ? '1' : '0');
    }
  }

  /* Gate 12A：通道 A 是否可用（AGC 已配置 且 名额未满）；不可用时灰态不可选
     Gate 13B：账号被限定仅 FRP 通道时同样禁用通道 A 并提示 */
  function channelAUnavailable() {
    if (!root) { return false; }
    // Gate 14B：账号被裁剪为仅通道 A / 仅通道 B 时直接按渲染结果判定
    if (root.getAttribute('data-show-channel-a') === '0') { return true; }
    if (root.getAttribute('data-allowed-channel') === 'frp') { return true; }
    var agc = root.getAttribute('data-agc-configured') !== '0';
    var left = parseInt(root.getAttribute('data-quota-left'), 10);
    if (isNaN(left)) { left = 0; }
    return !agc || left <= 0;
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

  /* ---------------------------------------------------------------- 通道 A：UDID */
  var udidInput = $('udidInput');
  var udidHint = $('udidHint');
  var udidStatus = $('udidStatus');
  var udidBadge = $('udidBadge');
  var udidMessage = $('udidMessage');
  var btnSubmit = $('btnUdidSubmit');

  /* Gate 11A：通道 A 签发状态机 —— 未提交 / 签发中 / 等待管理员签发 / 已就绪。
     只有「已就绪」（signed 或命中白名单）才开放下载 .hap；其余状态显示明确说明，
     绝不提供装不上的历史包误导新用户。 */
  var STATE_TEXT = {
    none: { badge: '未提交', cls: 'danger', msg: '提交 64 位 UDID 后生成专属安装包' },
    signing: { badge: '签发中', cls: 'waiting', msg: '正在向 AGC 登记设备并重签，完成后开放下载' },
    queued: { badge: '签发中', cls: 'waiting', msg: '已排队等待签发，完成后开放下载' },
    queued_manual: { badge: '等待管理员签发', cls: 'waiting', msg: 'UDID 已登记，等待管理员完成授权签发，完成后此处将开放下载' },
    signed: { badge: '已就绪', cls: 'online', msg: 'UDID 已签发，可下载专属安装包与一键侧载脚本' },
    whitelist: { badge: '已就绪', cls: 'online', msg: 'UDID 在白名单内，可下载安装包与一键侧载脚本' }
  };

  function paintUdidState(state, message) {
    if (!udidStatus) { return; }
    var key = STATE_TEXT[state] ? state : 'none';
    var info = STATE_TEXT[key];
    var ready = key === 'signed' || key === 'whitelist';
    udidStatus.hidden = false;
    udidStatus.setAttribute('data-state', key);
    udidStatus.className = 'udid-status udid-state-' + key;
    if (udidBadge) {
      udidBadge.textContent = info.badge;
      udidBadge.className = 'badge ' + info.cls;
    }
    if (udidMessage) { udidMessage.textContent = message || info.msg; }
    var row = $('downloadRow');
    if (row) { row.hidden = !ready; }
    var gate = $('udidGateNote');
    // 未提交态的状态行已明确提示「提交 64 位 UDID 后生成专属安装包」，避免重复文案
    if (gate) { gate.hidden = ready || key === 'none'; }
    var steps = $('signSteps');
    if (steps) { steps.hidden = key !== 'signing'; }
    var hap = $('btnHapDownload');
    if (hap) {
      if (ready) { hap.removeAttribute('aria-disabled'); }
      else { hap.setAttribute('aria-disabled', 'true'); }
    }
  }

  function paintUdidStatus(data) {
    if (!udidStatus) { return; }
    var state = data.state || data.status || 'none';
    if (state === 'queued_manual') { state = 'queued_manual'; }
    paintUdidState(state, data.message || '');
  }

  function sendUdid(value, confirmSwitch) {
    // Gate 16C：已绑定通道 B 时前端先弹 Apple 风格换绑二次确认，确认后才携带 confirm_switch=true
    if (!confirmSwitch && boundChannel() && boundChannel() !== 'app') {
      var askSwitch = function () { sendUdid(value, true); };
      if (window.SfaConfirm) {
        window.SfaConfirm.open({
          title: '换绑接入通道',
          message: switchMessage('app'),
          okText: '确认换绑',
          danger: true,
          onConfirm: askSwitch
        });
        return;
      }
    }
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
          var goSwitch = function () { sendUdid(value, true); };
          if (window.SfaConfirm) {
            window.SfaConfirm.open({
              title: '换绑接入通道',
              message: b.msg || '当前已绑定「通道 B · frp助手」，切换到「通道 A · 星空助手」将先解绑原通道并中断现有隧道，确认继续吗？',
              okText: '确认换绑',
              danger: true,
              onConfirm: goSwitch
            });
          }
          setHint(udidHint, '已弹出确认，请确认后继续', '');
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

  /* ---------------------------------------------------------------- Gate 19A：Windows .exe 安装器入口 */
  var btnInstallExe = $('btnInstallExe');
  var installerExeHint = $('installerExeHint');
  var exeAvailable = root ? root.getAttribute('data-installer-exe-available') !== '0' : true;
  if (btnInstallExe && !exeAvailable) {
    btnInstallExe.classList.add('is-disabled');
    btnInstallExe.setAttribute('aria-disabled', 'true');
    btnInstallExe.addEventListener('click', function (ev) {
      ev.preventDefault();
      setHint(installerExeHint, 'Windows 一键安装程序暂未发布，请先下载批处理工具包（.zip）', 'err');
    });
  }

  /* ---------------------------------------------------------------- Gate 18D：一键安装接入码 */
  var btnGenCode = $('btnGenCode');
  var helperCodeRow = $('helperCodeRow');
  var helperCodeValue = $('helperCodeValue');
  var helperCodeCountdown = $('helperCodeCountdown');
  var helperCodeHint = $('helperCodeHint');
  var btnCopyCode = $('btnCopyCode');
  var helperCodeState = { code: '', expires: 0, timer: null };

  function helperCodeRemain() {
    return Math.max(0, helperCodeState.expires - Math.floor(Date.now() / 1000));
  }

  function paintHelperCode() {
    var secs = helperCodeRemain();
    if (helperCodeCountdown) {
      if (secs <= 0) {
        helperCodeCountdown.textContent = '已过期';
      } else {
        var mm = Math.floor(secs / 60);
        var ss = secs % 60;
        helperCodeCountdown.textContent = (mm < 10 ? '0' + mm : '' + mm) + ':' +
          (ss < 10 ? '0' + ss : '' + ss);
      }
    }
    if (secs <= 0 && helperCodeState.timer) {
      clearInterval(helperCodeState.timer);
      helperCodeState.timer = null;
      helperCodeState.code = '';
    }
  }

  function copyHelperCode() {
    var text = helperCodeState.code || '';
    if (!text) { return; }
    var done = function () { setHint(helperCodeHint, '已复制，粘贴到脚本窗口即可', 'ok'); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(function () {
        setHint(helperCodeHint, '复制失败，请手动选中复制', 'err');
      });
      return;
    }
    try {
      if (helperCodeValue && window.getSelection) {
        var range = document.createRange();
        range.selectNodeContents(helperCodeValue);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        document.execCommand('copy');
      }
      done();
    } catch (e) {
      setHint(helperCodeHint, '复制失败，请手动选中复制', 'err');
    }
  }

  function generateHelperCode() {
    if (btnGenCode) { btnGenCode.disabled = true; }
    setHint(helperCodeHint, '正在生成…', '');
    postJson('/api/v1/install-helper/token', {}).then(function (res) {
      var b = res.body || {};
      if (!b.ok) {
        setHint(helperCodeHint, b.msg || b.error || ('HTTP ' + res.status), 'err');
        return;
      }
      helperCodeState.code = b.code || '';
      helperCodeState.expires = Math.floor(Date.now() / 1000) + (Number(b.expires_in) || 600);
      if (helperCodeValue) { helperCodeValue.textContent = helperCodeState.code; }
      if (helperCodeRow) { helperCodeRow.hidden = false; }
      paintHelperCode();
      if (helperCodeState.timer) { clearInterval(helperCodeState.timer); }
      helperCodeState.timer = setInterval(paintHelperCode, 1000);
      copyHelperCode();
    }).catch(function () {
      setHint(helperCodeHint, '网络异常，请重试', 'err');
    }).then(function () { if (btnGenCode) { btnGenCode.disabled = false; } });
  }

  if (btnGenCode) {
    btnGenCode.addEventListener('click', function () {
      if (helperCodeState.code && helperCodeRemain() > 0) {
        copyHelperCode();
        return;
      }
      generateHelperCode();
    });
  }
  if (btnCopyCode) {
    btnCopyCode.addEventListener('click', function () {
      if (!helperCodeState.code || helperCodeRemain() <= 0) {
        setHint(helperCodeHint, '接入码已过期，请重新生成', 'err');
        return;
      }
      copyHelperCode();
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
    // Gate 16C：已绑定通道 A 时前端先弹换绑二次确认，确认后才携带 confirm_switch=true
    if (!confirmSwitch && boundChannel() && boundChannel() !== 'frp') {
      var askToml = function () { fetchToml(true); };
      if (window.SfaConfirm) {
        window.SfaConfirm.open({
          title: '换绑接入通道',
          message: switchMessage('frp'),
          okText: '确认换绑',
          danger: true,
          onConfirm: askToml
        });
        return;
      }
    }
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
          var goToml = function () { fetchToml(true); };
          if (window.SfaConfirm) {
            window.SfaConfirm.open({
              title: '换绑接入通道',
              message: d.msg || '当前已绑定「通道 A · 星空助手」，切换到「通道 B · frp助手」将先解绑原通道并中断现有隧道，确认继续吗？',
              okText: '确认换绑',
              danger: true,
              onConfirm: goToml
            });
          }
          setHint(frpHint, '已弹出确认，请确认后继续', '');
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
    var run = function () {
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
    };
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '重置隧道凭证',
        message: '重置后原 TOML 配置立即失效，需要重新复制新配置到 frp助手，确认重置吗？',
        okText: '确认重置',
        danger: true,
        onConfirm: run
      });
    }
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
          if (hint) { hint.textContent = '体检通过，可前往自动种植页开始'; }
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
  if (btnPreflight) {
    btnPreflight.addEventListener('click', function () {
      var start = function () { runPreflight(); };
      if (window.SfaConfirm) {
        window.SfaConfirm.open({
          title: '开始设备体检',
          message: '请先在手机上打开「鸿蒙星空」元服务并保持在前台画面，再开始体检。',
          okText: '开始体检',
          danger: false,
          onConfirm: start
        });
      } else {
        start();
      }
    });
  }

  /* Gate 11A：3 项准备胶囊 —— 桌面悬停/聚焦自动显示，移动端点按切换 */
  var prepChips = document.querySelectorAll('[data-prep-tip]');
  Array.prototype.forEach.call(prepChips, function (chip) {
    chip.addEventListener('click', function (ev) {
      ev.stopPropagation();
      var wrap = chip.parentNode;
      var wasOpen = wrap && wrap.classList.contains('open');
      Array.prototype.forEach.call(document.querySelectorAll('.prep-chip-wrap.open'), function (el) {
        el.classList.remove('open');
      });
      if (wrap && !wasOpen) { wrap.classList.add('open'); }
    });
  });
  document.addEventListener('click', function (ev) {
    if (ev.target && ev.target.closest && ev.target.closest('.prep-chip-wrap')) { return; }
    Array.prototype.forEach.call(document.querySelectorAll('.prep-chip-wrap.open'), function (el) {
      el.classList.remove('open');
    });
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape') { return; }
    Array.prototype.forEach.call(document.querySelectorAll('.prep-chip-wrap.open'), function (el) {
      el.classList.remove('open');
    });
  });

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
        if (btn) {
          // Gate 11A：下载入口由 UDID 状态机控制显隐；包不存在时仅禁用
          btn.classList.toggle('is-disabled', !rel.available);
        }
      }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 初始化 */
  if (root) {
    var defaultChannel = root.getAttribute('data-default-channel') || 'app';
    var saved = '';
    try { saved = localStorage.getItem('sfa_channel_tab') || ''; } catch (e) { saved = ''; }
    var onlyA = root.getAttribute('data-show-channel-a') === '1'
      && root.getAttribute('data-show-channel-b') === '0';
    var onlyB = root.getAttribute('data-show-channel-a') === '0'
      && root.getAttribute('data-show-channel-b') === '1';
    // Gate 12A：通道 A 不可用（未配置 AGC / 名额已满）时默认且仅允许通道 B
    // Gate 14B：单通道裁剪时直接展示唯一通道
    var initial = onlyA ? 'app' : (onlyB ? 'frp'
      : (channelAUnavailable() ? 'frp' : (saved || defaultChannel)));
    showChannel(initial);
    if (channelAUnavailable()) {
      var tabA = $('channelA');
      if (tabA) {
        tabA.classList.add('full');
        tabA.setAttribute('aria-disabled', 'true');
      }
    }
  }
  refreshQuota();
  refreshReleaseInfo();
})();
