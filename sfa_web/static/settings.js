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
    // Gate 17C：侧边栏「邀请码管理」显示开关（仅管理员渲染，默认开启）
    if ($('u-show-invites')) { $('u-show-invites').checked = s.show_invites_nav !== false; }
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
    // Gate 14D/14I/17C：界面显示摘要（连接向导 / 使用手册 / 管理员专属邀请码管理）
    var showOnb = !$('u-show-onboarding') || $('u-show-onboarding').checked;
    var showManual = !$('u-show-manual') || $('u-show-manual').checked;
    var invitesEl = $('u-show-invites');
    var showInvites = !invitesEl || invitesEl.checked;
    var navNames = ['连接向导', '使用手册'];
    if (invitesEl) { navNames.push('邀请码管理'); }
    var hiddenNames = [];
    if (!showOnb) { hiddenNames.push('「连接向导」'); }
    if (!showManual) { hiddenNames.push('「使用手册」'); }
    if (invitesEl && !showInvites) { hiddenNames.push('「邀请码管理」'); }
    var displaySummary = $('displaySummary');
    if (displaySummary) {
      // 全部显示时只给正向短句；有隐藏时只列出实际被隐藏的菜单名，避免误报
      displaySummary.textContent = hiddenNames.length
        ? ('侧边栏已隐藏' + hiddenNames.join('与'))
        : ('侧边栏菜单全部显示');
      displaySummary.className = 'drawer-summary' + (hiddenNames.length ? ' muted' : '');
    }
    var displayBadge = $('displayBadge');
    if (displayBadge) {
      var allOn = hiddenNames.length === 0;
      var allOff = hiddenNames.length === navNames.length;
      displayBadge.textContent = allOn ? '已显示' : (allOff ? '已隐藏' : '部分隐藏');
      displayBadge.className = 'badge ' + (allOn ? 'ok' : '');
    }
  }

  /* Gate 14I：侧边栏「使用手册」开关立即生效 */
  function applySidebarManual(show) {
    var link = $('railManualLink');
    if (link) { link.hidden = !show; }
    paintUserSummaries();
  }

  /* Gate 17C：侧边栏「邀请码管理」开关立即生效（管理员专属；直连 /app/invites 不受影响） */
  function applySidebarInvites(show) {
    var link = $('railInvitesLink');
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
      // Gate 17B：普通用户也能看到「发信通道」真实状态（不再卡在「读取中…」）
      paintNotifyChannel(d.smtp || { ready: !!d.smtp_ready });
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
                'u-show-manual': 'show_manual_nav',
                'u-show-invites': 'show_invites_nav' };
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
        // Gate 17C：侧边栏「邀请码管理」开关立即生效
        if (id === 'u-show-invites') { applySidebarInvites(!!el.checked); }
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
     'u-notify-task-error', 'u-show-onboarding', 'u-show-manual',
     'u-show-invites'].forEach(function (id) {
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

  /* ================================================================ 五个职责一一对应的一级 Tab（Gate 17A） */
  var adminLoaded = false;
  var envLoaded = false;
  var ADMIN_TABS = { site: 1, capability: 1, data: 1, samples: 1, env: 1 };

  function switchTab(name) {
    if (!name) { return; }
    var buttons = document.querySelectorAll('[data-settings-tab]');
    Array.prototype.forEach.call(buttons, function (b) {
      var on = b.getAttribute('data-settings-tab') === name;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-settings-panel]'), function (p) {
      p.hidden = p.getAttribute('data-settings-panel') !== name;
    });
    if (ADMIN_TABS[name] && !adminLoaded) {
      adminLoaded = true;
      loadAdmin();
    }
    if (name === 'samples' && window.SfaSamples) {
      window.SfaSamples.ensureLoaded();
    }
    if (name === 'env' && !envLoaded) {
      envLoaded = true;
      loadRuntimeEnv();
    }
  }

  /* ================================================================ 系统设置 */
  // Gate 23A：模型配置供应商目录（仅聊天机器人与敏感词/图片审核使用；默认不预填任何模型）
  var modelProviders = [];
  // 最近一次系统设置快照（模型弹窗打开/校验时回填使用）
  var adminSettings = {};
  // Gate 14B：S3 供应商预设（由 /api/v1/admin/settings 的 s3_presets 下发）
  var s3Presets = {};
  var s3PresetKeys = ['bitiful', 'qiniu', 'cos', 'oss', 'r2', 'custom'];

  function vlmProviderByKey(key) {
    for (var i = 0; i < modelProviders.length; i++) {
      if (String(modelProviders[i].key) === String(key)) { return modelProviders[i]; }
    }
    return null;
  }

  function vlmRoleView(s, role) {
    s = s || {};
    var fb = role === 'fallback';
    var view = {
      role: role,
      enabled: !!s[fb ? 'vision_fallback_enabled' : 'vlm_enabled'],
      provider: String(s[fb ? 'vision_fallback_provider' : 'vlm_provider'] || ''),
      base: String(s[fb ? 'vision_fallback_base_url' : 'vlm_base_url'] || ''),
      model: String(s[fb ? 'vision_fallback_model' : 'vlm_model'] || ''),
      timeout: parseInt(s[fb ? 'vision_fallback_timeout' : 'vlm_timeout'], 10) || 30,
      hasKey: !!s[fb ? 'vision_fallback_has_api_key' : 'vlm_has_api_key'],
      masked: String(s[fb ? 'vision_fallback_api_key_masked' : 'vlm_api_key_masked'] || ''),
      ready: !!s[fb ? 'vision_fallback_ready' : 'vlm_ready'],
      status: String(s[fb ? 'vision_fallback_last_status' : 'vlm_last_status'] || ''),
      latency: parseInt(s[fb ? 'vision_fallback_last_latency_ms' : 'vlm_last_latency_ms'], 10) || 0
    };
    view.configured = !!(view.base && view.model && view.hasKey);
    return view;
  }

  function paintVlmSummary(s) {
    var el = $('vlmSummary');
    var badge = $('vlmReadyBadge');
    var primary = vlmRoleView(s, 'primary');
    var fallback = vlmRoleView(s, 'fallback');
    if (el) {
      if (!primary.configured && !fallback.configured) {
        el.textContent = '未配置';
        el.className = 'drawer-summary muted';
      } else {
        var parts = [];
        parts.push(primary.configured ? ('主 ' + primary.model + (primary.enabled ? '' : '（未启用）')) : '主 未配置');
        if (fallback.configured) {
          parts.push('备 ' + fallback.model + (fallback.enabled ? '' : '（未启用）'));
        }
        el.textContent = (primary.enabled && primary.ready ? '已就绪 · ' : '') + parts.join(' · ');
        el.className = 'drawer-summary' + (primary.enabled && primary.ready ? '' : ' muted');
      }
    }
    if (badge) {
      if (primary.enabled && primary.ready) {
        badge.textContent = '已启用';
        badge.className = 'badge ok';
      } else if (primary.configured || fallback.configured) {
        badge.textContent = '已配置';
        badge.className = 'badge';
      } else {
        badge.textContent = '未配置';
        badge.className = 'badge';
      }
    }
  }

  /* Gate 16A：模型状态灯（绿色已连通+延迟 / 红色连接失败 / 灰色未测试） */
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
    var view = vlmRoleView(s, role);
    var fb = role === 'fallback';
    var elModel = $(fb ? 'vlmFallbackModel' : 'vlmPrimaryModel');
    var elBase = $(fb ? 'vlmFallbackBase' : 'vlmPrimaryBase');
    if (elModel) {
      elModel.textContent = view.model || '未配置';
      elModel.title = view.model || '';
    }
    if (elBase) {
      elBase.textContent = view.base || '—';
      elBase.title = view.base || '';
    }
    var toggle = $(fb ? 'a-vlm-fb-enabled' : 'a-vlm-enabled');
    if (toggle) {
      toggle.checked = view.enabled;
      toggle.disabled = !view.configured;
    }
    var editBtn = $(fb ? 'btn-vlm-config-fallback' : 'btn-vlm-config-primary');
    if (editBtn) { editBtn.textContent = view.configured ? '编辑' : '配置'; }
    var testBtn = $(fb ? 'btn-test-vlm-fb' : 'btn-test-vlm');
    if (testBtn) { testBtn.disabled = !view.configured; }
    var clearBtn = $(fb ? 'btn-vlm-clear-fallback' : 'btn-vlm-clear-primary');
    if (clearBtn) {
      clearBtn.disabled = !view.configured;
      if (clearConfirm.role !== role) { clearBtn.textContent = '清空'; clearBtn.classList.remove('vlm-clear-armed'); }
    }
    paintVlmStatus(role, view.status, view.latency);
  }

  function paintVlm(s) {
    s = s || {};
    paintVlmSummary(s);
    paintVlmCard('primary', s);
    paintVlmCard('fallback', s);
    var swapBtn = $('btn-vlm-swap');
    if (swapBtn) {
      var p = vlmRoleView(s, 'primary');
      var f = vlmRoleView(s, 'fallback');
      swapBtn.disabled = !(p.configured || f.configured);
    }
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
    // Gate 22A-fix5：开放注册开启=免邀请码；关闭=邀请码必填（「注册需要邀请码」随开放注册派生，只读）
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
      summary.textContent = reg ? '开放注册 · 免邀请码 · 仅限 FRP 助手' : '开放注册关闭 · 仅限邀请码注册';
      summary.className = 'drawer-summary';
    }
    var badge = $('policyBadge');
    if (badge) {
      var open = s.registration_enabled !== false;
      badge.textContent = open ? '开放' : '关闭';
      badge.className = 'badge ' + (open ? 'ok' : '');
    }
    // Gate 17A：拆分后的「并发与调度」卡摘要
    var dispatch = $('dispatchSummary');
    if (dispatch) {
      var deferOn = s.device_user_busy_defer_enabled !== false;
      dispatch.textContent = '并发 ' + (s.max_parallel_tasks || 20)
        + ' · 避让' + (deferOn ? ('开 · ' + (s.device_user_busy_defer_seconds || 180) + 's') : '关');
      dispatch.className = 'drawer-summary';
    }
    var dispatchBadge = $('dispatchBadge');
    if (dispatchBadge) {
      var defer = s.device_user_busy_defer_enabled !== false;
      dispatchBadge.textContent = defer ? '避让开' : '避让关';
      dispatchBadge.className = 'badge ' + (defer ? 'ok' : '');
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
  }

  /* Gate 12E：CF-Server-Monitor 监控接入配置卡片（密码只回显掩码） */
  function paintCf(s) {
    s = s || {};
    if ($('a-cf-enabled')) { $('a-cf-enabled').checked = !!s.cf_monitor_enabled; }
    if ($('a-cf-base-url')) { $('a-cf-base-url').value = s.cf_monitor_base_url || ''; }
    if ($('a-cf-server-id')) { $('a-cf-server-id').value = s.cf_monitor_server_id || ''; }
    if ($('a-cf-relay-server-id')) { $('a-cf-relay-server-id').value = s.cf_monitor_relay_server_id || ''; }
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
        ? ('已启用 · ' + (s.cf_monitor_base_url || '')
           + (s.cf_monitor_server_id ? ' · 源站 ' + String(s.cf_monitor_server_id).slice(0, 8) + '…' : '')
           + (s.cf_monitor_relay_server_id ? ' · 中转 ' + String(s.cf_monitor_relay_server_id).slice(0, 8) + '…' : ''))
        : (enabled ? '已启用但未填完整地址 / 节点' : '未配置');
      summary.className = 'drawer-summary' + (configured ? '' : ' muted');
    }
    var badge = $('cfMonitorBadge');
    if (badge) {
      badge.textContent = configured ? '已启用' : (enabled ? '待完善' : '未配置');
      badge.className = 'badge ' + (configured ? 'ok' : '');
    }
  }

  /* Gate 20I：中转流量守护与自动切回（阿里云 CDT） */
  function paintRelayGuard(s) {
    s = s || {};
    if ($('a-rg-enabled')) { $('a-rg-enabled').checked = !!s.relay_guard_enabled; }
    if ($('a-rg-dry-run')) { $('a-rg-dry-run').checked = s.relay_guard_dry_run !== false; }
    if ($('a-rg-aliyun-ak')) { $('a-rg-aliyun-ak').value = s.relay_guard_aliyun_ak || ''; }
    if ($('a-rg-aliyun-sk')) {
      $('a-rg-aliyun-sk').value = '';
      $('a-rg-aliyun-sk').placeholder = s.relay_guard_has_aliyun_sk
        ? maskedPh(s.relay_guard_aliyun_sk_masked, '留空保持不变') : '留空保持不变';
    }
    if ($('a-rg-aliyun-region')) {
      $('a-rg-aliyun-region').value = s.relay_guard_aliyun_region || 'ap-northeast-1';
    }
    if ($('a-rg-ecs-instance-id')) {
      $('a-rg-ecs-instance-id').value = s.relay_guard_ecs_instance_id || '';
    }
    if ($('a-rg-threshold-gb')) {
      $('a-rg-threshold-gb').value = s.relay_guard_threshold_gb == null ? 190 : s.relay_guard_threshold_gb;
    }
    if ($('a-rg-recovery-gb')) {
      $('a-rg-recovery-gb').value = s.relay_guard_recovery_gb == null ? 20 : s.relay_guard_recovery_gb;
    }
    if ($('a-rg-poll-minutes')) {
      $('a-rg-poll-minutes').value = s.relay_guard_poll_minutes == null ? 10 : s.relay_guard_poll_minutes;
    }
    if ($('a-rg-cf-zone-id')) { $('a-rg-cf-zone-id').value = s.relay_guard_cf_zone_id || ''; }
    if ($('a-rg-cf-token')) {
      $('a-rg-cf-token').value = '';
      $('a-rg-cf-token').placeholder = s.relay_guard_has_cf_token
        ? maskedPh(s.relay_guard_cf_token_masked, '留空保持不变') : '留空保持不变';
    }
    if ($('a-rg-web-domain')) {
      $('a-rg-web-domain').value = s.relay_guard_web_domain || 'sky.mozuiapp.com';
    }
    if ($('a-rg-origin-cname')) {
      $('a-rg-origin-cname').value = s.relay_guard_origin_cname || '67edc7ad.d52523.alidns.io';
    }
    if ($('a-rg-relay-ip')) {
      $('a-rg-relay-ip').value = s.relay_guard_relay_ip || '8.211.128.11';
    }
    var enabled = !!s.relay_guard_enabled;
    var dry = s.relay_guard_dry_run !== false;
    var summary = $('rgSummary');
    if (summary) {
      var sourceLabel = s.relay_guard_aliyun_configured ? ' · 阿里云 CDT' : ' · 回退 Monitor';
      summary.textContent = !enabled
        ? (s.relay_guard_aliyun_configured ? '已配置 · 未启用' : '未启用')
        : (dry ? '演练模式 · 仅预警' : '守护中') + sourceLabel;
      summary.className = 'drawer-summary' + (enabled ? '' : ' muted');
    }
    var badge = $('rgBadge');
    if (badge) {
      badge.textContent = !enabled ? '未启用' : (dry ? '演练' : '守护');
      badge.className = 'badge ' + (!enabled ? '' : (dry ? 'gold' : 'ok'));
    }
  }

  function testRelayGuard() {
    var result = $('rgTestResult');
    setHint(result, '正在测试阿里云 CDT / ECS 与 Cloudflare…');
    api('/api/admin/relay-guard/test', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      var parts = [];
      if (d.aliyun && d.aliyun.configured) {
        parts.push('阿里云 CDT ' + (d.aliyun.ok
          ? ('正常 · ' + (d.aliyun.traffic_gb == null ? '--' : d.aliyun.traffic_gb + ' GB')
             + ' · ECS ' + (d.aliyun.ecs_status || '未知'))
          : ('失败：' + (d.aliyun.msg || ''))));
      }
      if (d.cloudflare && d.cloudflare.configured) {
        parts.push('Cloudflare ' + (d.cloudflare.ok
          ? ('正常 · ' + (((d.cloudflare.records || []).length) || 0) + ' 条记录')
          : ('失败：' + (d.cloudflare.msg || ''))));
      }
      if (!parts.length) { parts.push(d.msg || '未配置凭据'); }
      setHint(result, parts.join(' · '), d.ok ? 'ok' : 'err');
    }).catch(function () {
      setHint(result, '网络异常，测试未完成', 'err');
    });
  }

  function relayGuardAction(action, label, confirmText) {
    var result = $('rgActionResult');
    var run = function () {
      setHint(result, '正在执行：' + label + '…');
      api('/api/admin/relay-guard/action', { method: 'POST', body: { action: action } }).then(function (r) {
        var d = r.body || {};
        setHint(result, d.ok ? (d.msg || '已执行')
          : ('失败：' + (d.msg || d.detail || ('HTTP ' + r.status))), d.ok ? 'ok' : 'err');
        loadAdmin();
      }).catch(function () {
        setHint(result, '网络异常，未执行', 'err');
      });
    };
    if (window.SfaConfirm && typeof window.SfaConfirm.open === 'function') {
      window.SfaConfirm.open({
        title: '中转流量守护',
        message: confirmText,
        okText: '确认执行',
        cancelText: '取消',
        danger: true,
        onConfirm: run
      });
    }
  }

  function testCf() {
    var result = $('cfTestResult');
    setHint(result, '正在请求已保存的监控配置…');
    api('/api/v1/admin/settings/cf/test', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      var relayText = '';
      if (d.relay_configured) {
        relayText = ' · 中转 ' + (d.relay_online
          ? ('在线' + (d.relay_name ? '（' + d.relay_name + '）' : ''))
          : '离线');
      }
      if (d.ok) {
        setHint(result, '连接成功 · 源站 ' + (d.server_name || '未命名节点') + ' · ' + (d.latency_ms || 0) + ' ms'
          + (d.history_points ? ' · 历史 ' + d.history_points + ' 点' : '') + relayText, 'ok');
      } else {
        var detail = d.msg || d.detail || ('HTTP ' + r.status);
        if (d.server_name && !d.relay_online && d.relay_configured) {
          detail += ' · 源站在线（' + d.server_name + '）' + relayText;
        }
        setHint(result, '连接失败：' + detail, 'err');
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

  /* Gate 17B：邮件通知卡「发信通道」只读状态（普通用户与管理员共用一套渲染） */
  function paintNotifyChannel(info) {
    var chan = $('notifyChannelState');
    if (!chan) { return; }
    info = info || {};
    var ready = !!info.ready;
    var host = String(info.host || '').trim();
    var port = parseInt(info.port, 10) || 0;
    var text;
    if (ready) {
      text = '已配置' + (host ? (' · ' + host + (port ? (':' + port) : '')) : '');
    } else {
      text = '未配置';
    }
    chan.textContent = text;
    chan.className = ready ? 'ok' : 'bad';
  }

  function paintAdminAll(s) {
    adminSettings = s || {};
    // Gate 17A/17B：账号 → 邮件通知卡内的「发信通道」只读状态
    paintNotifyChannel({
      ready: !!(s && s.smtp_enabled && String(s.smtp_host || '').trim()),
      host: (s && s.smtp_host) || '',
      port: (s && s.smtp_port) || 0
    });
    paintVlm(s);
    paintSmtp(s);
    paintPolicy(s);
    paintAgc(s);
    paintCf(s);
    paintRelayGuard(s);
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
    if ($('a-chat-bot-enabled')) { $('a-chat-bot-enabled').checked = enabled; }
    if ($('a-chat-bot-welcome')) { $('a-chat-bot-welcome').checked = welcome; }
    if ($('a-chat-bot-cooldown')) { $('a-chat-bot-cooldown').value = s.chat_bot_cooldown_seconds || 30; }
    if ($('a-chat-bot-daily')) { $('a-chat-bot-daily').value = s.chat_bot_daily_limit || 200; }
    var model = String(s.chat_bot_model || '');
    if ($('chatBotModel')) { $('chatBotModel').textContent = model || '未配置视觉模型'; }
    if ($('chatBotToday')) { $('chatBotToday').textContent = (Number(s.chat_bot_today_used) || 0) + ' 次'; }
    var summary = $('chatBotSummary');
    if (summary) {
      summary.textContent = (enabled ? '已启用' : '已关闭')
        + ' · 仅 @ 唤醒'
        + ' · 欢迎语' + (welcome ? '开' : '关')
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
    // Gate 17A：拆分后的「图片内容审核」卡摘要
    var modSummary = $('chatModSummary');
    if (modSummary) {
      var modOn = !!s.chat_image_moderation_enabled;
      var mode = s.chat_image_moderation_mode === 'external' ? '外部审核接口' : '复用视觉模型';
      modSummary.textContent = modOn ? ('已开启 · ' + mode) : '未开启';
      modSummary.className = 'drawer-summary' + (modOn ? '' : ' muted');
    }
    var modBadge = $('chatModBadge');
    if (modBadge) {
      var mod = !!s.chat_image_moderation_enabled;
      modBadge.textContent = mod ? '已开启' : '未开启';
      modBadge.className = 'badge ' + (mod ? 'ok' : '');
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
      modelProviders = d.model_providers || d.presets || [];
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
      if (kind === 'float') {
        var f = parseFloat(el.value);
        if (isNaN(f)) { return; }
        var qf = {}; qf[key] = f; saveSystemField(qf); return;
      }
      var text = el.value.trim();
      // 密钥/密码框留空失焦绝不覆盖原值
      if (kind === 'secret' && !text) { return; }
      var o = {}; o[key] = text; saveSystemField(o);
    };
    el.addEventListener('change', fire);
    el.addEventListener('blur', fire);
  }

  /* ================================================================ Gate 23A：模型配置弹窗（供应商 / 密钥 / 模型可搜索下拉） */
  var vlmModalRole = 'primary';
  var vlmEdit = { role: 'primary', provider: '', base: '', model: '', timeout: 30, hasKey: false, masked: '' };
  var vlmModalModels = [];
  var vlmModelsLoaded = false;
  var vlmModelsLoading = false;
  var vlmVisibleValues = [];
  var vlmActiveIndex = -1;
  var vlmOpenPanel = '';
  var vlmProviderListEl = null;
  var vlmComboListEl = null;
  var vlmTestSeq = 0;
  var clearConfirm = { role: '', timer: null };

  function vlmModalError(text) {
    var el = $('vlmModalError');
    if (!el) { if (text) { showToast(text); } return; }
    if (!text) { el.hidden = true; el.textContent = ''; return; }
    el.textContent = String(text);
    el.hidden = false;
  }

  function vlmModalDefaultModelHint() {
    var hint = $('vlmModelsHint');
    if (!hint) { return; }
    if (vlmModalModels.length) {
      setHint(hint, '已获取 ' + vlmModalModels.length + ' 个模型，可在下拉中搜索选择，也可直接输入模型 ID', 'ok');
    } else if (vlmModelsLoaded) {
      setHint(hint, '未获取到模型列表，可直接输入模型 ID', '');
    } else {
      setHint(hint, '填写 Base URL 与 API Key 后可刷新拉取模型列表，也可直接输入模型 ID', '');
    }
  }

  function positionFloating(panel, anchor, minWidth) {
    if (!panel || !anchor) { return; }
    var rect = anchor.getBoundingClientRect();
    var width = Math.max(minWidth || 220, Math.round(rect.width));
    width = Math.min(width, window.innerWidth - 16);
    var left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
    panel.style.width = width + 'px';
    panel.style.left = Math.round(left) + 'px';
    panel.style.top = '0px';
    var height = panel.offsetHeight || 240;
    var top = rect.bottom + 6;
    if (top + height > window.innerHeight - 8) {
      top = Math.max(8, rect.top - height - 6);
    }
    panel.style.top = Math.round(top) + 'px';
  }

  /* ---- 供应商可搜索下拉 ---- */
  function ensureProviderList() {
    if (vlmProviderListEl) { return vlmProviderListEl; }
    var el = document.createElement('div');
    el.className = 'picker-list';
    el.id = 'vlmProviderList';
    el.setAttribute('role', 'listbox');
    el.hidden = true;
    el.addEventListener('click', function (ev) {
      var item = ev.target && ev.target.closest ? ev.target.closest('.picker-item') : null;
      if (!item) { return; }
      selectProvider(item.getAttribute('data-key') || '');
    });
    document.body.appendChild(el);
    vlmProviderListEl = el;
    return el;
  }

  function providerItemEl(p) {
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'picker-item' + (p.key === vlmEdit.provider ? ' on' : '');
    btn.setAttribute('role', 'option');
    btn.setAttribute('data-key', p.key);
    btn.setAttribute('aria-selected', p.key === vlmEdit.provider ? 'true' : 'false');
    var label = document.createElement('span');
    label.textContent = p.label || p.key;
    btn.appendChild(label);
    if (p.base_url) {
      var sub = document.createElement('span');
      sub.className = 'picker-item-sub mono';
      sub.textContent = p.base_url;
      btn.appendChild(sub);
    }
    return btn;
  }

  function paintProviderList(query) {
    var el = ensureProviderList();
    var q = String(query || '').trim().toLowerCase();
    var list = modelProviders.filter(function (p) {
      if (!q) { return true; }
      return String(p.label || '').toLowerCase().indexOf(q) >= 0
        || String(p.key || '').toLowerCase().indexOf(q) >= 0;
    });
    el.innerHTML = '';
    var cn = list.filter(function (p) { return String(p.group || 'cn') !== 'other'; });
    var other = list.filter(function (p) { return String(p.group || 'cn') === 'other'; });
    function addGroup(title, items) {
      if (!items.length) { return; }
      var head = document.createElement('div');
      head.className = 'picker-group-title';
      head.textContent = title;
      el.appendChild(head);
      items.forEach(function (p) { el.appendChild(providerItemEl(p)); });
    }
    addGroup('常用国内供应商', cn);
    addGroup('其他', other);
    if (!list.length) {
      var empty = document.createElement('div');
      empty.className = 'picker-empty';
      empty.textContent = '未找到匹配供应商，可选择分组「其他」下的自定义（OpenAI 兼容）';
      el.appendChild(empty);
    }
  }

  function providerQueryValue() {
    var input = $('vlmProviderSearch');
    if (!input) { return ''; }
    var sel = vlmProviderByKey(vlmEdit.provider);
    if (sel && input.value === (sel.label || '')) { return ''; }
    return input.value || '';
  }

  function openProviderPanel() {
    var input = $('vlmProviderSearch');
    if (!input) { return; }
    closeModelPanel();
    var el = ensureProviderList();
    paintProviderList(providerQueryValue());
    el.hidden = false;
    vlmOpenPanel = 'provider';
    input.setAttribute('aria-expanded', 'true');
    var wrap = $('vlmProviderPicker');
    if (wrap) { wrap.classList.add('open'); }
    positionFloating(el, input.closest('.picker-control') || input, 260);
  }

  function closeProviderPanel() {
    if (vlmProviderListEl) { vlmProviderListEl.hidden = true; }
    var wrap = $('vlmProviderPicker');
    if (wrap) { wrap.classList.remove('open'); }
    var input = $('vlmProviderSearch');
    if (input) { input.setAttribute('aria-expanded', 'false'); }
    if (vlmOpenPanel === 'provider') { vlmOpenPanel = ''; }
  }

  function paintProviderMeta() {
    var p = vlmProviderByKey(vlmEdit.provider);
    var meta = $('vlmProviderMeta');
    var name = $('vlmProviderName');
    var docs = $('vlmProviderDocs');
    var req = $('vlmBaseRequired');
    var isCustom = p && p.key === 'custom';
    var isPreset = !!(p && !isCustom);
    if (meta && name && docs) {
      if (isPreset) {
        meta.hidden = false;
        name.textContent = p.label || '';
        if (p.docs_url) { docs.href = p.docs_url; docs.hidden = false; }
        else { docs.hidden = true; }
      } else {
        meta.hidden = true;
        docs.hidden = true;
      }
    }
    if (req) { req.hidden = !isCustom; }
  }

  function selectProvider(key) {
    var p = vlmProviderByKey(key);
    vlmEdit.provider = p ? p.key : '';
    closeProviderPanel();
    var input = $('vlmProviderSearch');
    if (input) { input.value = p ? (p.label || '') : ''; }
    var baseEl = $('vlmBaseUrl');
    if (p && p.key !== 'custom' && baseEl) {
      baseEl.value = p.base_url || '';
    }
    paintProviderMeta();
    vlmModalModels = [];
    vlmModelsLoaded = false;
    vlmModalDefaultModelHint();
    vlmModalError('');
    if (p && p.key !== 'custom') { fetchModalModels(true); }
  }

  /* ---- 模型名称可搜索下拉（浮层挂 body，面板 max-height:240px overflow-y:auto 可流畅滚动） ---- */
  function ensureModelPanel() {
    if (vlmComboListEl) { return vlmComboListEl; }
    var el = document.createElement('div');
    el.className = 'combo-list';
    el.id = 'vlmComboList';
    el.setAttribute('role', 'listbox');
    el.hidden = true;
    var row = document.createElement('div');
    row.className = 'combo-search-row';
    var search = document.createElement('input');
    search.type = 'text';
    search.id = 'vlmModelSearch';
    search.className = 'combo-search';
    search.placeholder = '搜索模型，或输入模型 ID 后回车';
    search.autocomplete = 'off';
    search.spellcheck = false;
    search.setAttribute('aria-label', '搜索模型');
    search.addEventListener('input', function () { paintModelOptions(search.value); });
    search.addEventListener('keydown', function (ev) {
      if (ev.key === 'ArrowDown') { ev.preventDefault(); moveModelActive(1); }
      else if (ev.key === 'ArrowUp') { ev.preventDefault(); moveModelActive(-1); }
      else if (ev.key === 'Enter') {
        ev.preventDefault();
        if (vlmActiveIndex >= 0 && vlmVisibleValues[vlmActiveIndex] !== undefined) {
          pickModel(vlmVisibleValues[vlmActiveIndex]);
        } else if (search.value.trim()) {
          pickModel(search.value.trim());
        }
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        closeModelPanel();
        var main = $('vlmModelInput');
        if (main) { main.focus(); }
      }
    });
    row.appendChild(search);
    el.appendChild(row);
    var options = document.createElement('div');
    options.className = 'combo-options';
    options.id = 'vlmComboOptions';
    el.appendChild(options);
    el.addEventListener('click', function (ev) {
      var item = ev.target && ev.target.closest ? ev.target.closest('.combo-item') : null;
      if (!item) { return; }
      pickModel(item.getAttribute('data-value') || '');
    });
    document.body.appendChild(el);
    vlmComboListEl = el;
    return el;
  }

  function modelOptionsFor(query) {
    var q = String(query || '').trim();
    var lower = q.toLowerCase();
    var list = vlmModalModels.filter(function (m) {
      return !lower || String(m).toLowerCase().indexOf(lower) >= 0;
    });
    var out = list.map(function (m) { return { value: String(m), custom: false }; });
    if (q && !vlmModalModels.some(function (m) { return String(m).toLowerCase() === lower; })) {
      out.unshift({ value: q, custom: true });
    }
    return out;
  }

  function paintModelOptions(query) {
    var el = ensureModelPanel();
    var options = el.querySelector('.combo-options');
    var current = ($('vlmModelInput') ? String($('vlmModelInput').value || '') : '').trim().toLowerCase();
    var items = modelOptionsFor(query);
    vlmVisibleValues = items.map(function (item) { return item.value; });
    vlmActiveIndex = -1;
    options.innerHTML = '';
    if (!items.length) {
      var empty = document.createElement('div');
      empty.className = 'combo-empty';
      empty.textContent = vlmModelsLoaded ? '无匹配模型，可直接输入模型 ID' : '暂无模型列表，点击「刷新模型」拉取，或直接输入模型 ID';
      options.appendChild(empty);
      return;
    }
    items.forEach(function (item, index) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'combo-item' + (String(item.value).toLowerCase() === current ? ' on' : '');
      btn.setAttribute('role', 'option');
      btn.setAttribute('data-value', item.value);
      btn.setAttribute('data-index', String(index));
      btn.setAttribute('aria-selected', String(item.value).toLowerCase() === current ? 'true' : 'false');
      var text = document.createElement('span');
      text.className = 'combo-item-text';
      text.textContent = item.value;
      btn.appendChild(text);
      if (item.custom) {
        var tag = document.createElement('span');
        tag.className = 'combo-custom-tag';
        tag.textContent = '手输模型 ID';
        btn.appendChild(tag);
      } else {
        var check = document.createElement('span');
        check.className = 'combo-check';
        check.innerHTML = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M6.4 11.4 3 8l1.1-1.1 2.3 2.3 5.5-5.5L13 4.8 6.4 11.4Z"/></svg>';
        btn.appendChild(check);
      }
      options.appendChild(btn);
    });
  }

  function openModelPanel(query) {
    closeProviderPanel();
    var input = $('vlmModelInput');
    if (!input) { return; }
    var el = ensureModelPanel();
    el.hidden = false;
    vlmOpenPanel = 'model';
    input.setAttribute('aria-expanded', 'true');
    var combo = $('vlmModelCombo');
    if (combo) { combo.classList.add('open'); }
    paintModelOptions(query || '');
    positionFloating(el, combo || input, 260);
    if (!vlmModalModels.length && !vlmModelsLoading) {
      fetchModalModels(true);
    }
  }

  function closeModelPanel() {
    if (vlmComboListEl) { vlmComboListEl.hidden = true; }
    var combo = $('vlmModelCombo');
    if (combo) { combo.classList.remove('open'); }
    var input = $('vlmModelInput');
    if (input) { input.setAttribute('aria-expanded', 'false'); }
    if (vlmOpenPanel === 'model') { vlmOpenPanel = ''; }
  }

  function moveModelActive(delta) {
    if (!vlmComboListEl || !vlmComboListEl.querySelectorAll) { return; }
    var options = vlmComboListEl.querySelectorAll('.combo-item');
    if (!options.length) { return; }
    var next = vlmActiveIndex + delta;
    if (next < 0) { next = options.length - 1; }
    if (next >= options.length) { next = 0; }
    vlmActiveIndex = next;
    Array.prototype.forEach.call(options, function (item, index) {
      item.classList.toggle('active', index === next);
    });
    if (options[next].scrollIntoView) { options[next].scrollIntoView({ block: 'nearest' }); }
  }

  function pickModel(value) {
    var input = $('vlmModelInput');
    closeModelPanel();
    if (!input || value === null || value === undefined) { return; }
    input.value = String(value);
    vlmModalError('');
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function fetchModalModels(auto) {
    var baseEl = $('vlmBaseUrl');
    var keyEl = $('vlmApiKey');
    var hint = $('vlmModelsHint');
    var base = baseEl ? baseEl.value.trim() : '';
    var key = keyEl ? keyEl.value.trim() : '';
    if (!base || !/^https?:\/\//i.test(base)) {
      if (!auto) { setHint(hint, '请先填写有效的 Base URL（http:// 或 https:// 开头）', 'err'); }
      return;
    }
    if (!key && !vlmEdit.hasKey) {
      if (!auto) { setHint(hint, '请先填写 API Key，再刷新模型列表', 'err'); }
      return;
    }
    if (vlmModelsLoading) { return; }
    vlmModelsLoading = true;
    setHint(hint, '正在拉取模型列表…', '');
    api('/api/v1/admin/settings/vision/models', {
      method: 'POST',
      body: { role: vlmEdit.role, base_url: base, api_key: key }
    }).then(function (r) {
      vlmModelsLoading = false;
      var d = r.body || {};
      if (d.ok && d.models && d.models.length) {
        vlmModalModels = d.models.map(function (m) { return String(m); });
        vlmModelsLoaded = true;
        setHint(hint, '已获取 ' + d.models.length + ' 个模型，可搜索选择或直接输入模型 ID', 'ok');
      } else {
        vlmModalModels = [];
        vlmModelsLoaded = true;
        setHint(hint, (d.msg || '未获取到模型列表') + '（仍可直接输入模型 ID）', 'err');
      }
      if (vlmOpenPanel === 'model') {
        var search = $('vlmModelSearch');
        var main = $('vlmModelInput');
        paintModelOptions(search && search.value ? search.value : (main ? main.value : ''));
        positionFloating(vlmComboListEl, $('vlmModelCombo') || main, 260);
      }
    }).catch(function () {
      vlmModelsLoading = false;
      vlmModelsLoaded = false;
      setHint(hint, '网络异常，未获取模型列表（仍可直接输入模型 ID）', 'err');
    });
  }

  function setKeyEye(visible) {
    var input = $('vlmApiKey');
    var eye = $('vlmKeyEye');
    if (input) { input.type = visible ? 'text' : 'password'; }
    if (eye) {
      eye.classList.toggle('is-visible', !!visible);
      eye.setAttribute('aria-pressed', visible ? 'true' : 'false');
      eye.setAttribute('aria-label', visible ? '隐藏 API Key' : '显示 API Key');
    }
  }

  function openVlmModal(role) {
    role = role === 'fallback' ? 'fallback' : 'primary';
    vlmModalRole = role;
    var modal = $('vlmModal');
    if (!modal) { return; }
    var view = vlmRoleView(adminSettings || {}, role);
    vlmEdit = {
      role: role,
      provider: vlmProviderByKey(view.provider) ? view.provider : '',
      base: view.base,
      model: view.model,
      timeout: view.timeout,
      hasKey: view.hasKey,
      masked: view.masked
    };
    vlmModalModels = [];
    vlmModelsLoaded = false;
    vlmModelsLoading = false;
    closeModelPanel();
    closeProviderPanel();
    if ($('vlmEditRole')) { $('vlmEditRole').value = role; }
    if ($('vlmModalTitle')) { $('vlmModalTitle').textContent = role === 'fallback' ? '配置备用模型' : '配置主模型'; }
    if ($('vlmModalSub')) {
      $('vlmModalSub').textContent = role === 'fallback'
        ? '主模型调用失败（超时 / 网络 / 结果为空）时自动切换备用模型'
        : '仅用于聊天机器人与敏感词审核，游戏业务 100% 本地 OCR';
    }
    var p = vlmProviderByKey(vlmEdit.provider);
    if ($('vlmProviderSearch')) { $('vlmProviderSearch').value = (p && vlmEdit.provider) ? (p.label || '') : ''; }
    if ($('vlmBaseUrl')) { $('vlmBaseUrl').value = view.base || ''; }
    if ($('vlmModelInput')) { $('vlmModelInput').value = view.model || ''; }
    var keyInput = $('vlmApiKey');
    if (keyInput) {
      keyInput.value = '';
      keyInput.placeholder = view.hasKey
        ? ('已保存 ' + (view.masked || '••••') + '，留空保持不变')
        : '输入 API Key';
    }
    if ($('vlmTimeout')) { $('vlmTimeout').value = view.timeout || 30; }
    setKeyEye(false);
    paintProviderMeta();
    var testResult = $('vlmTestResult');
    if (testResult) { testResult.textContent = ''; testResult.className = 'hint vlm-test-result'; }
    vlmModalDefaultModelHint();
    vlmModalError('');
    modal.hidden = false;
    // 不预填任何模型；仅当已有 Base URL 与已保存密钥时后台拉取模型列表供选择
    if (view.base && view.hasKey) { fetchModalModels(true); }
  }

  function closeVlmModal() {
    closeModelPanel();
    closeProviderPanel();
    var modal = $('vlmModal');
    if (modal) { modal.hidden = true; }
  }

  function saveVlmModal() {
    vlmModalError('');
    var role = vlmEdit.role === 'fallback' ? 'fallback' : 'primary';
    var prefix = role === 'fallback' ? 'vision_fallback_' : 'vlm_';
    var provider = vlmEdit.provider || '';
    var base = $('vlmBaseUrl') ? $('vlmBaseUrl').value.trim() : '';
    var model = $('vlmModelInput') ? $('vlmModelInput').value.trim() : '';
    var key = $('vlmApiKey') ? $('vlmApiKey').value.trim() : '';
    var timeout = parseInt($('vlmTimeout') ? $('vlmTimeout').value : '30', 10);
    if (isNaN(timeout)) { timeout = 30; }
    timeout = Math.max(5, Math.min(120, timeout));
    if (!base) {
      vlmModalError(provider === 'custom' ? '选择自定义供应商时必须填写 Base URL' : '请选择供应商或填写 Base URL');
      return;
    }
    if (!/^https?:\/\//i.test(base)) { vlmModalError('Base URL 必须以 http:// 或 https:// 开头'); return; }
    if (!key && !vlmEdit.hasKey) { vlmModalError('请填写 API Key'); return; }
    if (!model) { vlmModalError('请选择或输入模型名称'); return; }
    var patch = {};
    patch[prefix + 'enabled'] = true;
    patch[prefix + 'provider'] = provider || 'custom';
    patch[prefix + 'base_url'] = base;
    patch[prefix + 'model'] = model;
    patch[prefix + 'timeout'] = timeout;
    if (key) { patch[prefix + 'api_key'] = key; }
    var btn = $('vlmModalSave');
    if (btn) { btn.disabled = true; }
    api('/api/v1/admin/settings', { method: 'PATCH', body: patch }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        vlmModalError(d.msg || d.detail || ('保存失败（HTTP ' + r.status + '）'));
        return;
      }
      if (d.settings) {
        adminSettings = d.settings;
        paintVlm(d.settings);
      }
      closeVlmModal();
      showToast(role === 'fallback' ? '备用模型已保存并启用' : '主模型已保存并启用');
      flashStatus('模型配置已保存', 'ok');
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      vlmModalError('网络异常，未保存');
    });
  }

  function testModalConnection() {
    var hint = $('vlmTestResult');
    if (hint) { hint.className = 'hint vlm-test-result'; }
    var base = $('vlmBaseUrl') ? $('vlmBaseUrl').value.trim() : '';
    var key = $('vlmApiKey') ? $('vlmApiKey').value.trim() : '';
    var model = $('vlmModelInput') ? $('vlmModelInput').value.trim() : '';
    var timeout = parseInt($('vlmTimeout') ? $('vlmTimeout').value : '30', 10);
    if (isNaN(timeout)) { timeout = 30; }
    if (!base || !/^https?:\/\//i.test(base)) { setHint(hint, '请先填写有效的 Base URL', 'err'); return; }
    if (!key && !vlmEdit.hasKey) { setHint(hint, '请先填写 API Key', 'err'); return; }
    if (!model) { setHint(hint, '请先选择或输入模型名称', 'err'); return; }
    var btn = $('vlmTestBtn');
    if (btn) { btn.disabled = true; }
    setHint(hint, '正在测试连接…', '');
    var seq = ++vlmTestSeq;
    api('/api/v1/admin/settings/vlm/test', {
      method: 'POST',
      body: { target: vlmEdit.role, base_url: base, api_key: key, model: model, timeout: timeout }
    }).then(function (r) {
      if (seq !== vlmTestSeq) { return; }
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      var latency = parseInt(d.latency_ms, 10);
      if (isNaN(latency) || latency < 0) { latency = 0; }
      if (d.ok) {
        setHint(hint, '连接成功 · ' + (d.model || model) + ' · ' + latency + ' ms', 'ok');
      } else {
        setHint(hint, '连接失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      if (seq !== vlmTestSeq) { return; }
      if (btn) { btn.disabled = false; }
      setHint(hint, '网络异常，测试未完成', 'err');
    });
  }

  function testVlm(target) {
    var role = target === 'fallback' ? 'fallback' : 'primary';
    var view = vlmRoleView(adminSettings || {}, role);
    if (!view.configured) {
      showToast('请先配置模型');
      return;
    }
    api('/api/v1/admin/settings/vlm/test', { method: 'POST', body: { target: role } }).then(function (r) {
      var d = r.body || {};
      var ok = !!d.ok;
      var latency = parseInt(d.latency_ms, 10);
      if (isNaN(latency) || latency < 0) { latency = 0; }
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
        ? ('连接成功 · ' + (d.model || view.model || '') + ' · ' + latency + ' ms')
        : ('连接失败：' + (d.msg || d.detail || ('HTTP ' + r.status)));
      showToast(msg);
      flashStatus(msg, ok ? 'ok' : 'danger');
    }).catch(function () {
      showToast('网络异常，测试未完成');
    });
  }

  function swapVisionRoles() {
    var btn = $('btn-vlm-swap');
    if (btn) { btn.disabled = true; }
    api('/api/v1/admin/settings/vision/swap', { method: 'POST', body: {} }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        showToast('互换失败：' + (d.msg || d.detail || ('HTTP ' + r.status)));
        return;
      }
      if (d.settings) {
        adminSettings = d.settings;
        paintVlm(d.settings);
      }
      showToast('已互换主备模型');
      flashStatus('主备模型已互换', 'ok');
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      showToast('网络异常，未互换');
    });
  }

  function clearVisionRole(role, btn) {
    role = role === 'fallback' ? 'fallback' : 'primary';
    if (clearConfirm.role !== role) {
      clearConfirm.role = role;
      if (btn) { btn.textContent = '确认清空？'; btn.classList.add('vlm-clear-armed'); }
      clearTimeout(clearConfirm.timer);
      clearConfirm.timer = setTimeout(function () {
        clearConfirm.role = '';
        if (btn) { btn.textContent = '清空'; btn.classList.remove('vlm-clear-armed'); }
      }, 3000);
      return;
    }
    clearConfirm.role = '';
    clearTimeout(clearConfirm.timer);
    if (btn) { btn.disabled = true; btn.textContent = '清空'; btn.classList.remove('vlm-clear-armed'); }
    api('/api/v1/admin/settings/vision/clear', { method: 'POST', body: { role: role } }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if (btn) { btn.disabled = false; }
        showToast('清空失败：' + (d.msg || d.detail || ('HTTP ' + r.status)));
        return;
      }
      if (d.settings) {
        adminSettings = d.settings;
        paintVlm(d.settings);
      }
      showToast(role === 'fallback' ? '备用模型已清空' : '主模型已清空');
      flashStatus('模型配置已清空', 'ok');
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      showToast('网络异常，未清空');
    });
  }

  function repositionVlmPanels() {
    if (vlmOpenPanel === 'provider' && vlmProviderListEl) {
      var pi = $('vlmProviderSearch');
      if (pi) { positionFloating(vlmProviderListEl, pi.closest('.picker-control') || pi, 260); }
    }
    if (vlmOpenPanel === 'model' && vlmComboListEl) {
      var mi = $('vlmModelInput');
      positionFloating(vlmComboListEl, $('vlmModelCombo') || mi, 260);
    }
  }

  function bindVlmControls() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-vlm-edit]'), function (btn) {
      btn.addEventListener('click', function () {
        openVlmModal(btn.getAttribute('data-vlm-edit') || 'primary');
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-vlm-test]'), function (btn) {
      btn.addEventListener('click', function () {
        testVlm(btn.getAttribute('data-vlm-test') || 'primary');
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-vlm-clear]'), function (btn) {
      btn.addEventListener('click', function () {
        clearVisionRole(btn.getAttribute('data-vlm-clear') || 'primary', btn);
      });
    });
    if ($('btn-vlm-swap')) { $('btn-vlm-swap').addEventListener('click', swapVisionRoles); }

    var modal = $('vlmModal');
    if (modal) {
      modal.addEventListener('click', function (ev) {
        if (ev.target === modal) { closeVlmModal(); }
      });
    }
    [['vlmModalClose', closeVlmModal], ['vlmModalCancel', closeVlmModal]].forEach(function (pair) {
      var b = $(pair[0]);
      if (b) { b.addEventListener('click', pair[1]); }
    });
    if ($('vlmModalSave')) { $('vlmModalSave').addEventListener('click', saveVlmModal); }
    if ($('vlmTestBtn')) { $('vlmTestBtn').addEventListener('click', testModalConnection); }
    if ($('vlmKeyEye')) {
      $('vlmKeyEye').addEventListener('click', function () {
        var input = $('vlmApiKey');
        setKeyEye(!(input && input.type === 'text'));
      });
    }
    if ($('vlmRefreshModels')) {
      $('vlmRefreshModels').addEventListener('click', function () { fetchModalModels(false); });
    }

    // 供应商搜索下拉
    var pi = $('vlmProviderSearch');
    if (pi) {
      pi.addEventListener('click', function () {
        if (vlmOpenPanel === 'provider') { closeProviderPanel(); } else { openProviderPanel(); }
      });
      pi.addEventListener('input', function () {
        if (vlmOpenPanel !== 'provider') { openProviderPanel(); }
        paintProviderList(providerQueryValue());
        positionFloating(vlmProviderListEl, pi.closest('.picker-control') || pi, 260);
      });
      pi.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape') { ev.preventDefault(); closeProviderPanel(); }
      });
      pi.addEventListener('blur', function () {
        setTimeout(function () {
          if (vlmOpenPanel === 'provider') { return; }
          var sel = vlmProviderByKey(vlmEdit.provider);
          pi.value = sel ? (sel.label || '') : '';
        }, 140);
      });
    }
    if ($('vlmProviderArrow')) {
      $('vlmProviderArrow').addEventListener('click', function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        if (vlmOpenPanel === 'provider') { closeProviderPanel(); } else { openProviderPanel(); if (pi) { pi.focus(); } }
      });
    }

    // 模型名称可搜索下拉（主输入框 + 面板内搜索框）
    var mi = $('vlmModelInput');
    if (mi) {
      mi.addEventListener('click', function () {
        if (vlmOpenPanel === 'model') { closeModelPanel(); } else { openModelPanel(''); }
      });
      mi.addEventListener('input', function () {
        vlmModalError('');
        if (vlmOpenPanel !== 'model') { openModelPanel(mi.value); } else { paintModelOptions(mi.value); }
      });
      mi.addEventListener('keydown', function (ev) {
        if (ev.key === 'ArrowDown') {
          ev.preventDefault();
          if (vlmOpenPanel !== 'model') { openModelPanel(''); }
          moveModelActive(1);
        } else if (ev.key === 'ArrowUp') {
          ev.preventDefault();
          if (vlmOpenPanel !== 'model') { openModelPanel(''); }
          moveModelActive(-1);
        } else if (ev.key === 'Enter') {
          if (vlmOpenPanel === 'model') {
            ev.preventDefault();
            if (vlmActiveIndex >= 0 && vlmVisibleValues[vlmActiveIndex] !== undefined) {
              pickModel(vlmVisibleValues[vlmActiveIndex]);
            } else if (mi.value.trim()) {
              closeModelPanel();
            }
          }
        } else if (ev.key === 'Escape') {
          if (vlmOpenPanel === 'model') { ev.preventDefault(); closeModelPanel(); }
        } else if (ev.key === 'Tab') {
          closeModelPanel();
        }
      });
    }
    if ($('vlmModelArrow')) {
      $('vlmModelArrow').addEventListener('click', function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        if (vlmOpenPanel === 'model') { closeModelPanel(); } else { openModelPanel(''); }
        if (mi) { mi.focus(); }
      });
    }

    ['vlmBaseUrl', 'vlmApiKey'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('blur', function () {
        var base = $('vlmBaseUrl') ? $('vlmBaseUrl').value.trim() : '';
        var key = $('vlmApiKey') ? $('vlmApiKey').value.trim() : '';
        if (/^https?:\/\//i.test(base) && (key || vlmEdit.hasKey)) { fetchModalModels(true); }
      });
    });

    document.addEventListener('mousedown', function (ev) {
      var target = ev.target;
      if (vlmOpenPanel === 'provider') {
        var inProvider = (vlmProviderListEl && vlmProviderListEl.contains(target))
          || (target && target.closest && target.closest('#vlmProviderPicker'));
        if (!inProvider) { closeProviderPanel(); }
      }
      if (vlmOpenPanel === 'model') {
        var inModel = (vlmComboListEl && vlmComboListEl.contains(target))
          || (target && target.closest && target.closest('#vlmModelCombo'));
        if (!inModel) { closeModelPanel(); }
      }
    });
    var onViewportChange = function (ev) {
      if (vlmComboListEl && ev && ev.target && (ev.target === vlmComboListEl || vlmComboListEl.contains(ev.target))) {
        return;
      }
      if (vlmProviderListEl && ev && ev.target && (ev.target === vlmProviderListEl || vlmProviderListEl.contains(ev.target))) {
        return;
      }
      repositionVlmPanels();
    };
    window.addEventListener('resize', onViewportChange);
    window.addEventListener('scroll', onViewportChange, true);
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
    // Gate 17A：页脚卡改为「站点信息」，同步新的摘要 / 徽标；赞赏码独立成卡
    var info = $('siteInfoSummary');
    if (info) {
      info.textContent = text ? ('自定义页脚 · ' + text.slice(0, 16) + (text.length > 16 ? '…' : '')) : '默认页脚';
      info.className = 'drawer-summary' + (text ? '' : ' muted');
    }
    var infoBadge = $('siteInfoBadge');
    if (infoBadge) {
      infoBadge.textContent = text ? '自定义' : '默认';
      infoBadge.className = 'badge ' + (text ? 'ok' : '');
    }
    var donate = String(s.donate_qr_url || '').trim();
    var dSummary = $('donateSummary');
    if (dSummary) {
      dSummary.textContent = donate ? ('已配置 · ' + donate.slice(0, 28)) : '未配置 · 不展示赞赏入口';
      dSummary.className = 'drawer-summary' + (donate ? '' : ' muted');
    }
    var dBadge = $('donateBadge');
    if (dBadge) {
      dBadge.textContent = donate ? '已开启' : '未开启';
      dBadge.className = 'badge ' + (donate ? 'ok' : '');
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

  function paintLogLimit(value) {
    var input = $('a-log-lines-limit');
    if (input && document.activeElement !== input) { input.value = String(value); }
    if ($('logLimitSummary')) { $('logLimitSummary').textContent = String(value) + ' 条'; }
    if ($('logLimitBadge')) {
      $('logLimitBadge').textContent = '上限';
      $('logLimitBadge').className = 'badge';
    }
  }

  function loadLogLimit() {
    if (!$('a-log-lines-limit')) { return; }
    api('/api/v1/settings/user').then(function (r) {
      var d = r.body || {};
      if (!d.ok || !d.settings) { return; }
      paintLogLimit(Number(d.settings.log_lines_limit) || 500);
    }).catch(function () {});
  }

  function saveLogLimit() {
    var input = $('a-log-lines-limit');
    if (!input) { return; }
    var raw = String(input.value == null ? '' : input.value).trim();
    var value = parseInt(raw, 10);
    if (raw === '' || isNaN(value) || String(value) !== raw || value < 100 || value > 5000) {
      setHint($('logLimitResult'), '请输入 100~5000 之间的整数', 'err');
      return;
    }
    var btn = $('btn-save-log-limit');
    if (btn) { btn.disabled = true; }
    setHint($('logLimitResult'), '正在保存…');
    api('/api/v1/settings/user', { method: 'PATCH', body: { log_lines_limit: value } }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        setHint($('logLimitResult'), (d.msg || d.error) || ('保存失败（HTTP ' + r.status + '）'), 'err');
        return;
      }
      var saved = Number(d.settings && d.settings.log_lines_limit) || value;
      paintLogLimit(saved);
      setHint($('logLimitResult'), '已保存', 'ok');
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      setHint($('logLimitResult'), '网络异常，未保存', 'err');
    });
  }

  function bindAdmin() {
    bindDrawers();
    // Gate 21I：运行日志条数上限（仅管理员系统设置可见）
    if ($('btn-save-log-limit')) {
      $('btn-save-log-limit').addEventListener('click', saveLogLimit);
    }
    if ($('a-log-lines-limit')) {
      $('a-log-lines-limit').addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') { ev.preventDefault(); saveLogLimit(); }
      });
      loadLogLimit();
    }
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
    // Gate 22A-fix5：invite_required 已由开放注册派生，取消独立绑定（只读展示）
    bindAutoField('a-max-parallel', 'max_parallel_tasks', 'int');
    bindAutoField('a-donate-url', 'donate_qr_url', 'text');
    bindAutoField('a-device-busy-defer', 'device_user_busy_defer_seconds', 'int');
    bindAutoField('a-device-busy-defer-enabled', 'device_user_busy_defer_enabled', 'bool');
    // Gate 16B：总群智能助手自动保存
    bindAutoField('a-chat-bot-enabled', 'chat_bot_enabled', 'bool');
    bindAutoField('a-chat-bot-welcome', 'chat_bot_welcome_enabled', 'bool');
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
    bindAutoField('a-cf-relay-server-id', 'cf_monitor_relay_server_id', 'text');
    bindAutoField('a-cf-app-password', 'cf_monitor_app_password', 'secret');
    bindAutoField('a-cf-user-agent', 'cf_monitor_user_agent', 'secret');
    bindAutoField('a-cf-default-hours', 'cf_monitor_default_hours', 'text');
    // Gate 20I：中转流量守护配置自动保存
    bindAutoField('a-rg-enabled', 'relay_guard_enabled', 'bool');
    bindAutoField('a-rg-dry-run', 'relay_guard_dry_run', 'bool');
    bindAutoField('a-rg-aliyun-ak', 'relay_guard_aliyun_ak', 'text');
    bindAutoField('a-rg-aliyun-sk', 'relay_guard_aliyun_sk', 'secret');
    bindAutoField('a-rg-aliyun-region', 'relay_guard_aliyun_region', 'text');
    bindAutoField('a-rg-ecs-instance-id', 'relay_guard_ecs_instance_id', 'text');
    bindAutoField('a-rg-threshold-gb', 'relay_guard_threshold_gb', 'float');
    bindAutoField('a-rg-recovery-gb', 'relay_guard_recovery_gb', 'float');
    bindAutoField('a-rg-poll-minutes', 'relay_guard_poll_minutes', 'int');
    bindAutoField('a-rg-cf-zone-id', 'relay_guard_cf_zone_id', 'text');
    bindAutoField('a-rg-cf-token', 'relay_guard_cf_token', 'secret');
    bindAutoField('a-rg-web-domain', 'relay_guard_web_domain', 'text');
    bindAutoField('a-rg-origin-cname', 'relay_guard_origin_cname', 'text');
    bindAutoField('a-rg-relay-ip', 'relay_guard_relay_ip', 'text');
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
    if ($('btn-test-rg')) { $('btn-test-rg').addEventListener('click', testRelayGuard); }
    if ($('btn-rg-fallback')) {
      $('btn-rg-fallback').addEventListener('click', function () {
        relayGuardAction('fallback_origin', '手动切回源站',
          '将先把切流域名切回源站 CNAME，等待 TTL 传播后再关停东京 ECS；确认执行？');
      });
    }
    if ($('btn-rg-restore')) {
      $('btn-rg-restore').addEventListener('click', function () {
        relayGuardAction('restore_relay', '手动恢复中转',
          '将启动东京 ECS、探活 443/10001 通过后再把切流域名切回中转 A 记录；确认执行？');
      });
    }
    if ($('btn-discover-profiles')) { $('btn-discover-profiles').addEventListener('click', discoverProfiles); }
    if ($('btn-test-smtp')) { $('btn-test-smtp').addEventListener('click', testSmtp); }
    bindRuntimeEnv();
  }

  /* ================================================================ Gate 17A：运行环境（.env 可视化） */
  var envData = null;
  var envFrpsTimer = null;
  var ENV_FRP_POOL_KEYS = ['SFA_FRP_PORT_START', 'SFA_FRP_PORT_END', 'SFA_FRP_SERVER_PORT'];

  function scheduleEnvFrpsCheck() {
    if (envFrpsTimer) { clearTimeout(envFrpsTimer); }
    envFrpsTimer = setTimeout(function () {
      envFrpsTimer = null;
      checkRuntimeEnv(true);
    }, 450);
  }

  function envBadge(apply, danger) {
    // Gate 17B：徽章做减法 —— 默认「即时生效」不再贴绿色药丸，
    // 只在特殊/高风险项旁保留轻量标签（需同步 frps / 需重启 / 谨慎）。
    var html = '';
    if (apply === 'external') { html += '<span class="badge gold">需同步 frps</span>'; }
    else if (apply === 'readonly') { html += '<span class="badge">需重启</span>'; }
    if (danger) { html += (html ? ' ' : '') + '<span class="badge danger">谨慎</span>'; }
    return html;
  }

  function envFieldHtml(it) {
    var id = 'env-' + it.key;
    var value = String(it.value == null ? '' : it.value);
    var control = '';
    if (it.type === 'bool') {
      control = '<select id="' + id + '" data-env-key="' + esc(it.key) + '" class="mono">'
        + '<option value="1"' + (value === '1' ? ' selected' : '') + '>开启（1）</option>'
        + '<option value="0"' + (value !== '1' ? ' selected' : '') + '>关闭（0）</option>'
        + '</select>';
    } else if (it.type === 'int' || it.type === 'float') {
      control = '<input id="' + id + '" data-env-key="' + esc(it.key) + '" type="number"'
        + (it.min != null ? ' min="' + Number(it.min) + '"' : '')
        + (it.max != null ? ' max="' + Number(it.max) + '"' : '')
        + (it.type === 'float' ? ' step="0.1"' : ' step="1"')
        + ' class="mono" value="' + esc(value) + '" placeholder="' + esc(it.default || '') + '">';
    } else {
      control = '<input id="' + id + '" data-env-key="' + esc(it.key) + '" type="text"'
        + ' spellcheck="false" autocomplete="off" value="' + esc(value) + '"'
        + ' placeholder="' + esc(it.default || '') + '">';
    }
    // Gate 17C：? 图标改用 data-tip 驱动自定义 Apple 风格 Tooltip（hover + 键盘 focus 即时响应，
    // 不再依赖原生 title 的约 1 秒延迟，也不会与自定义浮层重叠）
    var tip = it.hint
      ? '<span class="env-q q" data-tip="' + esc(it.hint) + '" tabindex="0" role="note" aria-label="'
        + esc(it.hint) + '">?</span>'
      : '';
    return '<div class="settings-field">'
      + '<label for="' + id + '">' + esc(it.label) + ' ' + envBadge(it.apply, it.danger) + tip + '</label>'
      + control
      + '<span class="tip mono env-key">' + esc(it.key) + '</span>'
      + '</div>';
  }

  function renderEnvEdit(data) {
    var host = $('envEditBody');
    if (!host) { return; }
    var html = '';
    (data.groups || []).forEach(function (g) {
      html += '<h4 class="vlm-part-title">' + esc(g.name) + '</h4>';
      html += '<div class="settings-grid two">';
      (g.items || []).forEach(function (it) { html += envFieldHtml(it); });
      html += '</div>';
    });
    html += '<div class="settings-action-row">'
      + '<button class="btn primary" type="button" id="btn-env-save">保存并生效</button>'
      + '<button class="btn ghost" type="button" id="btn-env-check">预检</button>'
      + '<span class="hint" id="envEditResult" role="status" aria-live="polite"></span>'
      + '</div>';
    host.innerHTML = html;
    if ($('btn-env-save')) { $('btn-env-save').addEventListener('click', saveRuntimeEnv); }
    if ($('btn-env-check')) { $('btn-env-check').addEventListener('click', checkRuntimeEnv); }
    // Gate 17B：改动端口池相关字段时自动预检，仅在 frps.toml 不一致时展示同步片段
    Array.prototype.forEach.call(host.querySelectorAll('[data-env-key]'), function (el) {
      if (ENV_FRP_POOL_KEYS.indexOf(el.getAttribute('data-env-key')) < 0) { return; }
      el.addEventListener('change', scheduleEnvFrpsCheck);
      el.addEventListener('input', scheduleEnvFrpsCheck);
    });
    var summary = $('envEditSummary');
    if (summary) {
      var total = 0;
      (data.groups || []).forEach(function (g) { total += (g.items || []).length; });
      summary.textContent = total + ' 项可改 · 写入 .env 即时生效（端口池需同步 frps）';
      summary.className = 'drawer-summary';
    }
    var badge = $('envEditBadge');
    if (badge) { badge.textContent = '可改'; badge.className = 'badge ok'; }
  }

  function renderEnvBaseline(data) {
    var host = $('envBaseBody');
    if (!host) { return; }
    var rows = '';
    var count = 0;
    (data.baseline || []).forEach(function (g) {
      rows += '<tr class="env-group-row"><td colspan="4"><b>' + esc(g.name) + '</b></td></tr>';
      (g.items || []).forEach(function (it) {
        count += 1;
        rows += '<tr>'
          + '<td class="mono">' + esc(it.key) + '</td>'
          + '<td>' + esc(it.label) + '</td>'
          + '<td class="mono">' + esc(it.value || '（未设置）') + '</td>'
          + '<td>' + envBadge('', it.danger)
          + (it.hint ? '<div class="hint">' + esc(it.hint) + '</div>' : '') + '</td>'
          + '</tr>';
      });
    });
    host.innerHTML = '<table class="data-table env-table"><thead><tr>'
      + '<th>变量</th><th>名称</th><th>当前值（密钥脱敏）</th><th>说明</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
    var summary = $('envBaseSummary');
    if (summary) { summary.textContent = count + ' 项只读 · 密钥仅显示掩码与长度'; summary.className = 'drawer-summary'; }
  }

  function renderEnvSources(data) {
    var host = $('envSourceBody');
    if (!host) { return; }
    var rows = '';
    (data.sources || []).forEach(function (it) {
      var cls = it.source === 'DB' ? 'ok' : (it.source === '.env' ? 'gold' : '');
      rows += '<tr>'
        + '<td>' + esc(it.label) + '<div class="hint mono">' + esc(it.env) + (it.db_key ? ' ↔ ' + esc(it.db_key) : '') + '</div></td>'
        + '<td class="mono">' + esc(it.db_value || '—') + '</td>'
        + '<td class="mono">' + esc(it.env_value || '—') + '</td>'
        + '<td><span class="badge ' + cls + '">' + esc(it.source) + '</span></td>'
        + '</tr>';
    });
    host.innerHTML = '<table class="data-table env-table"><thead><tr>'
      + '<th>配置项</th><th>数据库值</th><th>.env 值</th><th>实际生效来源</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
    var summary = $('envSourceSummary');
    if (summary) {
      var dbCount = (data.sources || []).filter(function (x) { return x.source === 'DB'; }).length;
      summary.textContent = (data.sources || []).length + ' 项对照 · DB 已覆盖 ' + dbCount + ' 项';
      summary.className = 'drawer-summary';
    }
  }

  function paintRuntimeEnv(data) {
    envData = data || {};
    renderEnvEdit(envData);
    renderEnvBaseline(envData);
    renderEnvSources(envData);
  }

  function loadRuntimeEnv() {
    api('/api/v1/admin/runtime-env').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if ($('envEditBody')) {
          $('envEditBody').innerHTML = '<p class="hint">' + esc(d.msg || '读取运行环境失败') + '</p>';
        }
        return;
      }
      paintRuntimeEnv(d);
    }).catch(function () {
      if ($('envEditBody')) { $('envEditBody').innerHTML = '<p class="hint">网络异常，运行环境未读取</p>'; }
    });
  }

  function collectEnvValues() {
    var out = {};
    Array.prototype.forEach.call(document.querySelectorAll('[data-env-key]'), function (el) {
      out[el.getAttribute('data-env-key')] = el.value;
    });
    return out;
  }

  function paintEnvFrps(info) {
    var warn = $('envFrpsWarn');
    if (!warn) { return; }
    var snippet = (info && info.snippet) || '';
    // Gate 17B：默认隐藏；只有真正检测到与 frps.toml 不一致且拿到可复制片段时才展示，
    // 绝不渲染空的橙色警示框 / 空代码块。
    if (!info || info.consistent || !snippet) {
      warn.hidden = true;
      if ($('envFrpsWarnText')) { $('envFrpsWarnText').textContent = ''; }
      if ($('envFrpsSnippet')) { $('envFrpsSnippet').textContent = ''; }
      return;
    }
    if ($('envFrpsWarnText')) { $('envFrpsWarnText').textContent = info.message || ''; }
    if ($('envFrpsSnippet')) { $('envFrpsSnippet').textContent = snippet; }
    warn.hidden = false;
  }

  function checkRuntimeEnv(silent) {
    silent = silent === true;
    var result = $('envEditResult');
    if (!silent) { setHint(result, '正在预检…'); }
    api('/api/v1/admin/runtime-env/check', { method: 'POST', body: { values: collectEnvValues() } })
      .then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          paintEnvFrps(null);
          if (!silent) {
            setHint(result, '预检未通过：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
          }
          return;
        }
        paintEnvFrps(d.frps);
        if (silent) { return; }
        var warn = (d.warnings || []).length ? ('（' + d.warnings[0].msg + '）') : '';
        setHint(result, '预检通过，可保存' + warn, 'ok');
      }).catch(function () {
        if (!silent) { setHint(result, '网络异常，预检未完成', 'err'); }
      });
  }

  function saveRuntimeEnv() {
    var result = $('envEditResult');
    var btn = $('btn-env-save');
    if (btn) { btn.disabled = true; }
    setHint(result, '正在写入 .env 并生效…');
    api('/api/v1/admin/runtime-env', { method: 'PATCH', body: { values: collectEnvValues() } })
      .then(function (r) {
        if (btn) { btn.disabled = false; }
        var d = r.body || {};
        if (!d.ok) {
          var detail = (d.errors && d.errors.length) ? ('：' + d.errors[0].msg) : '';
          setHint(result, '保存失败' + detail + '（' + (d.msg || ('HTTP ' + r.status)) + '）', 'err');
          if (d.conflicts && d.conflicts.length) {
            setHint(result, '端口池排除了活跃设备端口：' + d.conflicts.join(', '), 'err');
          }
          return;
        }
        paintEnvFrps(d.frps);
        if (d.snapshot) { paintRuntimeEnv(d.snapshot); }
        else { loadRuntimeEnv(); }
        setHint($('envEditResult'), d.msg || '已生效', d.reload_required ? 'err' : 'ok');
        flashStatus(d.reload_required ? '端口池已写入，待同步 frps.toml' : '运行参数已生效',
                    d.reload_required ? 'err' : 'ok');
      }).catch(function () {
        if (btn) { btn.disabled = false; }
        setHint(result, '网络异常，保存未完成', 'err');
      });
  }

  function bindRuntimeEnv() {
    if ($('panelEnv')) { loadRuntimeEnv(); }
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
    bindPersonalInvite();
    bindSync();
    loadUser();
    Array.prototype.forEach.call(document.querySelectorAll('[data-settings-tab]'), function (b) {
      b.addEventListener('click', function () {
        switchTab(b.getAttribute('data-settings-tab'));
      });
    });
    // Gate 17A：支持 ?tab=capability&drawer=smtp 深链（如 AGC 卡片跳转邀请码页 / 通知卡片跳 SMTP）
    try {
      var params = new URLSearchParams(window.location.search);
      var tab = params.get('tab') || '';
      if (tab && ($('settingsRoot').getAttribute('data-admin') === '1' || tab === 'account')) {
        switchTab(tab);
      }
      var drawer = params.get('drawer') || '';
      if (drawer && $('settingsRoot').getAttribute('data-admin') === '1') {
        setTimeout(function () { setDrawer(drawer, true); }, 60);
      }
    } catch (e) { /* 深链解析失败忽略 */ }
  });
})();
