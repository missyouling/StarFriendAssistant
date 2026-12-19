/* Gate 9A 设置页：用户设置（全员，自动保存 + 实时同步）与系统设置 / 邀请码（仅管理员）。
 * 外置脚本遵守 CSP script-src 'self'；密钥只写不读（留空提交不覆盖）。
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

  function fillUser(s) {
    s = s || {};
    if ($('u-adb-host')) { $('u-adb-host').value = s.adb_host || ''; }
    if ($('u-adb-port')) { $('u-adb-port').value = s.adb_port || 42555; }
    if ($('u-audio')) { $('u-audio').checked = !!s.keep_alive_audio; }
    if ($('u-location')) { $('u-location').checked = !!s.keep_alive_location; }
    if ($('u-reconnect')) { $('u-reconnect').checked = !!s.auto_reconnect; }
    if ($('u-theme')) { $('u-theme').value = s.theme === 'daylight' ? 'daylight' : 'orbital'; }
  }

  function paintUserBadge(text, kind) {
    var el = $('userSettingsBadge');
    if (!el) { return; }
    el.textContent = text;
    el.className = 'badge' + (kind ? ' ' + kind : '');
  }

  function loadUser() {
    api('/api/v1/settings/user').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        paintUserBadge('读取失败', 'danger');
        return;
      }
      userRev = Number(d.revision || 0);
      fillUser(d.settings);
      paintUserBadge(userRev > 0 ? ('已保存 · 修订 ' + userRev) : '默认值', 'ok');
    }).catch(function () {
      paintUserBadge('网络异常', 'danger');
    });
  }

  function saveUser(patch) {
    var body = { client_id: clientId(), source: 'web' };
    Object.keys(patch).forEach(function (k) { body[k] = patch[k]; });
    paintUserBadge('保存中…', 'waiting');
    api('/api/v1/settings/user', { method: 'PATCH', body: body }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        paintUserBadge('保存失败', 'danger');
        var el = $('userSettingsBadge');
        if (el) { el.title = d.msg || '保存失败'; }
        loadUser();
        return;
      }
      userRev = Number(d.revision || 0);
      fillUser(d.settings);
      paintUserBadge('已保存 · 修订 ' + userRev, 'ok');
    }).catch(function () {
      paintUserBadge('网络异常，未保存', 'danger');
    });
  }

  function bindUser() {
    ['u-adb-host', 'u-adb-port'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        if (id === 'u-adb-port') {
          var port = parseInt(el.value, 10);
          if (!(port >= 1024 && port <= 65535)) {
            paintUserBadge('端口需在 1024~65535', 'danger');
            return;
          }
          saveUser({ adb_port: port });
        } else {
          saveUser({ adb_host: el.value.trim() });
        }
      });
    });
    var map = { 'u-audio': 'keep_alive_audio', 'u-location': 'keep_alive_location',
                'u-reconnect': 'auto_reconnect' };
    Object.keys(map).forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        var patch = {};
        patch[map[id]] = !!el.checked;
        saveUser(patch);
      });
    });
    var theme = $('u-theme');
    if (theme) {
      theme.addEventListener('change', function () {
        var value = theme.value === 'daylight' ? 'daylight' : 'orbital';
        if (window.SfaTheme) { window.SfaTheme.apply(value); }
        saveUser({ theme: value });
      });
    }
    // 顶栏主题按钮切换时，设置页下拉框同步
    document.addEventListener('sfa-theme-change', function (ev) {
      var value = ev && ev.detail && ev.detail.theme === 'daylight' ? 'daylight' : 'orbital';
      if ($('u-theme') && $('u-theme').value !== value) { $('u-theme').value = value; }
    });
  }

  /* ================================================================ 分段切换 */
  function switchTab(name) {
    var buttons = document.querySelectorAll('[data-settings-tab]');
    Array.prototype.forEach.call(buttons, function (b) {
      var on = b.getAttribute('data-settings-tab') === name;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    var admin = $('adminPanels');
    if (!admin) { return; }
    var isAdmin = name === 'admin';
    admin.hidden = !isAdmin;
    if ($('panelUser')) { $('panelUser').hidden = isAdmin; }
    if (isAdmin && !window.__sfaAdminLoaded) {
      window.__sfaAdminLoaded = true;
      loadAdmin();
      loadInvites();
    }
  }

  /* ================================================================ 系统设置 */
  var presets = [];

  function paintVlm(s) {
    s = s || {};
    if ($('a-vlm-enabled')) { $('a-vlm-enabled').checked = !!s.vlm_enabled; }
    if ($('a-vlm-timeout')) { $('a-vlm-timeout').value = s.vlm_timeout || 30; }
    if ($('a-vlm-provider')) { $('a-vlm-provider').value = s.vlm_provider || 'zhipu'; }
    if ($('a-vlm-base')) { $('a-vlm-base').value = s.vlm_base_url || ''; }
    if ($('a-vlm-model')) { $('a-vlm-model').value = s.vlm_model || ''; }
    if ($('a-vlm-key')) { $('a-vlm-key').value = ''; }
    var hint = $('vlmKeyHint');
    if (hint) {
      hint.textContent = s.vlm_has_api_key
        ? ('已配置 API Key：' + (s.vlm_api_key_masked || '****') + '（留空提交保持不变）')
        : '尚未配置 API Key';
    }
    var badge = $('vlmReadyBadge');
    if (badge) {
      var ready = !!s.vlm_ready;
      badge.textContent = ready ? '已就绪' : (s.vlm_enabled ? '配置不完整' : '未启用');
      badge.className = 'badge ' + (ready ? 'ok' : (s.vlm_enabled ? 'gold' : ''));
    }
    paintPreset(s.vlm_provider || 'zhipu');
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
    if ($('a-smtp-enabled')) { $('a-smtp-enabled').checked = !!s.smtp_enabled; }
    if ($('a-smtp-tls')) { $('a-smtp-tls').checked = s.smtp_use_tls !== false; }
    if ($('a-smtp-host')) { $('a-smtp-host').value = s.smtp_host || ''; }
    if ($('a-smtp-port')) { $('a-smtp-port').value = s.smtp_port || 465; }
    if ($('a-smtp-user')) { $('a-smtp-user').value = s.smtp_username || ''; }
    if ($('a-smtp-from')) { $('a-smtp-from').value = s.smtp_from || ''; }
    if ($('a-smtp-pass')) { $('a-smtp-pass').value = ''; }
    var hint = $('smtpPassHint');
    if (hint) {
      hint.textContent = s.smtp_has_password
        ? ('已配置密码：' + (s.smtp_password_masked || '****') + '（留空提交保持不变）')
        : '尚未配置密码（可兼容 .env 的 SFA_SMTP_PASS）';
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
  }

  function loadAdmin() {
    api('/api/v1/admin/settings').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        var badge = $('adminSettingsBadge');
        if (badge) { badge.textContent = r.status === 403 ? '需要管理员权限' : '读取失败'; badge.className = 'badge danger'; }
        return;
      }
      presets = d.presets || [];
      var s = d.settings || {};
      paintVlm(s);
      paintSmtp(s);
      paintPolicy(s);
      var badge = $('adminSettingsBadge');
      if (badge) { badge.textContent = '已读取'; badge.className = 'badge ok'; }
    }).catch(function () {
      var badge = $('adminSettingsBadge');
      if (badge) { badge.textContent = '网络异常'; badge.className = 'badge danger'; }
    });
  }

  function collectSystem() {
    var out = {
      vlm_enabled: !!($('a-vlm-enabled') && $('a-vlm-enabled').checked),
      vlm_timeout: parseInt($('a-vlm-timeout').value, 10) || 30,
      vlm_provider: $('a-vlm-provider') ? $('a-vlm-provider').value : 'zhipu',
      vlm_base_url: $('a-vlm-base') ? $('a-vlm-base').value.trim() : '',
      vlm_model: $('a-vlm-model') ? $('a-vlm-model').value.trim() : '',
      smtp_enabled: !!($('a-smtp-enabled') && $('a-smtp-enabled').checked),
      smtp_use_tls: !!($('a-smtp-tls') && $('a-smtp-tls').checked),
      smtp_host: $('a-smtp-host') ? $('a-smtp-host').value.trim() : '',
      smtp_port: parseInt($('a-smtp-port').value, 10) || 465,
      smtp_username: $('a-smtp-user') ? $('a-smtp-user').value.trim() : '',
      smtp_from: $('a-smtp-from') ? $('a-smtp-from').value.trim() : '',
      registration_enabled: !!($('a-reg-enabled') && $('a-reg-enabled').checked),
      invite_required: !!($('a-invite-required') && $('a-invite-required').checked),
      max_parallel_tasks: parseInt($('a-max-parallel') && $('a-max-parallel').value, 10) || 20
    };
    var key = $('a-vlm-key') ? $('a-vlm-key').value.trim() : '';
    if (key) { out.vlm_api_key = key; }
    var pass = $('a-smtp-pass') ? $('a-smtp-pass').value : '';
    if (pass) { out.smtp_password = pass; }
    return out;
  }

  function saveSystem() {
    var result = $('systemSaveResult');
    setHint(result, '保存中…');
    api('/api/v1/admin/settings', { method: 'PATCH', body: collectSystem() }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setHint(result, '保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      var s = d.settings || {};
      paintVlm(s);
      paintSmtp(s);
      paintPolicy(s);
      setHint(result, '系统设置已保存', 'ok');
      var badge = $('adminSettingsBadge');
      if (badge) { badge.textContent = '已保存'; badge.className = 'badge ok'; }
    }).catch(function () {
      setHint(result, '网络异常，未保存', 'err');
    });
  }

  function testVlm() {
    var result = $('vlmTestResult');
    setHint(result, '正在请求已保存的模型配置…');
    api('/api/v1/admin/settings/vlm/test', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (d.ok) {
        setHint(result, '连接成功 · ' + (d.model || '') + ' · ' + (d.latency_ms || 0) + ' ms', 'ok');
      } else {
        setHint(result, '连接失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
      }
    }).catch(function () {
      setHint(result, '网络异常，测试未完成', 'err');
    });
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

  function bindAdmin() {
    var presetsHost = document.querySelector('.preset-row');
    if (presetsHost) {
      presetsHost.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-vlm-preset]') : null;
        if (!btn) { return; }
        var key = btn.getAttribute('data-vlm-preset');
        if ($('a-vlm-provider')) { $('a-vlm-provider').value = key; }
        if ($('a-vlm-base')) { $('a-vlm-base').value = btn.getAttribute('data-base-url') || ''; }
        if ($('a-vlm-model')) { $('a-vlm-model').value = btn.getAttribute('data-model') || ''; }
        paintPreset(key);
      });
    }
    if ($('btn-save-system')) { $('btn-save-system').addEventListener('click', saveSystem); }
    if ($('btn-test-vlm')) { $('btn-test-vlm').addEventListener('click', testVlm); }
    if ($('btn-test-smtp')) { $('btn-test-smtp').addEventListener('click', testSmtp); }
    if ($('btn-create-invites')) { $('btn-create-invites').addEventListener('click', createInvites); }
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

  function paintInvites(items) {
    var body = document.querySelector('#invites-table tbody');
    var badge = $('inviteListBadge');
    if (!body) { return; }
    if (!items || !items.length) {
      body.innerHTML = '<tr><td colspan="6" class="empty-cell">还没有邀请码，点击「生成邀请码」创建。</td></tr>';
      if (badge) { badge.textContent = '共 0 个'; badge.className = 'badge'; }
      return;
    }
    body.innerHTML = items.map(function (it) {
      var expiry = it.permanent ? '永久有效' : fmtTime(it.expires_at);
      var revoke = it.status === 'revoked'
        ? '<span class="hint">已撤销</span>'
        : '<button class="btn danger sm" type="button" data-revoke="' + esc(it.code) + '">撤销</button>';
      return '<tr>' +
        '<td><span class="invite-code mono">' + esc(it.code) + '</span>' +
          '<button class="btn ghost sm" type="button" data-copy="' + esc(it.code) + '">复制</button></td>' +
        '<td><span class="badge ' + statusClass(it.status) + '">' + esc(it.status_label) + '</span></td>' +
        '<td class="num mono">' + Number(it.used_count || 0) + ' / ' + Number(it.max_uses || 1) + '</td>' +
        '<td class="small mono">' + esc(expiry) + '</td>' +
        '<td class="small">' + esc(it.note || '—') + '</td>' +
        '<td>' + revoke + '</td>' +
        '</tr>';
    }).join('');
    if (badge) {
      var active = items.filter(function (it) { return it.status === 'active'; }).length;
      badge.textContent = '可用 ' + active + ' / 共 ' + items.length;
      badge.className = 'badge ' + (active ? 'ok' : '');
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
      paintInvites(d.items || []);
    }).catch(function () {
      var badge = $('inviteListBadge');
      if (badge) { badge.textContent = '网络异常'; badge.className = 'badge danger'; }
    });
  }

  function createInvites() {
    var result = $('inviteResult');
    var body = {
      count: parseInt($('inv-count').value, 10) || 1,
      max_uses: parseInt($('inv-uses').value, 10) || 1,
      days: parseInt($('inv-days').value, 10) || 0,
      note: $('inv-note') ? $('inv-note').value.trim() : ''
    };
    if (body.days < 0) { body.days = 0; }
    setHint(result, '正在生成…');
    api('/api/v1/admin/invites', { method: 'POST', body: body }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setHint(result, '生成失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      var codes = (d.items || []).map(function (it) { return it.code; });
      setHint(result, '已生成 ' + codes.length + ' 个：' + codes.join('  '), 'ok');
      loadInvites();
    }).catch(function () {
      setHint(result, '网络异常，生成未完成', 'err');
    });
  }

  function bindInvites() {
    var table = $('invites-table');
    if (!table) { return; }
    table.addEventListener('click', function (ev) {
      var target = ev.target;
      if (!target || !target.getAttribute) { return; }
      var copy = target.getAttribute('data-copy');
      if (copy) {
        copyText(copy, function (ok) {
          var result = $('inviteResult');
          setHint(result, ok ? ('已复制 ' + copy) : '复制失败，请手动选中复制', ok ? 'ok' : 'err');
        });
        return;
      }
      var revoke = target.getAttribute('data-revoke');
      if (revoke) {
        target.disabled = true;
        api('/api/v1/admin/invites/' + encodeURIComponent(revoke), { method: 'DELETE' }).then(function (r) {
          var d = r.body || {};
          var result = $('inviteResult');
          if (!d.ok) {
            target.disabled = false;
            setHint(result, '撤销失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
            return;
          }
          setHint(result, '已撤销 ' + revoke, 'ok');
          loadInvites();
        }).catch(function () {
          target.disabled = false;
          setHint($('inviteResult'), '网络异常，撤销未完成', 'err');
        });
      }
    });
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
      paintUserBadge('已同步其他端修改 · 修订 ' + userRev, 'ok');
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (!$('settingsRoot')) { return; }
    bindUser();
    bindAdmin();
    bindInvites();
    bindSync();
    loadUser();
    Array.prototype.forEach.call(document.querySelectorAll('[data-settings-tab]'), function (b) {
      b.addEventListener('click', function () {
        switchTab(b.getAttribute('data-settings-tab'));
      });
    });
  });
})();
