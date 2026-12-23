/* Gate 9E 设置中心：用户设置（全员）、系统设置与邀请码管理（仅管理员，3 个独立标签页）。
 * - 外置脚本遵守 CSP script-src 'self'；密钥只写不读（留空失焦不覆盖原值）。
 * - 去掉「保存」按钮 —— 输入框失焦（blur）或开关/下拉/主题卡片变更（change）后
 *   自动静默保存并在顶部状态胶囊给出轻量「已自动保存」提示，与手机 App 行为一致。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  function esc(t) {
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function api(path, opt) {
    opt = opt || {};
    return fetch(path, {
      method: opt.method || 'GET',
      headers: { 'Content-Type': 'application/json' },
      body: opt.body ? JSON.stringify(opt.body) : undefined,
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (b) {
        return { status: r.status, body: b || {} };
      });
    });
  }

  function setHint(el, text, kind) {
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint' + (kind ? ' ' + kind : '');
  }

  /* Gate 11B：保存状态胶囊改为瞬时提示 —— 平时隐藏，仅修改保存成功后显示，约 2.5 秒后平滑淡出。 */
  var statusTimer = null;
  /* Gate 16B：敏感字段在 placeholder 中直接显示脱敏掩码（如 已配置：7BW****SfhV（留空保持不变）） */
  function maskedPh(masked, fallback) {
    var m = String(masked || '').trim();
    if (m) { return '已配置：' + m + '（留空保持不变）'; }
    return fallback || '';
  }

  function paintStatus(text, kind) {
    var el = $('settingsStatus');
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'settings-status' + (kind ? ' ' + kind : '');
    el.hidden = !text;
    if (text) { el.classList.remove('fade-out'); }
  }
  function hideStatus() {
    var el = $('settingsStatus');
    if (!el) { return; }
    el.classList.add('fade-out');
    clearTimeout(statusTimer);
    statusTimer = setTimeout(function () {
      el.hidden = true;
      el.classList.remove('fade-out');
      el.textContent = '';
      el.className = 'settings-status';
    }, 320);
  }
  function flashStatus(text, kind) {
    paintStatus(text || '已保存', kind || 'ok');
    var el = $('settingsStatus');
    if (el) { el.classList.remove('fade-out'); }
    clearTimeout(statusTimer);
    statusTimer = setTimeout(function () {
      var node = $('settingsStatus');
      if (node && node.classList.contains('ok')) {
        hideStatus();
      }
    }, 2500);
  }

  function fmtTime(seconds) {
    if (!seconds) { return '—'; }
    var d = new Date(Number(seconds) * 1000);
    if (isNaN(d.getTime())) { return '—'; }
    function pad(n) { return (n < 10 ? '0' : '') + n; }
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' +
      pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  function clientId() {
    if (window.SfaTheme && window.SfaTheme.clientId) { return window.SfaTheme.clientId(); }
    return '';
  }

  /* ================================================================ 用户设置 */
  var userRev = 0;

  /* Gate 11B：三态主题卡片（orbital / daylight / auto），与顶栏图标双向联动 */
  function normalizeTheme(value) {
    if (value === 'daylight' || value === 'auto') { return value; }
    return 'orbital';
  }

  function paintThemeCards(theme) {
    var value = normalizeTheme(theme);
    if ($('u-theme')) { $('u-theme').value = value; }
    // Gate 13A：推送频率 / 每日汇总时间 / 离线告警阈值自动保存
    if ($('u-notify-frequency')) {
      $('u-notify-frequency').addEventListener('change', function () {
        syncNotifyFrequencyUi();
        saveUser({ notify_frequency: $('u-notify-frequency').value });
      });
    }
    if ($('u-notify-daily-time')) {
      $('u-notify-daily-time').addEventListener('change', function () {
        var value = String($('u-notify-daily-time').value || '21:00').trim();
        if (!/^\d{1,2}:\d{2}$/.test(value)) {
          paintStatus('每日汇总时间格式应为 HH:MM', 'danger');
          return;
        }
        saveUser({ notify_daily_time: value });
      });
    }
    if ($('u-notify-offline-seconds')) {
      $('u-notify-offline-seconds').addEventListener('change', function () {
        saveUser({ notify_offline_seconds: parseInt($('u-notify-offline-seconds').value, 10) || 0 });
      });
    }
    var cards = document.querySelectorAll('[data-theme-card]');
    Array.prototype.forEach.call(cards, function (card) {
      var on = card.getAttribute('data-theme-card') === value;
      card.classList.toggle('on', on);
      var input = card.querySelector('input[type="radio"]');
      if (input) { input.checked = on; }
    });
  }

  /* Gate 13A：仅「每日汇总」时显示每日汇总时间选择 */
  function syncNotifyFrequencyUi() {
    var field = $('notifyDailyTimeField');
    var freq = $('u-notify-frequency') ? $('u-notify-frequency').value : 'instant';
    if (field) { field.hidden = freq !== 'daily'; }
  }

  function fillUser(s) {
    s = s || {};
    if ($('u-adb-host')) { $('u-adb-host').value = s.adb_host || ''; }
    if ($('u-adb-port')) { $('u-adb-port').value = s.adb_port || 42555; }
    if ($('u-audio')) { $('u-audio').checked = !!s.keep_alive_audio; }
    if ($('u-location')) { $('u-location').checked = !!s.keep_alive_location; }
    if ($('u-reconnect')) { $('u-reconnect').checked = !!s.auto_reconnect; }
    // Gate 12B：邮件通知订阅回显（Gate 13C：仅系统维护通知默认开启，其余默认关闭）
    if ($('u-notify-maintenance')) {
      $('u-notify-maintenance').checked = s.notify_maintenance !== false;
    }
    if ($('u-notify-task-report')) { $('u-notify-task-report').checked = !!s.notify_task_report; }
    if ($('u-notify-tunnel-offline')) { $('u-notify-tunnel-offline').checked = !!s.notify_tunnel_offline; }
    if ($('u-notify-tunnel-online')) { $('u-notify-tunnel-online').checked = !!s.notify_tunnel_online; }
    if ($('u-notify-task-error')) { $('u-notify-task-error').checked = !!s.notify_task_error; }
    // Gate 14D：侧边栏「连接向导」显示开关（默认开启）
    if ($('u-show-onboarding')) { $('u-show-onboarding').checked = s.show_onboarding_nav !== false; }
    // Gate 14I：侧边栏「使用手册」显示开关（默认开启）
    if ($('u-show-manual')) { $('u-show-manual').checked = s.show_manual_nav !== false; }
    // Gate 13A：推送频率 / 每日汇总时间 / 离线告警阈值回显
    if ($('u-notify-frequency')) { $('u-notify-frequency').value = s.notify_frequency || 'instant'; }
    if ($('u-notify-daily-time')) { $('u-notify-daily-time').value = s.notify_daily_time || '21:00'; }
    if ($('u-notify-offline-seconds')) {
      $('u-notify-offline-seconds').value = String(
        s.notify_offline_seconds === 0 || s.notify_offline_seconds ? s.notify_offline_seconds : 120);
    }
    syncNotifyFrequencyUi();
    paintThemeCards(normalizeTheme(s.theme));
    // Gate 13B：用户设置手风琴收起态摘要 + 徽章
    paintUserSummaries(s);
  }

  /* Gate 13B：用户设置各抽屉收起态摘要与徽章（调试连接 / 后台保活与重连 / 邮件通知） */
  function paintUserSummaries(s) {
    s = s || {};
    var host = $('u-adb-host') ? $('u-adb-host').value.trim() : '';
    var port = $('u-adb-port') ? $('u-adb-port').value.trim() : '';
    var dbgSummary = $('debugSummary');
    if (dbgSummary) {
      dbgSummary.textContent = (host || '127.0.0.1') + ' · 端口 ' + (port || '42555');
    }
    var dbgBadge = $('debugBadge');
    if (dbgBadge) {
      var custom = (host && host !== '127.0.0.1') || (port && String(port) !== '42555');
      dbgBadge.textContent = custom ? '已自定义' : '默认';
      dbgBadge.className = 'badge' + (custom ? ' ok' : '');
    }
    var keepOn = 0;
    ['u-audio', 'u-location', 'u-reconnect'].forEach(function (id) {
      var el = $(id);
      if (el && el.checked) { keepOn += 1; }
    });
    var keepSummary = $('keepAliveSummary');
    if (keepSummary) {
      keepSummary.textContent = '已开启 ' + keepOn + ' / 3 项 · 与鸿蒙 App 设置页双向同步';
    }
    var keepBadge = $('keepAliveBadge');
    if (keepBadge) {
      keepBadge.textContent = keepOn > 0 ? ('已开启 ' + keepOn) : '已关闭';
      keepBadge.className = 'badge ' + (keepOn > 0 ? 'ok' : '');
    }
    var notifyOn = 0;
    ['u-notify-maintenance', 'u-notify-task-report', 'u-notify-tunnel-offline',
     'u-notify-tunnel-online', 'u-notify-task-error']
      .forEach(function (id) {
        var el = $(id);
        if (el && el.checked) { notifyOn += 1; }
      });
    var freq = $('u-notify-frequency') ? $('u-notify-frequency').value : 'instant';
    var freqLabel = freq === 'hourly' ? '每小时汇总' : (freq === 'daily' ? '每日汇总' : '即时推送');
    var notifySummary = $('notifySummary');
    if (notifySummary) {
      // Gate 13C：摘要同步显示系统维护通知状态（仅维护通知默认开启）
      var maintOn = !$('u-notify-maintenance') || $('u-notify-maintenance').checked;
      var baseText = notifyOn > 0
        ? ('已开启 ' + notifyOn + ' / 5 项 · ' + freqLabel)
        : '仅邮件渠道 · 全部关闭';
      notifySummary.textContent = baseText + (maintOn ? ' · 维护通知已开' : '');
    }
    var notifyBadge = $('notifyBadge');
    if (notifyBadge) {
      notifyBadge.textContent = notifyOn > 0 ? ('已开启 ' + notifyOn) : '已关闭';
      notifyBadge.className = 'badge ' + (notifyOn > 0 ? 'ok' : '');
    }
    // Gate 14D/14I：界面显示摘要（侧边栏「连接向导」+「使用手册」显示开关）
    var showOnb = !$('u-show-onboarding') || $('u-show-onboarding').checked;
    var showManual = !$('u-show-manual') || $('u-show-manual').checked;
    var displaySummary = $('displaySummary');
    if (displaySummary) {
      var shown = [];
      if (showOnb) { shown.push('「连接向导」'); }
      if (showManual) { shown.push('「使用手册」'); }
      displaySummary.textContent = shown.length
        ? ('侧边栏显示' + shown.join('与'))
        : '侧边栏已隐藏「连接向导」与「使用手册」';
      displaySummary.className = 'drawer-summary' + (shown.length ? '' : ' muted');
    }
    var displayBadge = $('displayBadge');
    if (displayBadge) {
      var bothOn = showOnb && showManual;
      var bothOff = !showOnb && !showManual;
      displayBadge.textContent = bothOn ? '已显示' : (bothOff ? '已隐藏' : '部分隐藏');
      displayBadge.className = 'badge ' + (bothOn ? 'ok' : '');
    }
  }

  /* Gate 14I：侧边栏「使用手册」开关立即生效 */
  function applySidebarManual(show) {
    var link = $('railManualLink');
    if (link) { link.hidden = !show; }
    paintUserSummaries();
  }

  var personalInviteCode = '';
  function paintPersonalInvite(info) {
    var codeEl = $('personalInviteCode');
    var badge = $('personalInviteBadge');
    personalInviteCode = String(info.code || '');
    if (codeEl) { codeEl.textContent = personalInviteCode || '—'; }
    var used = info.status === 'used';
    if (badge) {
      badge.textContent = used ? '已使用' : '未使用';
      badge.className = 'badge ' + (used ? '' : 'ok');
    }
    var chBadge = $('personalInviteChannel');
    if (chBadge) { chBadge.textContent = 'FRP助手'; }
    var summary = $('personalInviteSummary');
    if (summary) {
      summary.textContent = personalInviteCode
        ? ((used ? '已使用 · ' : '可用 · ') + personalInviteCode + ' · 仅限 FRP 通道')
        : '点击展开专属邀请码';
    }
  }

  /* Gate 11B：通道 B（frp助手）时，音频/定位长任务保活置灰禁用并给出提示 */
  function applyChannelAdaptation() {
    var root = $('panelUser');
    var channel = root ? (root.getAttribute('data-channel') || '') : '';
    if (!channel && document.documentElement) {
      channel = document.documentElement.getAttribute('data-user-channel') || '';
    }
    var isFrp = channel === 'frp';
    var hint = $('frpKeepAliveHint');
    if (hint) { hint.hidden = !isFrp; }
    ['u-audio', 'u-location'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.disabled = isFrp;
      var row = el.closest ? el.closest('.setting-row') : null;
      if (row) { row.classList.toggle('disabled', isFrp); }
    });
  }

  function bindPersonalInvite() {
    var btn = $('btnCopyPersonalInvite');
    if (!btn) { return; }
    btn.addEventListener('click', function () {
      if (!personalInviteCode) { return; }
      copyText(personalInviteCode, function (ok) {
        flashStatus(ok ? '已复制专属邀请码' : '复制失败，请手动复制', ok ? 'ok' : 'danger');
      });
    });
  }

  function loadUser() {
    api('/api/v1/settings/user').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        paintStatus('用户设置读取失败', 'danger');
        return;
      }
      userRev = Number(d.revision || 0);
      fillUser(d.settings);
      paintPersonalInvite(d.personal_invite || {});
      // Gate 13B：账号与安全（当前邮箱 / 角色 / 允许通道）
      if (d.account) {
        if ($('u-current-email')) { $('u-current-email').value = d.account.email || ''; }
        var accSummary = $('accountSummary');
        if (accSummary) { accSummary.textContent = d.account.email || ''; }
        var accBadge = $('accountBadge');
        if (accBadge) {
          accBadge.textContent = d.account.is_initial_admin ? '初始管理员'
            : (d.account.is_admin ? '管理员' : '普通用户');
          accBadge.className = 'badge ' + (d.account.is_admin ? 'gold' : '');
        }
      }
      // Gate 12B：SMTP 未配置时提示「管理员未配置 SMTP」
      var smtpHint = $('notifySmtpHint');
      if (smtpHint) { smtpHint.hidden = !!d.smtp_ready; }
      // Gate 11B：加载完成后胶囊保持隐藏（仅保存成功后瞬时提示）
      paintStatus('', '');
    }).catch(function () {
      paintStatus('网络异常，未读取到设置', 'danger');
    });
  }

  function saveUser(patch) {
    var body = { client_id: clientId(), source: 'web' };
    Object.keys(patch).forEach(function (k) { body[k] = patch[k]; });
    paintStatus('保存中…', 'waiting');
    api('/api/v1/settings/user', { method: 'PATCH', body: body }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        paintStatus('保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'danger');
        loadUser();
        return;
      }
      userRev = Number(d.revision || 0);
      fillUser(d.settings);
      flashStatus('已保存 · 修订 ' + userRev, 'ok');
    }).catch(function () {
      paintStatus('网络异常，未保存', 'danger');
    });
  }

  /* Gate 14D：侧边栏「连接向导」显示开关立即生效（保留直连 /app/onboarding 可用） */
  function applySidebarOnboarding(show) {
    var link = $('railOnboardingLink');
    if (link) { link.hidden = !show; }
    var summary = $('displaySummary');
    if (summary) {
      summary.textContent = show ? '侧边栏显示「连接向导」' : '侧边栏已隐藏「连接向导」';
      summary.className = 'drawer-summary' + (show ? '' : ' muted');
    }
    var badge = $('displayBadge');
    if (badge) {
      badge.textContent = show ? '已显示' : '已隐藏';
      badge.className = 'badge ' + (show ? 'ok' : '');
    }
  }

  function bindUser() {
    ['u-adb-host', 'u-adb-port'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      var fire = function () {
        if (id === 'u-adb-port') {
          var port = parseInt(el.value, 10);
          if (!(port >= 1024 && port <= 65535)) {
            paintStatus('端口需在 1024~65535', 'danger');
            return;
          }
          saveUser({ adb_port: port });
        } else {
          saveUser({ adb_host: el.value.trim() });
        }
      };
      el.addEventListener('change', fire);
      el.addEventListener('blur', fire);
    });
    var map = { 'u-audio': 'keep_alive_audio', 'u-location': 'keep_alive_location',
                'u-reconnect': 'auto_reconnect',
                'u-notify-maintenance': 'notify_maintenance',
                'u-notify-task-report': 'notify_task_report',
                'u-notify-tunnel-offline': 'notify_tunnel_offline',
                'u-notify-tunnel-online': 'notify_tunnel_online',
                'u-notify-task-error': 'notify_task_error',
                'u-show-onboarding': 'show_onboarding_nav',
                'u-show-manual': 'show_manual_nav' };
    Object.keys(map).forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        if (el.disabled) { return; }
        var patch = {};
        patch[map[id]] = !!el.checked;
        // Gate 14D：侧边栏「连接向导」开关立即生效（无需刷新）
        if (id === 'u-show-onboarding') { applySidebarOnboarding(!!el.checked); }
        // Gate 14I：侧边栏「使用手册」开关立即生效
        if (id === 'u-show-manual') { applySidebarManual(!!el.checked); }
        saveUser(patch);
      });
    });
    var cards = document.querySelectorAll('[data-theme-card]');
    Array.prototype.forEach.call(cards, function (card) {
      var input = card.querySelector('input[type="radio"]');
      if (!input) { return; }
      input.addEventListener('change', function () {
        if (!input.checked) { return; }
        var value = normalizeTheme(card.getAttribute('data-theme-card'));
        paintThemeCards(value);
        if (window.SfaTheme) { window.SfaTheme.apply(value); }
        saveUser({ theme: value });
      });
    });
    // 顶栏主题按钮切换时，设置页主题卡片同步（Gate 11B：按偏好值 pref 联动，含 auto）
    document.addEventListener('sfa-theme-change', function (ev) {
      var pref = ev && ev.detail && ev.detail.pref;
      if (!pref && window.SfaTheme && window.SfaTheme.current) { pref = window.SfaTheme.current(); }
      paintThemeCards(normalizeTheme(pref));
    });
    applyChannelAdaptation();
    bindAccountSecurity();
    ['u-audio', 'u-location', 'u-reconnect', 'u-notify-maintenance',
     'u-notify-task-report', 'u-notify-tunnel-offline', 'u-notify-tunnel-online',
     'u-notify-task-error', 'u-show-onboarding', 'u-show-manual'].forEach(function (id) {
      var el = $(id);
      if (el) { el.addEventListener('change', function () { paintUserSummaries(); }); }
    });
    if ($('u-adb-host')) { $('u-adb-host').addEventListener('change', paintUserSummaries); }
    if ($('u-adb-port')) { $('u-adb-port').addEventListener('change', paintUserSummaries); }
    if ($('u-notify-frequency')) { $('u-notify-frequency').addEventListener('change', paintUserSummaries); }
  }

  /* Gate 13B：账号与安全 —— 修改登录邮箱（验证码）与管理员修改密码 */
  function bindAccountSecurity() {
    var codeBtn = $('btn-email-code');
    var confirmBtn = $('btn-email-confirm');
    var emailResult = $('emailChangeResult');
    var emailHint = $('emailChangeHint');
    if (codeBtn) {
      var left = 0;
      var timer = null;
      var tick = function () {
        if (left <= 0) {
          clearInterval(timer);
          timer = null;
          codeBtn.disabled = false;
          codeBtn.textContent = '发送验证码';
          return;
        }
        left -= 1;
        codeBtn.textContent = left + ' 秒后重试';
      };
      codeBtn.addEventListener('click', function () {
        if (codeBtn.disabled) { return; }
        var newEmail = $('u-new-email') ? $('u-new-email').value.trim() : '';
        if (!newEmail) {
          setHint(emailResult, '请先填写新登录邮箱', 'err');
          return;
        }
        codeBtn.disabled = true;
        codeBtn.textContent = '发送中…';
        api('/api/v1/settings/user/email/code', { method: 'POST', body: { new_email: newEmail } }).then(function (r) {
          var d = r.body || {};
          if (!d.ok) {
            codeBtn.disabled = false;
            codeBtn.textContent = '发送验证码';
            setHint(emailResult, '发送失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
            return;
          }
          left = d.ttl ? Math.min(60, Math.max(30, Math.floor(Number(d.ttl) / 10))) : 60;
          codeBtn.textContent = left + ' 秒后重试';
          timer = setInterval(tick, 1000);
          setHint(emailResult, '验证码已发送至新邮箱，请查收', 'ok');
          if (emailHint) { emailHint.textContent = '请将新邮箱收到的 6 位验证码填入上方'; }
        }).catch(function () {
          codeBtn.disabled = false;
          codeBtn.textContent = '发送验证码';
          setHint(emailResult, '网络异常，请稍后再试', 'err');
        });
      });
    }
    if (confirmBtn) {
      confirmBtn.addEventListener('click', function () {
        var newEmail = $('u-new-email') ? $('u-new-email').value.trim() : '';
        var code = $('u-email-code') ? $('u-email-code').value.trim() : '';
        if (!newEmail || !code) {
          setHint(emailResult, '请填写新邮箱与验证码', 'err');
          return;
        }
        confirmBtn.disabled = true;
        api('/api/v1/settings/user/email/confirm', { method: 'POST', body: { new_email: newEmail, code: code } }).then(function (r) {
          confirmBtn.disabled = false;
          var d = r.body || {};
          if (!d.ok) {
            setHint(emailResult, '修改失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
            return;
          }
          setHint(emailResult, '登录邮箱已更新为 ' + (d.email || newEmail) + '（设备与任务不受影响）', 'ok');
          if ($('u-current-email')) { $('u-current-email').value = d.email || newEmail; }
          if ($('accountSummary')) { $('accountSummary').textContent = d.email || newEmail; }
          if ($('u-new-email')) { $('u-new-email').value = ''; }
          if ($('u-email-code')) { $('u-email-code').value = ''; }
          flashStatus('登录邮箱已更新', 'ok');
        }).catch(function () {
          confirmBtn.disabled = false;
          setHint(emailResult, '网络异常，修改未完成', 'err');
        });
      });
    }
    var pwdBtn = $('btn-password-change');
    var pwdResult = $('passwordChangeResult');
    var confirmPwdInput = $('u-confirm-password');
    function syncPasswordMatch() {
      var newPwd = $('u-new-password') ? $('u-new-password').value : '';
      var confirmPwd = confirmPwdInput ? confirmPwdInput.value : '';
      if (pwdBtn) {
        var mismatch = !!confirmPwd && !!newPwd && newPwd !== confirmPwd;
        pwdBtn.disabled = mismatch;
        if (mismatch) {
          setHint(pwdResult, '两次输入的新密码不一致', 'err');
          if (pwdResult) { pwdResult.classList.add('pwd-mismatch'); }
          return false;
        }
        if (pwdResult) { pwdResult.classList.remove('pwd-mismatch'); }
        if (confirmPwd && newPwd === confirmPwd) {
          setHint(pwdResult, '两次输入一致', 'ok');
        } else if (pwdResult && pwdResult.textContent === '两次输入的新密码不一致') {
          setHint(pwdResult, '', '');
        }
      }
      return true;
    }
    ['u-new-password', 'u-confirm-password'].forEach(function (id) {
      var el = $(id);
      if (el) { el.addEventListener('input', syncPasswordMatch); }
    });
    if (pwdBtn) {
      pwdBtn.addEventListener('click', function () {
        var oldPwd = $('u-old-password') ? $('u-old-password').value : '';
        var newPwd = $('u-new-password') ? $('u-new-password').value : '';
        var confirmPwd = confirmPwdInput ? confirmPwdInput.value : '';
        if (!newPwd) {
          setHint(pwdResult, '请填写新管理员密码', 'err');
          return;
        }
        if (confirmPwd && confirmPwd !== newPwd) {
          setHint(pwdResult, '两次输入的新密码不一致', 'err');
          if (pwdResult) { pwdResult.classList.add('pwd-mismatch'); }
          if (pwdBtn) { pwdBtn.disabled = true; }
          return;
        }
        pwdBtn.disabled = true;
        api('/api/v1/settings/user/password', { method: 'POST', body: { old_password: oldPwd, new_password: newPwd, confirm_password: confirmPwd } }).then(function (r) {
          pwdBtn.disabled = false;
          var d = r.body || {};
          if (!d.ok) {
            setHint(pwdResult, '修改失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
            return;
          }
          setHint(pwdResult, d.msg || '管理员密码已更新', 'ok');
          if ($('u-old-password')) { $('u-old-password').value = ''; }
          if ($('u-new-password')) { $('u-new-password').value = ''; }
          if (confirmPwdInput) { confirmPwdInput.value = ''; }
          flashStatus('管理员密码已更新', 'ok');
        }).catch(function () {
          pwdBtn.disabled = false;
          setHint(pwdResult, '网络异常，修改未完成', 'err');
        });
      });
    }
  }

  /* ================================================================ 三个独立标签页 */
  var adminLoaded = false;
  var invitesLoaded = false;

  function switchTab(name) {
    var buttons = document.querySelectorAll('[data-settings-tab]');
    Array.prototype.forEach.call(buttons, function (b) {
      var on = b.getAttribute('data-settings-tab') === name;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-settings-panel]'), function (p) {
      p.hidden = p.getAttribute('data-settings-panel') !== name;
    });
    if (name === 'admin' && !adminLoaded) {
      adminLoaded = true;
      loadAdmin();
    }
    // Gate 14B：邀请码管理为独立 Tab；Gate 14C：用户管理迁至 /app/users 独立页
    if (name === 'invites' && !invitesLoaded) {
      invitesLoaded = true;
      loadInvites();
      syncInviteChannelGate();
    }
  }

  /* ================================================================ 系统设置 */
  var presets = [];
  // Gate 16A：最近一次系统设置快照（视觉模型弹窗打开/校验时回填使用）
  var adminSettings = {};
  // Gate 14B：S3 供应商预设（由 /api/v1/admin/settings 的 s3_presets 下发）
  var s3Presets = {};
  var s3PresetKeys = ['bitiful', 'qiniu', 'cos', 'oss', 'r2', 'custom'];

  function paintVlmSummary(s) {
    s = s || {};
    var el = $('vlmSummary');
    if (!el) { return; }
    if (!s.vlm_enabled) {
      el.textContent = '未启用 · 点击编辑配置';
      el.className = 'drawer-summary muted';
      return;
    }
    var model = s.vlm_model || '未设置模型';
    var label = (s.vlm_ready ? '已就绪 · ' : '配置不完整 · ') + model;
    // Gate 14H：摘要同步展示备用模型状态（已就绪 · glm-4v-flash · 备 <model>）
    if (s.vision_fallback_enabled) {
      label += s.vision_fallback_ready
        ? (' · 备 ' + (s.vision_fallback_model || '已启用'))
        : ' · 备配置不完整';
    }
    el.textContent = label;
    el.className = 'drawer-summary' + (s.vlm_ready ? '' : ' muted');
  }

  function paintSmtpSummary(s) {
    s = s || {};
    var el = $('smtpSummary');
    if (!el) { return; }
    if (!s.smtp_enabled) {
      el.textContent = '未启用 · 点击编辑配置';
      el.className = 'drawer-summary muted';
      return;
    }
    var host = s.smtp_host || '未设置服务器';
    var port = s.smtp_port || 465;
    el.textContent = '已启用 · ' + host + ':' + port;
    el.className = 'drawer-summary';
  }

  /* Gate 16A：视觉模型状态灯（绿色已连通+延迟 / 红色连接失败 / 灰色未测试） */
  function paintVlmStatus(role, status, latency) {
    var fb = role === 'fallback';
    var host = $(fb ? 'vlmFallbackStatus' : 'vlmPrimaryStatus');
    var text = $(fb ? 'vlmFallbackStatusText' : 'vlmPrimaryStatusText');
    var st = status === 'ok' ? 'ok' : (status === 'error' ? 'error' : '');
    var ms = parseInt(latency, 10);
    if (isNaN(ms) || ms < 0) { ms = 0; }
    if (host) { host.setAttribute('data-status', st); }
    if (text) {
      if (st === 'ok') { text.textContent = '已连通' + (ms ? ' · ' + ms + 'ms' : ''); }
      else if (st === 'error') { text.textContent = '连接失败'; }
      else { text.textContent = '未测试'; }
    }
  }

  function paintVlmCard(role, s) {
    s = s || {};
    var fb = role === 'fallback';
    var model = fb ? (s.vision_fallback_model || '') : (s.vlm_model || '');
    var base = fb ? (s.vision_fallback_base_url || '') : (s.vlm_base_url || '');
    var elModel = $(fb ? 'vlmFallbackModel' : 'vlmPrimaryModel');
    var elBase = $(fb ? 'vlmFallbackBase' : 'vlmPrimaryBase');
    if (elModel) { elModel.textContent = model || '未配置'; }
    if (elModel) { elModel.title = model || ''; }
    if (elBase) {
      elBase.textContent = base || '—';
      elBase.title = base || '';
    }
    paintVlmStatus(role, fb ? s.vision_fallback_last_status : s.vlm_last_status,
      fb ? s.vision_fallback_last_latency_ms : s.vlm_last_latency_ms);
  }

  function paintVlm(s) {
    s = s || {};
    paintVlmSummary(s);
    if ($('a-vlm-enabled')) { $('a-vlm-enabled').checked = !!s.vlm_enabled; }
    if ($('a-vlm-timeout')) { $('a-vlm-timeout').value = s.vlm_timeout || 30; }
    if ($('a-vlm-provider')) { $('a-vlm-provider').value = s.vlm_provider || 'zhipu'; }
    if ($('a-vlm-base')) { $('a-vlm-base').value = s.vlm_base_url || ''; }
    if ($('a-vlm-model')) { $('a-vlm-model').value = s.vlm_model || ''; }
    if ($('a-vlm-key')) {
      $('a-vlm-key').value = '';
      $('a-vlm-key').placeholder = s.vlm_has_api_key
        ? maskedPh(s.vlm_api_key_masked, '输入 API Key') : '输入 API Key';
    }
    var badge = $('vlmReadyBadge');
    if (badge) {
      var ready = !!s.vlm_ready;
      badge.textContent = ready ? '已就绪' : (s.vlm_enabled ? '配置不完整' : '未启用');
      badge.className = 'badge ' + (ready ? 'ok' : (s.vlm_enabled ? 'gold' : ''));
    }
    paintPreset(s.vlm_provider || 'zhipu');
    paintVlmCard('primary', s);
    // Gate 14H：备用模型字段回显
    if ($('a-vlm-fb-enabled')) { $('a-vlm-fb-enabled').checked = !!s.vision_fallback_enabled; }
    if ($('a-vlm-fb-timeout')) { $('a-vlm-fb-timeout').value = s.vision_fallback_timeout || 30; }
    if ($('a-vlm-fb-provider')) { $('a-vlm-fb-provider').value = s.vision_fallback_provider || 'zhipu'; }
    if ($('a-vlm-fb-base')) { $('a-vlm-fb-base').value = s.vision_fallback_base_url || ''; }
    if ($('a-vlm-fb-model')) { $('a-vlm-fb-model').value = s.vision_fallback_model || ''; }
    if ($('a-vlm-fb-key')) {
      $('a-vlm-fb-key').value = '';
      $('a-vlm-fb-key').placeholder = s.vision_fallback_has_api_key
        ? maskedPh(s.vision_fallback_api_key_masked, '输入 API Key') : '输入 API Key';
    }
    paintFbPreset(s.vision_fallback_provider || 'zhipu');
    paintVlmCard('fallback', s);
  }

  function paintFbPreset(key) {
    var buttons = document.querySelectorAll('[data-vlm-fb-preset]');
    Array.prototype.forEach.call(buttons, function (b) {
      b.classList.toggle('on', b.getAttribute('data-vlm-fb-preset') === key);
    });
    var note = $('fbPresetNote');
    if (!note) { return; }
    var found = null;
    presets.forEach(function (p) { if (p.key === key) { found = p; } });
    note.textContent = found && found.note ? found.note : '';
  }

  function paintPreset(key) {
    var buttons = document.querySelectorAll('[data-vlm-preset]');
    Array.prototype.forEach.call(buttons, function (b) {
      b.classList.toggle('on', b.getAttribute('data-vlm-preset') === key);
    });
    var note = $('presetNote');
    if (!note) { return; }
    var found = null;
    presets.forEach(function (p) { if (p.key === key) { found = p; } });
    note.textContent = found && found.note ? found.note : '';
  }

  function paintSmtp(s) {
    s = s || {};
    paintSmtpSummary(s);
    if ($('a-smtp-enabled')) { $('a-smtp-enabled').checked = !!s.smtp_enabled; }
    if ($('a-smtp-tls')) { $('a-smtp-tls').checked = s.smtp_use_tls !== false; }
    if ($('a-smtp-host')) { $('a-smtp-host').value = s.smtp_host || ''; }
    if ($('a-smtp-port')) { $('a-smtp-port').value = s.smtp_port || 465; }
    if ($('a-smtp-user')) { $('a-smtp-user').value = s.smtp_username || ''; }
    if ($('a-smtp-from')) { $('a-smtp-from').value = s.smtp_from || ''; }
    if ($('a-smtp-pass')) {
      $('a-smtp-pass').value = '';
      $('a-smtp-pass').placeholder = s.smtp_has_password
        ? maskedPh(s.smtp_password_masked, '输入密码或授权码') : '输入密码或授权码';
    }
    var badge = $('smtpBadge');
    if (badge) {
      var on = !!s.smtp_enabled;
      badge.textContent = on ? '已启用' : '未启用';
      badge.className = 'badge ' + (on ? 'ok' : '');
    }
  }

  function paintPolicy(s) {
    s = s || {};
    if ($('a-reg-enabled')) { $('a-reg-enabled').checked = s.registration_enabled !== false; }
    if ($('a-invite-required')) { $('a-invite-required').checked = s.invite_required !== false; }
    if ($('a-max-parallel')) { $('a-max-parallel').value = s.max_parallel_tasks || 20; }
    if ($('a-donate-url')) { $('a-donate-url').value = s.donate_qr_url || ''; }
    // Gate 14I：手机使用中自动任务避让间隔（秒）
    if ($('a-device-busy-defer')) {
      $('a-device-busy-defer').value = s.device_user_busy_defer_seconds || 180;
    }
    // Gate 16A：手机使用中自动避让总开关（默认开启）
    if ($('a-device-busy-defer-enabled')) {
      $('a-device-busy-defer-enabled').checked = s.device_user_busy_defer_enabled !== false;
    }
    // Gate 12A：收起态一行摘要 + 徽标
    var summary = $('policySummary');
    if (summary) {
      var reg = s.registration_enabled !== false;
      var inv = s.invite_required !== false;
      summary.textContent = (reg ? '开放注册' : '关闭注册') + ' · ' + (inv ? '需邀请码' : '无需邀请码')
        + ' · 并发 ' + (s.max_parallel_tasks || 20);
      summary.className = 'drawer-summary';
    }
    var badge = $('policyBadge');
    if (badge) {
      var open = s.registration_enabled !== false;
      badge.textContent = open ? '开放' : '关闭';
      badge.className = 'badge ' + (open ? 'ok' : '');
    }
  }

  /* Gate 12A：AGC 自动签发配置卡片（兼容 .env 回显；保存后通道 A 立即生效） */
  function paintAgc(s) {
    s = s || {};
    if ($('a-agc-client-id')) { $('a-agc-client-id').value = s.agc_client_id || ''; }
    if ($('a-agc-client-secret')) {
      $('a-agc-client-secret').value = '';
      $('a-agc-client-secret').placeholder = s.agc_has_client_secret
        ? maskedPh(s.agc_client_secret_masked, '输入 Client Secret') : '输入 Client Secret';
    }
    if ($('a-agc-app-id')) { $('a-agc-app-id').value = s.agc_app_id || ''; }
    if ($('a-agc-profile-id')) { $('a-agc-profile-id').value = s.agc_profile_id || ''; }
    if ($('a-agc-resign-cmd')) { $('a-agc-resign-cmd').value = s.agc_resign_cmd || ''; }
    if ($('a-agc-api-base')) { $('a-agc-api-base').value = s.agc_api_base || ''; }
    if ($('a-agc-token-url')) { $('a-agc-token-url').value = s.agc_token_url || ''; }
    var configured = !!s.agc_configured;
    var verified = !!s.agc_verified;
    var summary = $('agcSummary');
    if (summary) {
      summary.textContent = configured
        ? ((verified ? '已验证 · 通道 A 可用' : '已配置 · 待验证（请点「查询调试 Profile」）')
           + (s.agc_env_fallback ? '（来自 .env）' : ''))
        : '未配置 · 通道 A 不可用';
      summary.className = 'drawer-summary' + (verified ? '' : ' muted');
    }
    var badge = $('agcBadge');
    if (badge) {
      badge.textContent = verified ? '已验证' : (configured ? '待验证' : '未配置');
      badge.className = 'badge ' + (verified ? 'ok' : (configured ? 'gold' : ''));
    }
    // Gate 13B：AGC 验证状态同步到邀请码通道门禁
    if ($('panelInvites')) {
      $('panelInvites').setAttribute('data-agc-verified', verified ? '1' : '0');
    }
    syncInviteChannelGate();
  }

  /* Gate 13B：AGC 未验证时禁用 app / any 邀请码选项，默认选中 frp 并提示 */
  function syncInviteChannelGate() {
    var select = $('inv-channel');
    var hint = $('invChannelHint');
    if (!select) { return; }
    var panel = $('panelInvites');
    var verified = panel ? panel.getAttribute('data-agc-verified') === '1' : false;
    Array.prototype.forEach.call(select.options, function (opt) {
      if (opt.getAttribute('data-need-agc') === '1') {
        opt.disabled = !verified;
      }
    });
    if (!verified && select.value !== 'frp') {
      select.value = 'frp';
    }
    if (hint) {
      hint.textContent = verified
        ? 'AGC 已验证通过：可选择通道 A（星空助手）/ 通用通道'
        : '请先在系统设置配置 AGC 并测试通过，再生成通道 A / 通用邀请码（当前仅 FRP 助手通道可用）';
    }
  }

  /* Gate 12E：CF-Server-Monitor 监控接入配置卡片（密码只回显掩码） */
  function paintCf(s) {
    s = s || {};
    if ($('a-cf-enabled')) { $('a-cf-enabled').checked = !!s.cf_monitor_enabled; }
    if ($('a-cf-base-url')) { $('a-cf-base-url').value = s.cf_monitor_base_url || ''; }
    if ($('a-cf-server-id')) { $('a-cf-server-id').value = s.cf_monitor_server_id || ''; }
    if ($('a-cf-app-password')) {
      $('a-cf-app-password').value = '';
      $('a-cf-app-password').placeholder = s.cf_monitor_has_app_password
        ? maskedPh(s.cf_monitor_app_password_masked, '可选') : '可选';
    }
    if ($('a-cf-user-agent')) {
      $('a-cf-user-agent').value = '';
      $('a-cf-user-agent').placeholder = s.cf_monitor_has_user_agent
        ? maskedPh(s.cf_monitor_user_agent_masked, '默认浏览器 UA') : '默认浏览器 UA';
    }
    if ($('a-cf-default-hours')) {
      $('a-cf-default-hours').value = s.cf_monitor_default_hours || '0.167';
    }
    var configured = !!s.cf_monitor_configured;
    var enabled = !!s.cf_monitor_enabled;
    var summary = $('cfMonitorSummary');
    if (summary) {
      summary.textContent = configured
        ? ('已启用 · ' + (s.cf_monitor_base_url || '') + (s.cf_monitor_server_id ? ' · 节点 ' + String(s.cf_monitor_server_id).slice(0, 8) + '…' : ''))
        : (enabled ? '已启用但未填完整地址 / 节点' : '未配置');
      summary.className = 'drawer-summary' + (configured ? '' : ' muted');
    }
    var badge = $('cfMonitorBadge');
    if (badge) {
      badge.textContent = configured ? '已启用' : (enabled ? '待完善' : '未配置');
      badge.className = 'badge ' + (configured ? 'ok' : '');
    }
  }

  function testCf() {
    var result = $('cfTestResult');
    setHint(result, '正在请求已保存的监控配置…');
    api('/api/v1/admin/settings/cf/test', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (d.ok) {
        setHint(result, '连接成功 · ' + (d.server_name || '未命名节点') + ' · ' + (d.latency_ms || 0) + ' ms'
          + (d.history_points ? ' · 历史 ' + d.history_points + ' 点' : ''), 'ok');
      } else {
        setHint(result, '连接失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      setHint(result, '网络异常，测试未完成', 'err');
    });
  }

  /* Gate 12F：查询 AGC 调试 Profile 列表并回填 Profile ID */
  function paintProfileList(items) {
    var host = $('agcProfileList');
    if (!host) { return; }
    host.innerHTML = '';
    if (!items || !items.length) {
      host.hidden = true;
      return;
    }
    items.forEach(function (item) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'profile-item';
      btn.setAttribute('data-profile-id', item.id || '');
      var title = document.createElement('span');
      title.className = 'profile-item-title';
      title.textContent = (item.name || '未命名 Profile') + ' · ID: ' + (item.id || '');
      var sub = document.createElement('span');
      sub.className = 'profile-item-sub';
      var parts = [];
      if (item.cert_name) { parts.push('证书: ' + item.cert_name); }
      if (item.type) { parts.push(String(item.type).toUpperCase()); }
      parts.push('设备 ' + Number(item.device_count || 0) + ' 台');
      if (item.expire_time) {
        try {
          parts.push('到期 ' + new Date(item.expire_time).toLocaleDateString('zh-CN'));
        } catch (e) { /* 忽略 */ }
      }
      sub.textContent = parts.join(' · ');
      btn.appendChild(title);
      btn.appendChild(sub);
      btn.addEventListener('click', function () {
        var pid = item.id || '';
        if (!pid) { return; }
        if ($('a-agc-profile-id')) { $('a-agc-profile-id').value = pid; }
        saveSystemField({ agc_profile_id: pid });
        setHint($('agcDiscoverResult'), '已回填 Profile ID：' + pid, 'ok');
        Array.prototype.forEach.call(host.querySelectorAll('.profile-item'), function (el) {
          el.classList.toggle('on', el === btn);
        });
      });
      host.appendChild(btn);
    });
    host.hidden = false;
  }

  function discoverProfiles() {
    var result = $('agcDiscoverResult');
    setHint(result, '正在向华为 AGC 查询 Profile 列表…');
    var payload = {};
    if ($('a-agc-client-id') && $('a-agc-client-id').value.trim()) {
      payload.client_id = $('a-agc-client-id').value.trim();
    }
    if ($('a-agc-client-secret') && $('a-agc-client-secret').value.trim()) {
      payload.client_secret = $('a-agc-client-secret').value.trim();
    }
    if ($('a-agc-app-id') && $('a-agc-app-id').value.trim()) {
      payload.app_id = $('a-agc-app-id').value.trim();
    }
    if ($('a-agc-api-base') && $('a-agc-api-base').value.trim()) {
      payload.api_base = $('a-agc-api-base').value.trim();
    }
    if ($('a-agc-token-url') && $('a-agc-token-url').value.trim()) {
      payload.token_url = $('a-agc-token-url').value.trim();
    }
    api('/api/v1/admin/settings/agc/discover-profiles', { method: 'POST', body: payload }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        paintProfileList([]);
        setHint(result, '查询失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      var items = d.profiles || [];
      paintProfileList(items);
      if (!items.length) {
        setHint(result, '未查询到 Profile（请确认 App ID 与 AGC 账号一致）', 'err');
        return;
      }
      setHint(result, '已查询到 ' + items.length + ' 个 Profile，点击任意一项回填 Profile ID', 'ok');
    }).catch(function () {
      paintProfileList([]);
      setHint(result, '网络异常，查询未完成', 'err');
    });
  }

  /* Gate 14B：S3 对象存储与聊天清理配置卡片（密钥只回显掩码） */
  function s3ProviderInfo(key) {
    var info = s3Presets[key] || null;
    return info || null;
  }

  function applyS3Preset(key, opts) {
    opts = opts || {};
    var info = s3ProviderInfo(key);
    var ep = $('a-s3-endpoint');
    if (ep && info) {
      ep.setAttribute('placeholder', info.endpoint || 'https://s3.example.com');
      if (opts.fillEndpoint) { ep.value = info.endpoint || ''; }
    }
    var region = $('a-s3-region');
    if (region && info) {
      region.setAttribute('placeholder', info.region || 'us-east-1');
      if (opts.fillRegion) { region.value = info.region || ''; }
    }
    if (opts.applyPathStyle && info && $('a-s3-path-style')) {
      $('a-s3-path-style').checked = info.path_style !== false;
    }
  }

  function paintS3(s) {
    s = s || {};
    if ($('a-s3-enabled')) { $('a-s3-enabled').checked = !!s.s3_enabled; }
    if ($('a-s3-path-style')) { $('a-s3-path-style').checked = s.s3_path_style !== false; }
    if ($('a-s3-provider')) { $('a-s3-provider').value = s.s3_provider || 'bitiful'; }
    if ($('a-s3-endpoint')) { $('a-s3-endpoint').value = s.s3_endpoint || ''; }
    if ($('a-s3-region')) { $('a-s3-region').value = s.s3_region || ''; }
    if ($('a-s3-bucket')) { $('a-s3-bucket').value = s.s3_bucket || ''; }
    if ($('a-s3-access-key-id')) { $('a-s3-access-key-id').value = s.s3_access_key_id || ''; }
    if ($('a-s3-secret-access-key')) {
      $('a-s3-secret-access-key').value = '';
      $('a-s3-secret-access-key').placeholder = s.s3_has_secret_access_key
        ? maskedPh(s.s3_secret_access_key_masked, '输入 Secret Access Key') : '输入 Secret Access Key';
    }
    if ($('a-s3-public-base-url')) { $('a-s3-public-base-url').value = s.s3_public_base_url || ''; }
    if ($('a-chat-retention-days')) { $('a-chat-retention-days').value = String(s.chat_retention_days || 3); }
    if ($('a-chat-cleanup-interval-days')) {
      $('a-chat-cleanup-interval-days').value = String(s.chat_cleanup_interval_days || 3);
    }
    applyS3Preset(s.s3_provider || 'bitiful', {});
    var configured = !!s.s3_configured;
    var enabled = !!s.s3_enabled;
    var summary = $('s3Summary');
    if (summary) {
      summary.textContent = configured
        ? ('已启用 · ' + (s.s3_provider || 'custom') + ' · ' + (s.s3_bucket || ''))
        : (enabled ? '已启用但未填完整配置 · 本地兜底' : '未启用 · 本地 /data/chat_media/');
      summary.className = 'drawer-summary' + (configured ? '' : ' muted');
    }
    var badge = $('s3Badge');
    if (badge) {
      badge.textContent = configured ? '已启用' : (enabled ? '待完善' : '本地存储');
      badge.className = 'badge ' + (configured ? 'ok' : (enabled ? 'gold' : ''));
    }
  }

  function testS3() {
    var result = $('s3TestResult');
    setHint(result, '正在上传 / 读取 / 删除探针对象…');
    var payload = {};
    ['s3_provider', 's3_endpoint', 's3_region', 's3_bucket', 's3_access_key_id',
     's3_secret_access_key'].forEach(function (key) {
      var id = 'a-' + key.replace(/_/g, '-');
      if ($(id) && $(id).value.trim()) { payload[key] = $(id).value.trim(); }
    });
    if ($('a-s3-path-style')) { payload.s3_path_style = !!$('a-s3-path-style').checked; }
    api('/api/v1/admin/settings/s3/test', { method: 'POST', body: payload }).then(function (r) {
      var d = r.body || {};
      if (d.ok) {
        setHint(result, (d.msg || '连接成功') + ' · ' + (d.latency_ms || 0) + ' ms', 'ok');
      } else {
        setHint(result, '连接失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      setHint(result, '网络异常，测试未完成', 'err');
    });
  }

  function runChatCleanup() {
    var result = $('chatCleanupResult');
    var btn = $('btn-chat-cleanup');
    if (btn) { btn.disabled = true; }
    setHint(result, '正在清理过期聊天记录与媒体文件…');
    api('/api/v1/admin/chat/cleanup', { method: 'POST', body: {} }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (d.ok) {
        setHint(result, d.msg || '清理完成', 'ok');
      } else {
        setHint(result, '清理失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      setHint(result, '网络异常，清理未完成', 'err');
    });
  }

  function paintAdminAll(s) {
    adminSettings = s || {};
    paintVlm(s);
    paintSmtp(s);
    paintPolicy(s);
    paintAgc(s);
    paintCf(s);
    paintS3(s);
    paintMaint(s);
    paintFooter(s);
    paintChatSafety(s);
    paintChatBot(s);
  }

  /* ================================================================ Gate 16B：总群智能助手 */
  function paintChatBot(s) {
    s = s || {};
    var enabled = s.chat_bot_enabled !== false;
    var welcome = s.chat_bot_welcome_enabled !== false;
    var auto = !!s.chat_bot_auto_reply_enabled;
    if ($('a-chat-bot-enabled')) { $('a-chat-bot-enabled').checked = enabled; }
    if ($('a-chat-bot-welcome')) { $('a-chat-bot-welcome').checked = welcome; }
    if ($('a-chat-bot-auto')) { $('a-chat-bot-auto').checked = auto; }
    if ($('a-chat-bot-cooldown')) { $('a-chat-bot-cooldown').value = s.chat_bot_cooldown_seconds || 30; }
    if ($('a-chat-bot-daily')) { $('a-chat-bot-daily').value = s.chat_bot_daily_limit || 200; }
    var model = String(s.chat_bot_model || '');
    if ($('chatBotModel')) { $('chatBotModel').textContent = model || '未配置视觉模型'; }
    if ($('chatBotToday')) { $('chatBotToday').textContent = (Number(s.chat_bot_today_used) || 0) + ' 次'; }
    var summary = $('chatBotSummary');
    if (summary) {
      summary.textContent = (enabled ? '已启用' : '已关闭')
        + ' · 欢迎语' + (welcome ? '开' : '关')
        + ' · 追问' + (auto ? '开' : '关')
        + ' · 冷却 ' + (s.chat_bot_cooldown_seconds || 30) + 's'
        + ' · 每日 ' + (s.chat_bot_daily_limit || 200);
    }
    var badge = $('chatBotBadge');
    if (badge) {
      badge.textContent = !enabled ? '已关闭' : (s.chat_bot_ready ? '已就绪' : '缺模型');
      badge.className = 'badge ' + (!enabled ? '' : (s.chat_bot_ready ? 'ok' : 'gold'));
    }
  }

  /* ================================================================ Gate 14I：聊天安全与内容审核 */
  function paintChatSafety(s) {
    s = s || {};
    if ($('a-chat-rate-text10')) { $('a-chat-rate-text10').value = s.chat_rate_text_10s || 5; }
    if ($('a-chat-rate-textmin')) { $('a-chat-rate-textmin').value = s.chat_rate_text_min || 20; }
    if ($('a-chat-rate-image')) { $('a-chat-rate-image').value = s.chat_rate_image_min || 5; }
    if ($('a-chat-image-maxmb')) { $('a-chat-image-maxmb').value = s.chat_image_max_mb || 5; }
    if ($('a-chat-sensitive')) { $('a-chat-sensitive').checked = s.chat_sensitive_enabled !== false; }
    if ($('a-chat-sensitive-words')) { $('a-chat-sensitive-words').value = s.chat_sensitive_words || ''; }
    if ($('a-chat-mod-enabled')) { $('a-chat-mod-enabled').checked = !!s.chat_image_moderation_enabled; }
    if ($('a-chat-mod-mode')) { $('a-chat-mod-mode').value = s.chat_image_moderation_mode || 'vlm'; }
    if ($('a-chat-mod-fail')) { $('a-chat-mod-fail').value = s.chat_image_moderation_fail_policy || 'block'; }
    if ($('a-chat-nsfw-base')) { $('a-chat-nsfw-base').value = s.chat_nsfw_base_url || ''; }
    if ($('a-chat-nsfw-key')) {
      $('a-chat-nsfw-key').value = '';
      $('a-chat-nsfw-key').placeholder = s.chat_nsfw_has_api_key
        ? maskedPh(s.chat_nsfw_api_key_masked, '输入 API Key') : '输入 API Key';
    }
    if ($('a-chat-nsfw-format')) { $('a-chat-nsfw-format').value = s.chat_nsfw_api_format || 'json'; }
    if ($('a-chat-nsfw-threshold')) { $('a-chat-nsfw-threshold').value = s.chat_nsfw_threshold || '0.60'; }
    var summary = $('chatSafetySummary');
    if (summary) {
      var modOn = !!s.chat_image_moderation_enabled;
      var sentOn = s.chat_sensitive_enabled !== false;
      summary.textContent = '限频 ' + (s.chat_rate_text_10s || 5) + ' 条/10秒 · '
        + (s.chat_rate_text_min || 20) + ' 条/分 · 单图 ' + (s.chat_image_max_mb || 5) + 'MB'
        + (sentOn ? ' · 敏感词开' : '') + (modOn ? ' · 图片审核开' : '');
      summary.className = 'drawer-summary';
    }
    var badge = $('chatSafetyBadge');
    if (badge) {
      var strong = !!s.chat_image_moderation_enabled && s.chat_sensitive_enabled !== false;
      badge.textContent = strong ? '审核全开' : (s.chat_sensitive_enabled !== false ? '敏感词开' : '仅限频');
      badge.className = 'badge ' + (strong ? 'ok' : '');
    }
  }

  function testImageModeration() {
    var result = $('imageModerationTestResult');
    setHint(result, '正在用示例图探测审核接口…');
    api('/api/v1/admin/settings/chat-image-moderation/test', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (d.ok) {
        setHint(result, (d.safe ? '审核通过（安全）' : '判定不合规') + ' · '
          + (d.mode === 'external' ? '外部审核接口' : '视觉模型') + ' · '
          + (d.latency_ms || 0) + ' ms' + (d.reason ? ' · ' + d.reason : ''), 'ok');
      } else {
        setHint(result, '测试失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      setHint(result, '网络异常，测试未完成', 'err');
    });
  }

  /* ================================================================ Gate 13C：系统维护模式 */
  function paintMaint(s) {
    var on = !!s.maintenance_enabled;
    if ($('a-maint-enabled')) { $('a-maint-enabled').checked = on; }
    if ($('a-maint-exempt')) {
      $('a-maint-exempt').checked = s.maintenance_exempt_admin_device !== false;
    }
    if ($('a-maint-resume-at')) {
      $('a-maint-resume-at').value = s.maintenance_resume_at ? String(s.maintenance_resume_at) : '';
    }
    if ($('a-maint-message')) {
      $('a-maint-message').value = s.maintenance_message ? String(s.maintenance_message) : '';
    }
    var summary = $('maintSummary');
    if (summary) {
      if (on) {
        summary.textContent = s.maintenance_resume_text || s.maintenance_resume_at
          ? ('维护中 · 预计恢复 ' + String(s.maintenance_resume_at || '').replace('T', ' '))
          : '维护中 · 完成后自动恢复';
        summary.className = 'drawer-summary';
      } else {
        summary.textContent = '未开启';
        summary.className = 'drawer-summary muted';
      }
    }
    var badge = $('maintBadge');
    if (badge) {
      badge.textContent = on ? '维护中' : '未开启';
      badge.className = 'badge ' + (on ? 'gold' : '');
    }
    if ($('btn-maint-start')) {
      $('btn-maint-start').hidden = on;
      $('btn-maint-start').disabled = on;
    }
    if ($('btn-maint-stop')) {
      $('btn-maint-stop').hidden = !on;
      $('btn-maint-stop').disabled = !on;
    }
  }

  function openMaintModal(id) {
    var modal = $(id);
    if (!modal) { return; }
    modal.hidden = false;
  }

  function closeMaintModal(id) {
    var modal = $(id);
    if (modal) { modal.hidden = true; }
  }

  function setMaintResult(text, kind) {
    var el = $('maintResult');
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint maint-result' + (kind ? ' ' + kind : '');
  }

  function startMaintenance() {
    var notify = $('maintStartNotify') ? !!$('maintStartNotify').checked : true;
    var body = {
      resume_at: $('a-maint-resume-at') ? String($('a-maint-resume-at').value || '').trim() : '',
      message: $('a-maint-message') ? String($('a-maint-message').value || '').trim() : '',
      exempt_admin_device: $('a-maint-exempt') ? !!$('a-maint-exempt').checked : true,
      notify: notify
    };
    var btn = $('maintStartConfirm');
    if (btn) { btn.disabled = true; }
    setMaintResult('正在开启维护模式…');
    api('/api/v1/admin/maintenance/start', { method: 'POST', body: body }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        setMaintResult('开启失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      closeMaintModal('maintStartModal');
      flashStatus('系统维护模式已开启', 'ok');
      window.location.reload();
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      setMaintResult('网络异常，开启失败', 'err');
    });
  }

  function stopMaintenance() {
    var notify = $('maintStopNotify') ? !!$('maintStopNotify').checked : true;
    var btn = $('maintStopConfirm');
    if (btn) { btn.disabled = true; }
    setMaintResult('正在结束维护模式…');
    api('/api/v1/admin/maintenance/stop', { method: 'POST', body: { notify: notify } }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        setMaintResult('结束失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      closeMaintModal('maintStopModal');
      flashStatus('系统维护模式已结束', 'ok');
      window.location.reload();
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      setMaintResult('网络异常，结束失败', 'err');
    });
  }

  function bindMaintenance() {
    if ($('a-maint-enabled')) {
      $('a-maint-enabled').addEventListener('change', function () {
        var el = $('a-maint-enabled');
        if (el.checked) {
          // 勾选开启：回退勾选并弹出确认弹窗（默认勾选群发维护通知）
          el.checked = false;
          if ($('maintStartNotify')) { $('maintStartNotify').checked = true; }
          openMaintModal('maintStartModal');
        }
      });
    }
    if ($('btn-maint-start')) {
      $('btn-maint-start').addEventListener('click', function () {
        if ($('maintStartNotify')) { $('maintStartNotify').checked = true; }
        openMaintModal('maintStartModal');
      });
    }
    if ($('btn-maint-stop')) {
      $('btn-maint-stop').addEventListener('click', function () {
        if ($('maintStopNotify')) { $('maintStopNotify').checked = true; }
        openMaintModal('maintStopModal');
      });
    }
    [['maintStartClose', 'maintStartModal'], ['maintStartCancel', 'maintStartModal'],
     ['maintStopClose', 'maintStopModal'], ['maintStopCancel', 'maintStopModal']].forEach(function (pair) {
      var b = $(pair[0]);
      if (b) {
        b.addEventListener('click', function () {
          closeMaintModal(pair[1]);
          if (pair[1] === 'maintStartModal' && $('a-maint-enabled')) {
            $('a-maint-enabled').checked = false;
          }
        });
      }
    });
    ['maintStartModal', 'maintStopModal'].forEach(function (id) {
      var modal = $(id);
      if (modal) {
        modal.addEventListener('click', function (ev) {
          if (ev.target === modal) {
            closeMaintModal(id);
            if (id === 'maintStartModal' && $('a-maint-enabled')) {
              $('a-maint-enabled').checked = false;
            }
          }
        });
      }
    });
    if ($('maintStartConfirm')) { $('maintStartConfirm').addEventListener('click', startMaintenance); }
    if ($('maintStopConfirm')) { $('maintStopConfirm').addEventListener('click', stopMaintenance); }
  }

  function loadAdmin() {
    api('/api/v1/admin/settings').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        paintStatus(r.status === 403 ? '需要管理员权限' : '系统设置读取失败', 'danger');
        return;
      }
      presets = d.presets || [];
      s3Presets = d.s3_presets || {};
      paintAdminAll(d.settings || {});
      paintStatus('已读取系统设置', '');
    }).catch(function () {
      paintStatus('网络异常，未读取到系统设置', 'danger');
    });
  }

  /* 单字段自动保存：只提交发生变化的键，避免覆盖其他端刚改的字段 */
  function saveSystemField(patch) {
    var result = $('systemSaveResult');
    if (result) { setHint(result, '保存中…'); }
    paintStatus('保存中…', 'waiting');
    api('/api/v1/admin/settings', { method: 'PATCH', body: patch }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setHint(result, '保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        paintStatus('保存失败', 'danger');
        return;
      }
      paintAdminAll(d.settings || {});
      flashSaved(result, '已自动保存');
      flashStatus('已自动保存', 'ok');
    }).catch(function () {
      setHint(result, '网络异常，未保存', 'err');
      paintStatus('网络异常，未保存', 'danger');
    });
  }

  function flashSaved(el, text) {
    if (!el) { return; }
    el.textContent = text || '已自动保存';
    el.className = 'hint ok';
    clearTimeout(el._t);
    el._t = setTimeout(function () {
      if (el.textContent === (text || '已自动保存')) { el.textContent = ''; }
    }, 2400);
  }

  function bindAutoField(id, key, kind) {
    var el = $(id);
    if (!el) { return; }
    var fire = function () {
      if (kind === 'bool') {
        var p = {}; p[key] = !!el.checked; saveSystemField(p); return;
      }
      if (kind === 'int') {
        var n = parseInt(el.value, 10);
        if (isNaN(n)) { return; }
        var q = {}; q[key] = n; saveSystemField(q); return;
      }
      var text = el.value.trim();
      // 密钥/密码框留空失焦绝不覆盖原值
      if (kind === 'secret' && !text) { return; }
      var o = {}; o[key] = text; saveSystemField(o);
    };
    el.addEventListener('change', fire);
    el.addEventListener('blur', fire);
  }

  /* ================================================================ Gate 16A：视觉模型弹窗 / 模型拉取 */
  var vlmModalRole = 'primary';

  function vlmFieldId(role, name) {
    return role === 'fallback' ? ('a-vlm-fb-' + name) : ('a-vlm-' + name);
  }

  function fillModelOptions(listId, models) {
    var dl = $(listId);
    if (!dl) { return; }
    dl.innerHTML = '';
    (models || []).forEach(function (m) {
      var opt = document.createElement('option');
      opt.value = String(m);
      dl.appendChild(opt);
    });
  }

  function vlmModelsHint(role) {
    return $(role === 'fallback' ? 'vlmFbModelsHint' : 'vlmModelsHint');
  }

  /* 自动拉取可用模型列表：留空 API Key 时服务端复用已加密保存的对应 Key */
  function fetchVlmModels(role) {
    role = role === 'fallback' ? 'fallback' : 'primary';
    var baseEl = $(vlmFieldId(role, 'base'));
    var keyEl = $(vlmFieldId(role, 'key'));
    var base = baseEl ? baseEl.value.trim() : '';
    var key = keyEl ? keyEl.value.trim() : '';
    var hint = vlmModelsHint(role);
    if (!base) {
      setHint(hint, '填写 Base URL 后自动拉取模型列表', '');
      return;
    }
    setHint(hint, '正在拉取模型列表…', '');
    api('/api/v1/admin/settings/vision/models', {
      method: 'POST', body: { role: role, base_url: base, api_key: key }
    }).then(function (r) {
      var d = r.body || {};
      if (d.ok && d.models && d.models.length) {
        fillModelOptions(role === 'fallback' ? 'vlmFbModelList' : 'vlmModelList', d.models);
        setHint(hint, '已获取 ' + d.models.length + ' 个模型，可从下拉选择或手动输入', 'ok');
      } else {
        setHint(hint, (d.msg || '未获取到模型列表') + '（可手动输入模型名）', 'err');
      }
    }).catch(function () {
      setHint(hint, '网络异常，未获取模型列表（可手动输入模型名）', 'err');
    });
  }

  function openVlmModal(role) {
    role = role === 'fallback' ? 'fallback' : 'primary';
    vlmModalRole = role;
    var modal = $('vlmModal');
    if (!modal) { return; }
    var title = $('vlmModalTitle');
    if (title) { title.textContent = role === 'fallback' ? '配置备用模型' : '配置主模型'; }
    Array.prototype.forEach.call(modal.querySelectorAll('[data-vlm-form]'), function (sec) {
      sec.hidden = sec.getAttribute('data-vlm-form') !== role;
    });
    ['vlmTestResult', 'vlmFbTestResult'].forEach(function (id) {
      var el = $(id);
      if (el) { el.textContent = ''; el.className = 'hint'; el.hidden = true; }
    });
    var resId = role === 'fallback' ? 'vlmFbTestResult' : 'vlmTestResult';
    if ($(resId)) { $(resId).hidden = false; }
    // 用当前系统设置快照回填表单字段（含 placeholder 状态）
    paintVlm(adminSettings || {});
    setHint(vlmModelsHint(role), '', '');
    modal.hidden = false;
    fetchVlmModels(role);
  }

  function closeVlmModal() {
    var modal = $('vlmModal');
    if (modal) { modal.hidden = true; }
  }

  function saveVlmModal() {
    var role = vlmModalRole === 'fallback' ? 'fallback' : 'primary';
    var prefix = role === 'fallback' ? 'vision_fallback_' : 'vlm_';
    var patch = {};
    var providerEl = $(vlmFieldId(role, 'provider'));
    var baseEl = $(vlmFieldId(role, 'base'));
    var modelEl = $(vlmFieldId(role, 'model'));
    var keyEl = $(vlmFieldId(role, 'key'));
    var timeoutEl = $(vlmFieldId(role, 'timeout'));
    if (providerEl) { patch[prefix + 'provider'] = providerEl.value.trim() || 'zhipu'; }
    if (baseEl) { patch[prefix + 'base_url'] = baseEl.value.trim(); }
    if (modelEl) { patch[prefix + 'model'] = modelEl.value.trim(); }
    if (timeoutEl) {
      var t = parseInt(timeoutEl.value, 10);
      if (isNaN(t)) { t = 30; }
      patch[prefix + 'timeout'] = t;
    }
    // 密钥留空不提交，保持原有已加密保存的 Key 不变
    if (keyEl && keyEl.value.trim()) { patch[prefix + 'api_key'] = keyEl.value.trim(); }
    var btn = $('vlmModalSave');
    if (btn) { btn.disabled = true; }
    paintStatus('保存中…', 'waiting');
    api('/api/v1/admin/settings', { method: 'PATCH', body: patch }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        paintStatus('保存失败', 'danger');
        return;
      }
      paintAdminAll(d.settings || {});
      closeVlmModal();
      flashStatus('视觉模型配置已保存', 'ok');
      showToast('视觉模型配置已保存');
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      paintStatus('网络异常，未保存', 'danger');
    });
  }

  function bindVlmControls() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-vlm-edit]'), function (btn) {
      btn.addEventListener('click', function () {
        openVlmModal(btn.getAttribute('data-vlm-edit') || 'primary');
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-vlm-test]'), function (btn) {
      btn.addEventListener('click', function () {
        testVlm(btn.getAttribute('data-vlm-test') || 'primary', false);
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-vlm-refresh]'), function (btn) {
      btn.addEventListener('click', function () {
        fetchVlmModels(btn.getAttribute('data-vlm-refresh') || 'primary');
      });
    });
    // Base URL / API Key 失焦后自动拉取模型列表
    ['primary', 'fallback'].forEach(function (role) {
      [vlmFieldId(role, 'base'), vlmFieldId(role, 'key')].forEach(function (id) {
        var el = $(id);
        if (!el) { return; }
        el.addEventListener('blur', function () { fetchVlmModels(role); });
      });
    });
    var modal = $('vlmModal');
    if (modal) {
      modal.addEventListener('click', function (ev) {
        if (ev.target === modal) { closeVlmModal(); }
      });
      modal.addEventListener('click', function (ev) {
        var presetBtn = ev.target.closest ? ev.target.closest('[data-vlm-preset],[data-vlm-fb-preset]') : null;
        if (!presetBtn) { return; }
        var isFb = presetBtn.hasAttribute('data-vlm-fb-preset');
        var key = presetBtn.getAttribute(isFb ? 'data-vlm-fb-preset' : 'data-vlm-preset') || 'zhipu';
        var base = presetBtn.getAttribute('data-base-url') || '';
        var model = presetBtn.getAttribute('data-model') || '';
        if (isFb) {
          if ($('a-vlm-fb-provider')) { $('a-vlm-fb-provider').value = key; }
          if ($('a-vlm-fb-base')) { $('a-vlm-fb-base').value = base; }
          if ($('a-vlm-fb-model')) { $('a-vlm-fb-model').value = model; }
          paintFbPreset(key);
          fetchVlmModels('fallback');
        } else {
          if ($('a-vlm-provider')) { $('a-vlm-provider').value = key; }
          if ($('a-vlm-base')) { $('a-vlm-base').value = base; }
          if ($('a-vlm-model')) { $('a-vlm-model').value = model; }
          paintPreset(key);
          fetchVlmModels('primary');
        }
      });
    }
    [['vlmModalClose', closeVlmModal], ['vlmModalCancel', closeVlmModal]].forEach(function (pair) {
      var b = $(pair[0]);
      if (b) { b.addEventListener('click', pair[1]); }
    });
    if ($('vlmModalSave')) { $('vlmModalSave').addEventListener('click', saveVlmModal); }
    if ($('btn-vlm-modal-test')) {
      $('btn-vlm-modal-test').addEventListener('click', function () { testVlm(vlmModalRole, true); });
    }
  }

  function testVlm(target, inModal) {
    var role = target === 'fallback' ? 'fallback' : 'primary';
    var result = $(role === 'fallback' ? 'vlmFbTestResult' : 'vlmTestResult');
    if (inModal && result) {
      setHint(result, role === 'fallback' ? '正在探测备用模型…' : '正在探测主模型…');
    }
    api('/api/v1/admin/settings/vlm/test', { method: 'POST', body: { target: role } }).then(function (r) {
      var d = r.body || {};
      var ok = !!d.ok;
      var latency = parseInt(d.latency_ms, 10);
      if (isNaN(latency) || latency < 0) { latency = 0; }
      // 立即刷新卡片状态灯（服务端已持久化最近一次测试结果）
      paintVlmStatus(role, ok ? 'ok' : 'error', latency);
      if (adminSettings) {
        if (role === 'fallback') {
          adminSettings.vision_fallback_last_status = ok ? 'ok' : 'error';
          adminSettings.vision_fallback_last_latency_ms = latency;
        } else {
          adminSettings.vlm_last_status = ok ? 'ok' : 'error';
          adminSettings.vlm_last_latency_ms = latency;
        }
      }
      var msg = ok
        ? ('连接成功 · ' + (d.model || '') + ' · ' + latency + ' ms')
        : ('连接失败：' + (d.msg || d.detail || ('HTTP ' + r.status)));
      if (inModal && result) {
        setHint(result, msg, ok ? 'ok' : 'err');
      } else {
        showToast(msg);
        flashStatus(msg, ok ? 'ok' : 'danger');
      }
    }).catch(function () {
      if (inModal) {
        setHint(result, '网络异常，测试未完成', 'err');
      } else {
        showToast('网络异常，测试未完成');
      }
    });
  }

  /* ================================================================ Gate 14H：站点页脚 */
  function paintFooter(s) {
    s = s || {};
    var text = (s.custom_footer_text || '').trim();
    if ($('a-footer-text')) { $('a-footer-text').value = text; }
    var summary = $('footerSummary');
    if (summary) {
      summary.textContent = text ? ('自定义 · ' + text.slice(0, 18) + (text.length > 18 ? '…' : '')) : '默认页脚';
      summary.className = 'drawer-summary' + (text ? '' : ' muted');
    }
    var badge = $('footerBadge');
    if (badge) {
      badge.textContent = text ? '自定义' : '默认';
      badge.className = 'badge ' + (text ? 'ok' : '');
    }
  }

  function saveFooter(text) {
    var result = $('footerSaveResult');
    setHint(result, '保存中…');
    api('/api/v1/admin/settings', { method: 'PATCH', body: { custom_footer_text: text } }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setHint(result, '保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      paintAdminAll(d.settings || {});
      setHint(result, text ? '页脚已保存，全站即时生效' : '已恢复默认页脚', 'ok');
      showToast(text ? '页脚文案已保存' : '已恢复默认页脚');
      // 同步当前页页脚，无需刷新即可看到效果（自定义 span 与默认链接 span 按 hidden 切换）
      applyFooterDom(String((d.settings || {}).custom_footer_text || '').trim());
    }).catch(function () {
      setHint(result, '网络异常，未保存', 'err');
    });
  }

  function applyFooterDom(custom) {
    var customNode = document.getElementById('siteFootCustom');
    var defaultNode = document.getElementById('siteFootDefault');
    if (customNode) {
      // Gate 14I：自定义页脚为 HTML + CSS（服务端已安全清洗后再下发）
      customNode.innerHTML = custom || '';
      customNode.hidden = !custom;
    }
    if (defaultNode) { defaultNode.hidden = !!custom; }
  }

  function showToast(text) {
    var node = $('sfaToast');
    if (!node) { return; }
    node.textContent = text || '';
    node.hidden = false;
    node.classList.add('show');
    clearTimeout(node._t);
    node._t = setTimeout(function () {
      node.classList.remove('show');
      node.hidden = true;
    }, 2600);
  }

  function testSmtp() {
    var result = $('smtpTestResult');
    var to = $('a-smtp-test-to') ? $('a-smtp-test-to').value.trim() : '';
    if (!to) {
      setHint(result, '请填写收件邮箱', 'err');
      return;
    }
    setHint(result, '正在发送测试邮件…');
    api('/api/v1/admin/settings/smtp/test', { method: 'POST', body: { to: to } }).then(function (r) {
      var d = r.body || {};
      if (d.ok) {
        setHint(result, d.msg || '测试邮件已发送', 'ok');
      } else {
        setHint(result, '发送失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      setHint(result, '网络异常，测试未完成', 'err');
    });
  }

  function setDrawer(name, open) {
    var card = document.querySelector('[data-drawer="' + name + '"]');
    var body = $(name + 'Body');
    if (!card || !body) { return; }
    card.classList.toggle('open', !!open);
    body.hidden = !open;
    var heads = document.querySelectorAll('[data-drawer-toggle="' + name + '"], [data-drawer-btn="' + name + '"]');
    Array.prototype.forEach.call(heads, function (el) {
      el.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    var label = document.querySelector('[data-drawer-label="' + name + '"]');
    if (label) {
      // 邀请码 / 裂变树用「展开 / 收起」，系统设置用「编辑 / 收起」
      var isInvite = name === 'invites' || name === 'fission' || name === 'personal';
      label.textContent = open ? '收起' : (isInvite ? '展开' : '编辑');
    }
  }

  /* Gate 12A：手风琴式互斥展开 —— 展开一张自动收起同面板内其他卡片 */
  function collapseOthers(name, scope) {
    if (!scope) { return; }
    Array.prototype.forEach.call(scope.querySelectorAll('[data-drawer]'), function (card) {
      var other = card.getAttribute('data-drawer');
      if (other && other !== name) { setDrawer(other, false); }
    });
  }

  function toggleDrawer(name) {
    var card = document.querySelector('[data-drawer="' + name + '"]');
    if (!card) { return; }
    var opening = !card.classList.contains('open');
    if (opening) {
      collapseOthers(name, card.parentElement);
    }
    setDrawer(name, opening);
  }

  function bindDrawers() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-drawer-toggle]'), function (head) {
      head.addEventListener('click', function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest('[data-drawer-btn]')) { return; }
        toggleDrawer(head.getAttribute('data-drawer-toggle'));
      });
      head.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          toggleDrawer(head.getAttribute('data-drawer-toggle'));
        }
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-drawer-btn]'), function (btn) {
      btn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        toggleDrawer(btn.getAttribute('data-drawer-btn'));
      });
    });
  }

  function bindAdmin() {
    bindDrawers();
    // Gate 16A：视觉模型双卡片 + 弹窗（配置弹窗内统一保存；启用开关仍即时保存）
    bindAutoField('a-vlm-enabled', 'vlm_enabled', 'bool');
    bindAutoField('a-vlm-fb-enabled', 'vision_fallback_enabled', 'bool');
    bindVlmControls();
    // Gate 14H：站点页脚保存 / 恢复默认
    if ($('btn-save-footer')) {
      $('btn-save-footer').addEventListener('click', function () {
        saveFooter($('a-footer-text') ? $('a-footer-text').value.trim() : '');
      });
    }
    if ($('btn-reset-footer')) {
      $('btn-reset-footer').addEventListener('click', function () {
        if ($('a-footer-text')) { $('a-footer-text').value = ''; }
        saveFooter('');
      });
    }
    // SMTP 自动保存
    bindAutoField('a-smtp-enabled', 'smtp_enabled', 'bool');
    bindAutoField('a-smtp-tls', 'smtp_use_tls', 'bool');
    bindAutoField('a-smtp-host', 'smtp_host', 'text');
    bindAutoField('a-smtp-port', 'smtp_port', 'int');
    bindAutoField('a-smtp-user', 'smtp_username', 'text');
    bindAutoField('a-smtp-from', 'smtp_from', 'text');
    bindAutoField('a-smtp-pass', 'smtp_password', 'secret');
    // 策略自动保存
    bindAutoField('a-reg-enabled', 'registration_enabled', 'bool');
    bindAutoField('a-invite-required', 'invite_required', 'bool');
    bindAutoField('a-max-parallel', 'max_parallel_tasks', 'int');
    bindAutoField('a-donate-url', 'donate_qr_url', 'text');
    bindAutoField('a-device-busy-defer', 'device_user_busy_defer_seconds', 'int');
    bindAutoField('a-device-busy-defer-enabled', 'device_user_busy_defer_enabled', 'bool');
    // Gate 16B：总群智能助手自动保存
    bindAutoField('a-chat-bot-enabled', 'chat_bot_enabled', 'bool');
    bindAutoField('a-chat-bot-welcome', 'chat_bot_welcome_enabled', 'bool');
    bindAutoField('a-chat-bot-auto', 'chat_bot_auto_reply_enabled', 'bool');
    bindAutoField('a-chat-bot-cooldown', 'chat_bot_cooldown_seconds', 'int');
    bindAutoField('a-chat-bot-daily', 'chat_bot_daily_limit', 'int');
    // Gate 14I：聊天安全与内容审核自动保存
    bindAutoField('a-chat-rate-text10', 'chat_rate_text_10s', 'int');
    bindAutoField('a-chat-rate-textmin', 'chat_rate_text_min', 'int');
    bindAutoField('a-chat-rate-image', 'chat_rate_image_min', 'int');
    bindAutoField('a-chat-image-maxmb', 'chat_image_max_mb', 'int');
    bindAutoField('a-chat-sensitive', 'chat_sensitive_enabled', 'bool');
    bindAutoField('a-chat-sensitive-words', 'chat_sensitive_words', 'text');
    bindAutoField('a-chat-mod-enabled', 'chat_image_moderation_enabled', 'bool');
    bindAutoField('a-chat-nsfw-base', 'chat_nsfw_base_url', 'text');
    bindAutoField('a-chat-nsfw-key', 'chat_nsfw_api_key', 'secret');
    bindAutoField('a-chat-nsfw-threshold', 'chat_nsfw_threshold', 'text');
    ['a-chat-mod-mode', 'a-chat-mod-fail', 'a-chat-nsfw-format'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        var keyMap = {
          'a-chat-mod-mode': 'chat_image_moderation_mode',
          'a-chat-mod-fail': 'chat_image_moderation_fail_policy',
          'a-chat-nsfw-format': 'chat_nsfw_api_format'
        };
        var payload = {};
        payload[keyMap[id]] = el.value;
        saveSystemField(payload);
      });
    });
    if ($('btn-test-image-moderation')) {
      $('btn-test-image-moderation').addEventListener('click', testImageModeration);
    }
    // Gate 12A：AGC 自动签发配置自动保存（保存后通道 A 立即生效）
    bindAutoField('a-agc-client-id', 'agc_client_id', 'text');
    bindAutoField('a-agc-client-secret', 'agc_client_secret', 'secret');
    bindAutoField('a-agc-app-id', 'agc_app_id', 'text');
    bindAutoField('a-agc-profile-id', 'agc_profile_id', 'text');
    bindAutoField('a-agc-resign-cmd', 'agc_resign_cmd', 'text');
    bindAutoField('a-agc-api-base', 'agc_api_base', 'text');
    bindAutoField('a-agc-token-url', 'agc_token_url', 'text');
    // Gate 12E：CF-Server-Monitor 监控接入自动保存
    bindAutoField('a-cf-enabled', 'cf_monitor_enabled', 'bool');
    bindAutoField('a-cf-base-url', 'cf_monitor_base_url', 'text');
    bindAutoField('a-cf-server-id', 'cf_monitor_server_id', 'text');
    bindAutoField('a-cf-app-password', 'cf_monitor_app_password', 'secret');
    bindAutoField('a-cf-user-agent', 'cf_monitor_user_agent', 'secret');
    bindAutoField('a-cf-default-hours', 'cf_monitor_default_hours', 'text');
    // Gate 14B：S3 对象存储与聊天清理自动保存
    bindAutoField('a-s3-enabled', 's3_enabled', 'bool');
    bindAutoField('a-s3-path-style', 's3_path_style', 'bool');
    bindAutoField('a-s3-provider', 's3_provider', 'text');
    bindAutoField('a-s3-endpoint', 's3_endpoint', 'text');
    bindAutoField('a-s3-region', 's3_region', 'text');
    bindAutoField('a-s3-bucket', 's3_bucket', 'text');
    bindAutoField('a-s3-access-key-id', 's3_access_key_id', 'text');
    bindAutoField('a-s3-secret-access-key', 's3_secret_access_key', 'secret');
    bindAutoField('a-s3-public-base-url', 's3_public_base_url', 'text');
    bindAutoField('a-chat-retention-days', 'chat_retention_days', 'text');
    bindAutoField('a-chat-cleanup-interval-days', 'chat_cleanup_interval_days', 'text');
    var s3Provider = $('a-s3-provider');
    if (s3Provider) {
      s3Provider.addEventListener('change', function () {
        var key = s3Provider.value || 'custom';
        applyS3Preset(key, { fillEndpoint: true, fillRegion: true, applyPathStyle: true });
        var info = s3ProviderInfo(key);
        var patch = { s3_provider: key };
        if (info) {
          if ($('a-s3-endpoint')) { patch.s3_endpoint = $('a-s3-endpoint').value.trim(); }
          if ($('a-s3-region')) { patch.s3_region = $('a-s3-region').value.trim(); }
          if ($('a-s3-path-style')) { patch.s3_path_style = !!$('a-s3-path-style').checked; }
        }
        saveSystemField(patch);
      });
    }
    if ($('btn-test-s3')) { $('btn-test-s3').addEventListener('click', testS3); }
    // Gate 13C：系统维护模式抽屉与确认弹窗
    bindMaintenance();
    if ($('btn-chat-cleanup')) { $('btn-chat-cleanup').addEventListener('click', runChatCleanup); }
    if ($('btn-test-cf')) { $('btn-test-cf').addEventListener('click', testCf); }
    if ($('btn-discover-profiles')) { $('btn-discover-profiles').addEventListener('click', discoverProfiles); }
    if ($('btn-test-smtp')) { $('btn-test-smtp').addEventListener('click', testSmtp); }
  }

  /* ================================================================ 邀请码 */
  function copyText(text, done) {
    function fallback() {
      try {
        var area = document.createElement('textarea');
        area.value = text;
        area.setAttribute('readonly', '');
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        var ok = document.execCommand('copy');
        document.body.removeChild(area);
        done(!!ok);
      } catch (e) { done(false); }
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, fallback);
    } else {
      fallback();
    }
  }

  function statusClass(status) {
    if (status === 'active') { return 'ok'; }
    if (status === 'revoked') { return 'danger'; }
    if (status === 'expired') { return 'gold'; }
    return '';
  }

  function setInviteResult(text, kind) {
    var el = $('inviteResult');
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'invite-result' + (kind ? ' ' + kind : '');
  }

  /* ================================================================ 邀请码管理（Gate 14D 重构） */
  var inviteItems = [];
  var inviteFilter = 'all';
  var inviteChannel = 'all';
  var inviteQuery = '';
  var inviteMenuCode = '';

  function paintSummary(summary) {
    summary = summary || {};
    if ($('invSumTotal')) { $('invSumTotal').textContent = String(summary.total || 0); }
    if ($('invSumActive')) { $('invSumActive').textContent = String(summary.active || 0); }
    if ($('invSumUsed')) { $('invSumUsed').textContent = String(summary.used || 0); }
    if ($('invSumInactive')) {
      $('invSumInactive').textContent = String(Number(summary.expired || 0) + Number(summary.revoked || 0));
    }
    var summaryEl = $('inviteSummary');
    if (summaryEl) {
      summaryEl.textContent = '总计 ' + Number(summary.total || 0) + ' · 可用 ' + Number(summary.active || 0)
        + ' · 已用 ' + Number(summary.used || 0);
    }
  }

  function syncInviteKpiActive() {
    var active = 'all';
    if (inviteFilter === 'active' || inviteFilter === 'used') { active = inviteFilter; }
    else if (inviteFilter === 'expired' || inviteFilter === 'revoked' || inviteFilter === 'inactive') {
      active = 'inactive';
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-inv-kpi]'), function (card) {
      var on = card.getAttribute('data-inv-kpi') === active;
      card.classList.toggle('on', on);
      card.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if ($('inviteStatusSelect') && $('inviteStatusSelect').value !== inviteFilter) {
      $('inviteStatusSelect').value = inviteFilter;
    }
  }

  function applyInviteFilter() {
    var kw = inviteQuery.trim().toLowerCase();
    var list = inviteItems.filter(function (it) {
      if (inviteFilter === 'active' || inviteFilter === 'used' || inviteFilter === 'expired'
          || inviteFilter === 'revoked') {
        if (it.status !== inviteFilter) { return false; }
      } else if (inviteFilter === 'inactive') {
        if (it.status !== 'expired' && it.status !== 'revoked') { return false; }
      }
      if (inviteChannel !== 'all' && String(it.allowed_channel || 'any') !== inviteChannel) { return false; }
      if (kw) {
        var hay = String(it.code || '') + ' ' + String(it.note || '');
        if (hay.toLowerCase().indexOf(kw) < 0) { return false; }
      }
      return true;
    });
    paintInvites(list);
    syncInviteKpiActive();
  }

  function inviteChannelBadge(it) {
    var ch = it.allowed_channel || 'any';
    var label = it.allowed_channel_label || (ch === 'app' ? '星空助手' : (ch === 'frp' ? 'FRP助手' : '通用'));
    var cls = ch === 'app' ? 'client-badge app' : (ch === 'frp' ? 'client-badge frp' : 'client-badge any');
    return '<span class="badge ' + cls + '">' + esc(label) + '</span>';
  }

  function paintInvites(items) {
    var body = document.querySelector('#invites-table tbody');
    var badge = $('inviteListBadge');
    if (!body) { return; }
    if (!items || !items.length) {
      body.innerHTML = '<tr><td colspan="7" class="empty-cell">没有符合条件的邀请码</td></tr>';
      if (badge) { badge.textContent = '共 0 个'; badge.className = 'badge'; }
      var summaryEmpty = $('inviteListSummary');
      if (summaryEmpty) { summaryEmpty.textContent = '共 0 个'; }
      return;
    }
    body.innerHTML = items.map(function (it) {
      var expiry = it.permanent ? '永久有效' : fmtTime(it.expires_at);
      return '<tr class="invite-row' + (it.status === 'revoked' || it.status === 'expired' ? ' inactive' : '') +
        '" data-invite-code="' + esc(it.code) + '">' +
        '<td><span class="invite-code">' + esc(it.code) + '</span></td>' +
        '<td>' + inviteChannelBadge(it) + '</td>' +
        '<td><span class="badge ' + statusClass(it.status) + '">' + esc(it.status_label) + '</span></td>' +
        '<td class="num mono">' + Number(it.used_count || 0) + ' / ' + Number(it.max_uses || 1) + '</td>' +
        '<td class="small">' + esc(expiry) + '</td>' +
        '<td class="small">' + esc(it.note || '—') + '</td>' +
        '<td class="user-ops-col">' +
          '<button class="icon-btn user-more-btn" type="button" data-inv-menu="' + esc(it.code) +
            '" aria-haspopup="menu" aria-label="更多操作" title="更多操作">⋯</button>' +
        '</td>' +
        '</tr>';
    }).join('');
    if (badge) {
      var active = items.filter(function (it) { return it.status === 'active'; }).length;
      badge.textContent = '可用 ' + active + ' / 共 ' + items.length;
      badge.className = 'badge ' + (active ? 'ok' : '');
      var summary = $('inviteListSummary');
      if (summary) { summary.textContent = '可用 ' + active + ' / 共 ' + items.length; }
    }
  }

  function loadInvites() {
    api('/api/v1/admin/invites').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        var badge = $('inviteListBadge');
        if (badge) { badge.textContent = r.status === 403 ? '需要管理员权限' : '读取失败'; badge.className = 'badge danger'; }
        return;
      }
      inviteItems = d.items || [];
      paintSummary(d.summary || {});
      applyInviteFilter();
      syncInviteChannelGate();
    }).catch(function () {
      var badge = $('inviteListBadge');
      if (badge) { badge.textContent = '网络异常'; badge.className = 'badge danger'; }
    });
  }

  /* 邀请码 ⋯ 三点操作菜单 */
  function closeInviteMenu() {
    var menu = $('inviteActionMenu');
    if (menu) { menu.hidden = true; }
    inviteMenuCode = '';
  }

  function findInvite(code) {
    for (var i = 0; i < inviteItems.length; i++) {
      if (String(inviteItems[i].code) === String(code)) { return inviteItems[i]; }
    }
    return null;
  }

  function openInviteMenu(btn, code) {
    var menu = $('inviteActionMenu');
    if (!menu) { return; }
    var item = findInvite(code) || { code: code, status: 'active' };
    inviteMenuCode = String(code);
    var revokeBtn = menu.querySelector('[data-inv-action="revoke"]');
    var delBtn = menu.querySelector('[data-inv-action="delete"]');
    var copyBtn = menu.querySelector('[data-inv-action="copy"]');
    // 可用 → 撤销；失效（已过期/已撤销/已用完）→ 删除；复制始终可用
    if (revokeBtn) { revokeBtn.hidden = item.status !== 'active'; }
    if (delBtn) { delBtn.hidden = item.status === 'active'; }
    if (copyBtn) { copyBtn.hidden = false; }
    menu.hidden = false;
    var rect = btn.getBoundingClientRect();
    var menuW = menu.offsetWidth || 136;
    var menuH = menu.offsetHeight || 120;
    var left = rect.right - menuW;
    if (left < 8) { left = 8; }
    var top = rect.bottom + 6;
    if (top + menuH > window.innerHeight - 8) { top = Math.max(8, rect.top - menuH - 6); }
    menu.style.left = Math.round(left) + 'px';
    menu.style.top = Math.round(top) + 'px';
  }

  function openInviteModal() {
    var modal = $('inviteModal');
    if (!modal) { return; }
    setInviteResult('');
    modal.hidden = false;
    syncInviteChannelGate();
    if ($('inv-count')) { $('inv-count').focus(); }
  }

  function closeInviteModal() {
    var modal = $('inviteModal');
    if (modal) { modal.hidden = true; }
  }

  function createInvites() {
    var channel = $('inv-channel') ? $('inv-channel').value : 'frp';
    var body = {
      count: parseInt($('inv-count').value, 10) || 1,
      max_uses: parseInt($('inv-uses').value, 10) || 1,
      days: parseInt($('inv-days').value, 10) || 0,
      note: $('inv-note') ? $('inv-note').value.trim() : '',
      allowed_channel: channel
    };
    if (body.days < 0) { body.days = 0; }
    setInviteResult('正在生成…');
    api('/api/v1/admin/invites', { method: 'POST', body: body }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setInviteResult('生成失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      var codes = (d.items || []).map(function (it) { return it.code; });
      setInviteResult('已生成 ' + codes.length + ' 个：' + codes.join('  '), 'ok');
      // Gate 14H：生成成功后自动关闭弹窗，立即刷新列表与 KPI，并弹轻量 Toast
      closeInviteModal();
      // Gate 16A：生成后默认自动复制到剪贴板（单个复制邀请码本身，多个每行一个）
      copyText(codes.join('\n'), function (ok) {
        if (ok) {
          showToast(codes.length > 1
            ? ('已生成并复制 ' + codes.length + ' 个邀请码到剪贴板')
            : '已生成并复制到剪贴板');
          flashStatus('已生成并自动复制到剪贴板', 'ok');
        } else {
          showToast('已生成 ' + codes.length + ' 个邀请码；自动复制失败，请手动点击复制按钮');
          flashStatus('已生成 ' + codes.length + ' 个邀请码（自动复制失败，请手动复制）', 'ok');
        }
      });
      loadInvites();
    }).catch(function () {
      setInviteResult('网络异常，生成未完成', 'err');
    });
  }

  function doRevokeInvite(code) {
    var doRevoke = function () {
      return api('/api/v1/admin/invites/' + encodeURIComponent(code), { method: 'DELETE' }).then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          flashStatus('撤销失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'danger');
          return;
        }
        flashStatus('已撤销 ' + code, 'ok');
        return loadInvites();
      }).catch(function () {
        flashStatus('网络异常，撤销未完成', 'danger');
      });
    };
    // Gate 11A：撤销邀请码为危险操作，统一页内二次确认
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '撤销邀请码',
        message: '撤销后该邀请码 ' + code + ' 立即失效，无法再用于注册，确认撤销吗？',
        okText: '确认撤销',
        danger: true,
        onConfirm: doRevoke
      });
    } else {
      doRevoke();
    }
  }

  function doDeleteInvite(code) {
    var doDelete = function () {
      return api('/api/v1/admin/invites/' + encodeURIComponent(code) + '/purge', { method: 'DELETE' }).then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          flashStatus('删除失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'danger');
          return;
        }
        flashStatus('已删除 ' + code, 'ok');
        return loadInvites();
      }).catch(function () {
        flashStatus('网络异常，删除未完成', 'danger');
      });
    };
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '删除邀请码',
        message: '删除后该记录 ' + code + ' 将从列表永久移除，无法恢复，确认删除吗？',
        okText: '确认删除',
        danger: true,
        onConfirm: doDelete
      });
    } else {
      doDelete();
    }
  }

  function setInviteFilter(next, fromKpi) {
    next = String(next || 'all');
    // 点击当前已激活的 KPI 卡或「总邀请码」→ 切回全部
    if (fromKpi && next === inviteFilter && next !== 'all') { next = 'all'; }
    inviteFilter = next;
    applyInviteFilter();
  }

  function bindInvites() {
    // KPI 筛选卡
    Array.prototype.forEach.call(document.querySelectorAll('[data-inv-kpi]'), function (card) {
      card.addEventListener('click', function () {
        setInviteFilter(card.getAttribute('data-inv-kpi') || 'all', true);
      });
    });
    if ($('inviteStatusSelect')) {
      $('inviteStatusSelect').addEventListener('change', function () {
        setInviteFilter($('inviteStatusSelect').value || 'all', false);
      });
    }
    if ($('inviteChannelSelect')) {
      $('inviteChannelSelect').addEventListener('change', function () {
        inviteChannel = $('inviteChannelSelect').value || 'all';
        applyInviteFilter();
      });
    }
    if ($('inviteSearch')) {
      $('inviteSearch').addEventListener('input', function () {
        inviteQuery = $('inviteSearch').value || '';
        applyInviteFilter();
      });
    }
    var table = $('invites-table');
    if (table) {
      table.addEventListener('click', function (ev) {
        var t = ev.target;
        if (!t || !t.closest) { return; }
        var btn = t.closest('[data-inv-menu]');
        if (!btn) { return; }
        ev.stopPropagation();
        var code = btn.getAttribute('data-inv-menu');
        if (inviteMenuCode && String(inviteMenuCode) === String(code)) {
          closeInviteMenu();
          return;
        }
        openInviteMenu(btn, code);
      });
    }
    var menu = $('inviteActionMenu');
    if (menu) {
      menu.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-inv-action]') : null;
        if (!btn) { return; }
        var action = btn.getAttribute('data-inv-action');
        var code = inviteMenuCode;
        closeInviteMenu();
        if (!code) { return; }
        if (action === 'copy') {
          copyText(code, function (ok) {
            flashStatus(ok ? ('已复制 ' + code) : '复制失败，请手动选中复制', ok ? 'ok' : 'danger');
          });
        } else if (action === 'revoke') {
          doRevokeInvite(code);
        } else if (action === 'delete') {
          doDeleteInvite(code);
        }
      });
    }
    document.addEventListener('click', function (ev) {
      if (!inviteMenuCode) { return; }
      var t = ev.target;
      if (t && t.closest && (t.closest('#inviteActionMenu') || t.closest('[data-inv-menu]'))) { return; }
      closeInviteMenu();
    });
    var listScroll = $('inviteListScroll');
    if (listScroll) { listScroll.addEventListener('scroll', closeInviteMenu); }
    window.addEventListener('resize', closeInviteMenu);
    // 生成邀请码弹窗
    if ($('btn-open-invite-modal')) { $('btn-open-invite-modal').addEventListener('click', openInviteModal); }
    if ($('inviteModalClose')) { $('inviteModalClose').addEventListener('click', closeInviteModal); }
    if ($('inviteCancelBtn')) { $('inviteCancelBtn').addEventListener('click', closeInviteModal); }
    if ($('btn-create-invites')) { $('btn-create-invites').addEventListener('click', createInvites); }
    var modal = $('inviteModal');
    if (modal) {
      modal.addEventListener('click', function (ev) {
        if (ev.target === modal) { closeInviteModal(); }
      });
    }
    // Gate 12C：一键清除已过期 / 已撤销 / 已用完的邀请码（统一页内二次确认）
    var purgeBtn = $('btn-purge-invites');
    if (purgeBtn) {
      purgeBtn.addEventListener('click', function () {
        var expired = inviteItems.filter(function (it) { return it.status === 'expired'; }).length;
        var revoked = inviteItems.filter(function (it) { return it.status === 'revoked'; }).length;
        var used = inviteItems.filter(function (it) { return it.status === 'used'; }).length;
        var total = expired + revoked + used;
        if (!total) {
          flashStatus('没有可清除的失效邀请码（已过期/已撤销/已用完）', 'ok');
          return;
        }
        var doPurge = function () {
          purgeBtn.disabled = true;
          api('/api/v1/admin/invites/purge', { method: 'POST' }).then(function (r) {
            purgeBtn.disabled = false;
            var d = r.body || {};
            if (!d.ok) {
              flashStatus('清除失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'danger');
              return;
            }
            flashStatus(d.msg || ('已清除 ' + Number(d.deleted || 0) + ' 个失效邀请码'), 'ok');
            loadInvites();
          }).catch(function () {
            purgeBtn.disabled = false;
            flashStatus('网络异常，清除未完成', 'danger');
          });
        };
        var message = '将永久删除 ' + total + ' 个失效邀请码（已过期 ' + expired + ' / 已撤销 ' + revoked
          + ' / 已用完 ' + used + '），可用邀请码不受影响，确认清除吗？';
        if (window.SfaConfirm) {
          window.SfaConfirm.open({
            title: '清除已过期邀请码',
            message: message,
            okText: '确认清除',
            danger: true,
            onConfirm: doPurge
          });
        } else {
          doPurge();
        }
      });
    }
  }

  /* ================================================================ 实时同步（其他端修改用户设置） */
  function bindSync() {
    document.addEventListener('sfa-user-settings', function (ev) {
      var data = ev && ev.detail;
      if (!data || !data.settings) { return; }
      if (data.origin_client_id && data.origin_client_id === clientId()) { return; }
      if (Number(data.revision || 0) <= userRev) { return; }
      userRev = Number(data.revision || 0);
      fillUser(data.settings);
      paintStatus('已同步其他端修改 · 修订 ' + userRev, 'ok');
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (!$('settingsRoot')) { return; }
    bindUser();
    bindAdmin();
    bindInvites();
    bindPersonalInvite();
    bindSync();
    syncInviteChannelGate();
    loadUser();
    Array.prototype.forEach.call(document.querySelectorAll('[data-settings-tab]'), function (b) {
      b.addEventListener('click', function () {
        switchTab(b.getAttribute('data-settings-tab'));
      });
    });
  });
})();
