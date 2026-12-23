/* Gate 17A：邀请码管理独立页脚本（从设置页迁出，KPI / 列表 / 生成弹窗逻辑保持不变）。
 * 外置脚本遵守 CSP script-src 'self'；GC：AGC 未验证时仅允许 FRP 通道邀请码。 */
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

  function flashStatus(text, kind) {
    showToast(text || '已保存');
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
        : '请先在「设置 → 能力接入 → AGC 自动签发」配置并测试通过，再生成通道 A / 通用邀请码（当前仅 FRP 助手通道可用）';
    }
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

  document.addEventListener('DOMContentLoaded', function () {
    if (!$('panelInvites')) { return; }
    bindInvites();
    syncInviteChannelGate();
    loadInvites();
  });
})();
