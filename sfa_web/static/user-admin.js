/* Gate 14C · 用户管理独立页（/app/users，仅管理员）
 *  - 顶部 4 张可交互 KPI 筛选卡（点击直接筛选列表，与筛选下拉框联动）；
 *  - 紧凑单行工具栏：搜索框 + 筛选下拉 + 排序下拉 + 升/降序切换；
 *  - 干净列表（隐藏滚动条）+ 每行 ⋯ 三点操作菜单（封禁 / 启封 / 聊天）；
 *  - 点击用户行打开双栏详情抽屉（左节点式裂变树 + 右用户详情，点击左栏节点右栏异步刷新）；
 *  - 封禁弹窗（1 天 / 3 天 / 30 天 / 永久 + 原因快捷标签 + 自定义补充）与启封；
 *  - 一级规则异常标签 + 二级 AI 异常诊断（结果落库缓存）；
 *  - 外置脚本遵守 CSP script-src 'self'，零内联脚本 / 零 onclick / 零 window.confirm。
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

  function pad2(n) { return n < 10 ? '0' + n : '' + n; }

  function fmtDate(ts, withTime) {
    var n = Number(ts) || 0;
    if (!n) { return '—'; }
    var d = new Date(n * 1000);
    if (isNaN(d.getTime())) { return '—'; }
    var base = d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
    if (!withTime) { return base; }
    return base + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }

  function fmtDuration(seconds) {
    var s = Math.max(0, Math.floor(Number(seconds) || 0));
    var days = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    var sec = s % 60;
    if (days > 0) { return days + ' 天 ' + pad2(h) + ':' + pad2(m) + ':' + pad2(sec); }
    return pad2(h) + ':' + pad2(m) + ':' + pad2(sec);
  }

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) { return n.toFixed(0) + ' B'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB'; }
    if (n < 1024 * 1024 * 1024) { return (n / 1024 / 1024).toFixed(2) + ' MB'; }
    return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  }

  function clientBadge(channel, label) {
    var kind = channel === 'app' ? 'app' : (channel === 'frp' ? 'frp' : 'none');
    var text = label || (kind === 'app' ? '星空助手' : (kind === 'frp' ? 'FRP助手' : '未绑定'));
    return '<span class="badge client-badge ' + kind + '">' + esc(text) + '</span>';
  }

  /* Gate 14E：本地确定性扁平卡通 SVG 头像（与聊天全站统一，零外部 CDN） */
  function avatarSeed(seed, fallbackName) {
    var s = String(seed || '').trim();
    if (/^[A-Za-z0-9_-]{1,64}$/.test(s)) { return s; }
    var code = 0;
    var text = String(fallbackName || 'guest');
    for (var i = 0; i < text.length; i++) { code = (code * 31 + text.charCodeAt(i)) % 999999; }
    return 'guest-' + code;
  }

  function avatarImg(seed, fallbackName, cls) {
    var s = avatarSeed(seed, fallbackName);
    return '<img class="user-avatar ' + (cls || '') + '" src="/api/v1/avatar/' +
      encodeURIComponent(s) + '.svg" alt="">';
  }

  var root = $('usersRoot');
  if (!root) { return; }
  var meId = Number(root.getAttribute('data-me-id') || 0);
  var viewerInitial = root.getAttribute('data-me-initial') === '1';

  var state = {
    filter: 'all',
    q: '',
    sortBy: 'created_at',
    order: 'desc',
    items: [],
    tree: [],
    summary: { total: 0, online: 0, tunnel_online_count: 0, anomaly: 0, banned: 0 },
    currentDetailId: 0,
    banTarget: null,
    menuTargetId: 0,
    searchTimer: null
  };

  /* ---------------------------------------------------------------- 汇总 KPI 筛选卡 */
  function paintSummary(summary) {
    summary = summary || {};
    if ($('userSumTotal')) { $('userSumTotal').textContent = String(summary.total || 0); }
    if ($('userSumOnline')) { $('userSumOnline').textContent = String(summary.online || 0); }
    if ($('userSumOnlineSub')) {
      $('userSumOnlineSub').textContent = '含隧道在线 ' + Number(summary.tunnel_online_count || 0) + ' 人';
    }
    if ($('userSumAnomaly')) { $('userSumAnomaly').textContent = String(summary.anomaly || 0); }
    if ($('userSumBanned')) { $('userSumBanned').textContent = String(summary.banned || 0); }
    var badge = $('userModuleBadge');
    if (badge) { badge.textContent = '共 ' + Number(summary.total || 0) + ' 人'; }
  }

  function syncKpiActive() {
    // 筛选下拉为 online / anomaly / banned 时对应 KPI 卡高亮；其余（all/app/frp/unbound）高亮「总用户数」
    var active = 'all';
    if (state.filter === 'online' || state.filter === 'anomaly' || state.filter === 'banned') {
      active = state.filter;
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-kpi-filter]'), function (card) {
      var on = card.getAttribute('data-kpi-filter') === active;
      card.classList.toggle('on', on);
      card.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if ($('userFilterSelect') && $('userFilterSelect').value !== state.filter) {
      $('userFilterSelect').value = state.filter;
    }
  }

  /* ---------------------------------------------------------------- 标签渲染（Gate 14G：管理员可删除 AI / 规则标签） */
  function tagRemoveBtn(kind, userId, key, label) {
    return '<button class="tag-x" type="button" data-tag-remove="' + esc(kind) + '"' +
      ' data-tag-user="' + Number(userId || 0) + '" data-tag-key="' + esc(key || '') + '"' +
      ' data-tag-label="' + esc(label || '') + '" aria-label="删除标签 ' + esc(label || key || '') +
      '" title="删除标签">×</button>';
  }

  function tagsHtml(item, userId) {
    var parts = [];
    (item.tags || []).forEach(function (t) {
      var cls = t.level === 'danger' ? 'danger' : 'gold';
      parts.push('<span class="badge tag-pill ' + cls + '" title="' + esc(t.detail || '') + '">' +
        esc(t.label || t.key) + tagRemoveBtn('rule', userId || item.id, t.key, t.label || t.key) + '</span>');
    });
    (item.ai_tags || []).forEach(function (label) {
      parts.push('<span class="badge tag-pill ai" title="AI 异常诊断">AI · ' + esc(label) +
        tagRemoveBtn('ai', userId || item.id, label, label) + '</span>');
    });
    return parts.join('');
  }

  function detailOnlineBadge(d) {
    var state = d.online_state || (d.tunnel_online ? 'tunnel' : (d.online ? 'web' : 'offline'));
    if (state === 'tunnel') {
      return '<span class="badge online"><span class="dot"></span>隧道在线</span>';
    }
    if (state === 'web') {
      return '<span class="badge web"><span class="dot"></span>网页在线</span>';
    }
    return '<span class="badge">离线</span>';
  }

  function statusHtml(item) {
    var parts = [];
    if (item.banned) {
      var ban = item.ban || {};
      parts.push('<span class="badge danger user-ban-badge">已封禁' +
        (ban.permanent ? ' · 永久' : '') + '</span>');
    }
    // Gate 20I-Hotfix：三态精准区分（隧道在线 / 仅网页在线 / 离线），与状态页、聊天绿点同源
    var onlineState = item.online_state || (item.tunnel_online ? 'tunnel' : (item.online ? 'web' : 'offline'));
    if (onlineState === 'tunnel') {
      parts.push('<span class="badge online"><span class="dot"></span>隧道在线</span>');
    } else if (onlineState === 'web') {
      parts.push('<span class="badge web"><span class="dot"></span>网页在线</span>');
    } else if (!item.banned) {
      parts.push('<span class="badge">离线</span>');
    }
    if (item.is_admin) { parts.push('<span class="badge gold">' + (item.is_initial_admin ? '初始管理员' : '管理员') + '</span>'); }
    return parts.join('');
  }

  /* ---------------------------------------------------------------- 列表 */
  function paintUsers(items) {
    var body = document.querySelector('#usersTable tbody');
    if (!body) { return; }
    if (!items || !items.length) {
      body.innerHTML = '<tr><td colspan="7" class="empty-cell">没有符合条件的用户</td></tr>';
      return;
    }
    body.innerHTML = items.map(function (it) {
      return '<tr class="user-row' + (it.banned ? ' banned' : '') + '" data-user-id="' + it.id + '">' +
        '<td class="user-cell">' +
          '<div class="user-cell-main">' +
            avatarImg(it.avatar_seed, it.nickname || it.email) +
            '<div class="user-cell-text">' +
              '<div class="user-ident">' +
                '<b class="user-nick">' + esc(it.nickname || '未命名') + '</b>' +
                clientBadge(it.channel, it.client_label) +
              '</div>' +
              '<div class="user-mail">' + esc(it.email) + '</div>' +
            '</div>' +
          '</div>' +
        '</td>' +
        '<td class="user-status-cell">' +
          '<div class="user-status-row">' + statusHtml(it) + '</div>' +
          '<div class="user-tag-row">' + tagsHtml(it, it.id) + '</div>' +
        '</td>' +
        '<td class="small">' + esc(fmtDate(it.created_at)) + '</td>' +
        '<td class="num">' +
          (it.downstream_count > 0
            ? '<span class="user-downstream-count">' + it.downstream_count + ' 人</span>'
            : '<span class="muted">0</span>') +
        '</td>' +
        '<td class="num small">' +
          '<div>' + esc(fmtDuration(it.session_seconds)) + '</div>' +
          '<div class="muted">累计 ' + esc(fmtDuration(it.total_seconds)) + '</div>' +
        '</td>' +
        '<td class="num small">' + esc(fmtBytes(it.total_down_bytes)) + '</td>' +
        '<td class="user-ops-col">' +
          '<button class="icon-btn user-more-btn" type="button" data-user-menu="' + it.id +
            '" aria-haspopup="menu" aria-label="更多操作" title="更多操作">⋯</button>' +
        '</td>' +
      '</tr>';
    }).join('');
  }

  /* ---------------------------------------------------------------- 三点操作菜单 */
  function closeActionMenu() {
    var menu = $('userActionMenu');
    if (menu) { menu.hidden = true; }
    state.menuTargetId = 0;
  }

  function openActionMenu(btn, item) {
    var menu = $('userActionMenu');
    if (!menu || !item) { return; }
    state.menuTargetId = Number(item.id) || 0;
    var banBtn = menu.querySelector('[data-menu-action="ban"]');
    var unbanBtn = menu.querySelector('[data-menu-action="unban"]');
    var delBtn = menu.querySelector('[data-menu-action="delete"]');
    var chatLink = $('userMenuChat');
    var isSelf = Number(item.id) === meId;
    var canBan = !item.banned && !item.is_admin;
    var canUnban = !!item.banned;
    var canChat = !isSelf;
    // Gate 16C：初始管理员不可被任何人降级 / 封禁 / 删除；仅初始管理员可撤销/删除授权管理员
    var canGrant = !item.is_admin && !item.banned && !isSelf;
    var canRevoke = !!item.is_admin && !item.is_initial_admin && viewerInitial && !isSelf;
    var canDelete = (!item.is_admin && !isSelf) || (!!item.is_admin && !item.is_initial_admin && viewerInitial && !isSelf);
    var grantBtn = menu.querySelector('[data-menu-action="grant-admin"]');
    var revokeBtn = menu.querySelector('[data-menu-action="revoke-admin"]');
    if (grantBtn) { grantBtn.hidden = !canGrant; }
    if (revokeBtn) { revokeBtn.hidden = !canRevoke; }
    if (banBtn) { banBtn.hidden = !canBan; }
    if (unbanBtn) { unbanBtn.hidden = !canUnban; }
    if (delBtn) { delBtn.hidden = !canDelete; }
    if (chatLink) {
      chatLink.hidden = !canChat;
      chatLink.setAttribute('href', '/app/chat?dm=' + encodeURIComponent(item.id));
    }
    menu.hidden = false;
    // 定位到按钮下方（空间不足时贴视口右缘，不溢出）
    var rect = btn.getBoundingClientRect();
    var menuW = menu.offsetWidth || 132;
    var menuH = menu.offsetHeight || 120;
    var left = rect.right - menuW;
    if (left < 8) { left = 8; }
    var top = rect.bottom + 6;
    if (top + menuH > window.innerHeight - 8) { top = Math.max(8, rect.top - menuH - 6); }
    menu.style.left = Math.round(left) + 'px';
    menu.style.top = Math.round(top) + 'px';
  }

  /* ---------------------------------------------------------------- 数据加载 */
  function loadUsers() {
    var query = '/api/v1/admin/users?status=' + encodeURIComponent(state.filter) +
      '&q=' + encodeURIComponent(state.q || '') +
      '&sort_by=' + encodeURIComponent(state.sortBy) +
      '&order=' + encodeURIComponent(state.order);
    return api(query).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        var body = document.querySelector('#usersTable tbody');
        if (body) {
          body.innerHTML = '<tr><td colspan="7" class="empty-cell">' +
            (r.status === 403 ? '需要管理员权限' : ('读取失败：' + esc(d.msg || d.detail || ('HTTP ' + r.status)))) +
            '</td></tr>';
        }
        return;
      }
      if (d.viewer && typeof d.viewer.is_initial_admin !== 'undefined') {
        viewerInitial = !!d.viewer.is_initial_admin;
      }
      state.items = d.items || [];
      state.tree = d.tree || [];
      state.summary = d.summary || {};
      paintSummary(state.summary);
      syncKpiActive();
      paintUsers(state.items);
      paintTree(state.tree, state.currentDetailId);
      var badge = $('userModuleBadge');
      if (badge && d.filtered !== undefined) {
        badge.textContent = '共 ' + Number(state.summary.total || 0) + ' 人' +
          (Number(d.filtered) !== Number(state.summary.total) ? ' · 当前 ' + Number(d.filtered) : '');
      }
    }).catch(function () {
      var body = document.querySelector('#usersTable tbody');
      if (body) { body.innerHTML = '<tr><td colspan="7" class="empty-cell">网络异常，读取失败</td></tr>'; }
    });
  }

  /* ---------------------------------------------------------------- 左栏节点式裂变树 */
  function treeNodeHtml(node, depth, highlightId) {
    var children = (node.children || []).map(function (child) {
      return treeNodeHtml(child, depth + 1, highlightId);
    }).join('');
    var active = Number(node.user_id) === Number(highlightId);
    var cls = 'node-tree-item' + (depth > 0 ? ' child' : ' root') +
      (node.banned ? ' banned' : '') + (active ? ' active' : '');
    var badge = clientBadge(node.channel, node.client_label);
    var dots = '';
    if (node.banned) {
      dots += '<span class="node-ban-mark" title="已封禁" aria-label="已封禁"></span>';
    } else if (node.online) {
      var treeLabel = (node.online_state === 'web' || (!node.tunnel_online && node.online)) ? '网页在线' : '隧道在线';
      dots += '<span class="node-online-dot' + (treeLabel === '网页在线' ? ' web' : '') +
        '" title="' + treeLabel + '" aria-label="' + treeLabel + '"></span>';
    }
    return '<div class="node-tree-branch" data-depth="' + depth + '">' +
      '<button class="' + cls + '" type="button" data-tree-node="' + node.user_id + '">' +
        dots +
        avatarImg(node.avatar_seed, node.nickname || node.email) +
        '<span class="node-tree-name">' + esc(node.nickname || '未命名') + '</span>' +
        (node.is_admin ? '<span class="node-admin-mark">' + (node.is_initial_admin ? '初始管理员' : '管理员') + '</span>' : '') +
        badge +
      '</button>' +
      (children ? '<div class="node-tree-children">' + children + '</div>' : '') +
    '</div>';
  }

  function paintTree(tree, highlightId) {
    var host = $('userTree');
    if (!host) { return; }
    if (!tree || !tree.length) {
      host.innerHTML = '<p class="hint">暂无用户</p>';
      return;
    }
    host.innerHTML = tree.map(function (rootNode) {
      return treeNodeHtml(rootNode, 0, highlightId);
    }).join('');
    if (highlightId) {
      var active = host.querySelector('.node-tree-item.active');
      if (active && active.scrollIntoView) {
        try { active.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) { /* 忽略 */ }
      }
    }
  }

  /* ---------------------------------------------------------------- 右栏用户详情 */
  function metricCell(label, value, sub) {
    return '<div class="ud-metric"><span class="ud-metric-label">' + esc(label) + '</span>' +
      '<b class="ud-metric-value">' + value + '</b>' +
      (sub ? '<span class="ud-metric-sub">' + sub + '</span>' : '') + '</div>';
  }

  function banHistoryHtml(rows) {
    if (!rows || !rows.length) { return '<p class="hint">暂无封禁记录</p>'; }
    return '<div class="ud-history">' + rows.map(function (row) {
      var cls = row.action === 'ban' ? 'danger' : 'ok';
      var until = row.action === 'ban'
        ? (Number(row.banned_until) === -1 ? '永久' : ('至 ' + fmtDate(row.banned_until, true)))
        : '';
      return '<div class="ud-history-item">' +
        '<span class="badge ' + cls + '">' + esc(row.action_label || row.action) + '</span>' +
        '<span class="ud-history-main">' + esc(row.reason || '—') + '</span>' +
        '<span class="ud-history-meta">' + esc(fmtDate(row.created_at, true)) +
          (until ? ' · ' + esc(until) : '') +
          (row.actor_email ? ' · ' + esc(row.actor_email) : '') + '</span>' +
      '</div>';
    }).join('') + '</div>';
  }

  function downstreamHtml(downstream) {
    downstream = downstream || {};
    var children = downstream.children || [];
    if (!children.length) { return '<p class="hint">暂无下游邀请用户</p>'; }
    return '<div class="ud-downstream">' + children.map(function (child) {
      return '<button class="ud-downstream-item" type="button" data-user-open="' + child.user_id + '">' +
        avatarImg(child.avatar_seed, child.nickname || child.email) +
        '<span class="ud-down-name">' + esc(child.nickname || '未命名') + '</span>' +
        '<span class="ud-down-mail">' + esc(child.email) + '</span>' +
        clientBadge(child.channel, child.client_label) +
        (child.banned ? '<span class="badge danger">封禁</span>' : '') +
      '</button>';
    }).join('') + '</div>';
  }

  function aiHtml(ai, userId) {
    var parts = [];
    if (ai && ai.tags && ai.tags.length) {
      parts.push('<div class="ud-ai-result">');
      parts.push('<div class="ud-ai-tags">' + ai.tags.map(function (t) {
        return '<span class="badge tag-pill ai">AI · ' + esc(t) +
          tagRemoveBtn('ai', userId || 0, t, t) + '</span>';
      }).join('') + '</div>');
      if (ai.advice) { parts.push('<p class="ud-ai-advice">' + esc(ai.advice) + '</p>'); }
      if (ai.at) {
        parts.push('<span class="hint">诊断于 ' + esc(fmtDate(ai.at, true)) +
          (ai.model ? ' · ' + esc(ai.model) : '') + '</span>');
      }
      parts.push('</div>');
    }
    return parts.join('');
  }

  function paintQuickActions(d) {
    var host = $('userDrawerQuick');
    if (!host) { return; }
    var user = (d && d.user) || {};
    var ban = (d && d.ban) || {};
    var parts = [];
    if (Number(user.id) !== meId) {
      parts.push('<a class="btn ghost sm" href="/app/chat?dm=' + encodeURIComponent(user.id) + '">发起聊天</a>');
    }
    if (user.is_admin) {
      parts.push('<span class="hint">' + (user.is_initial_admin ? '初始管理员不可降级或封禁' : '管理员账号不可封禁') + '</span>');
    } else if (ban.banned) {
      parts.push('<button class="btn primary-solid sm" type="button" data-drawer-unban="' + user.id + '">启封</button>');
    } else {
      parts.push('<button class="btn danger sm" type="button" data-drawer-ban="' + user.id + '">封禁</button>');
    }
    host.innerHTML = parts.join('');
  }

  function paintDetail(d) {
    var body = $('userDrawerBody');
    if (!body) { return; }
    var user = d.user || {};
    var ban = d.ban || {};
    var metrics = d.metrics || {};
    var device = d.device;
    var invite = d.invite;
    var client = d.client || {};
    if ($('userDrawerNickname')) { $('userDrawerNickname').textContent = user.nickname || '未命名'; }
    if ($('userDrawerEmail')) { $('userDrawerEmail').textContent = user.email || ''; }
    paintQuickActions(d);

    var html = '';
    html += '<div class="ud-section ud-identity">';
    html += '<div class="ud-identity-top">' +
      avatarImg(user.avatar_seed, user.nickname || user.email, 'ud-avatar') +
      '<div class="ud-ident-row">' +
        '<span class="badge ' + (user.is_admin ? 'gold' : '') + '">' + (user.is_admin ? (user.is_initial_admin ? '初始管理员' : '管理员') : '普通用户') + '</span>' +
        clientBadge(client.channel, client.label) +
        (detailOnlineBadge(d)) +
        (ban.banned ? '<span class="badge danger">已封禁' + (ban.permanent ? ' · 永久' : '') + '</span>' : '') +
      '</div>' +
    '</div>';
    html += '<div class="ud-meta-line"><span>允许通道</span><b>' + esc(user.allowed_channel_label || '通用') + '</b></div>';
    html += '<div class="ud-meta-line"><span>注册时间</span><b>' + esc(fmtDate(user.created_at, true)) + '</b></div>';
    html += '<div class="ud-meta-line"><span>最近登录</span><b>' + esc(fmtDate(user.last_login_at, true)) + '</b></div>';
    if (ban.banned) {
      html += '<div class="ud-ban-banner">' +
        '<b>封禁原因：</b>' + esc(ban.reason || '未填写') +
        '<br><span>解封时间：' + (ban.permanent ? '永久封禁' : esc(fmtDate(ban.banned_until, true))) + '</span>' +
        '</div>';
    }
    html += '</div>';

    // 完整指标
    html += '<div class="ud-section"><h4>完整指标</h4><div class="ud-metrics">' +
      metricCell('本次在线时长', esc(fmtDuration(metrics.session_seconds))) +
      metricCell('累计在线时长', esc(fmtDuration(metrics.total_seconds))) +
      metricCell('累计流量', esc(fmtBytes(metrics.total_down_bytes))) +
      metricCell('本次下行流量', esc(fmtBytes(metrics.session_down_bytes))) +
      metricCell('近 24h 断连', String(Number(metrics.reconnect_24h || 0)) + ' 次') +
      metricCell('近 24h 异常', String(Number(metrics.error_24h || 0)) + ' 次') +
      metricCell('下游裂变', String(Number(metrics.invitee_total || 0)) + ' 人',
        '深度 ' + Number(metrics.fission_depth || 0)) +
      metricCell('账号天数', String(Number(metrics.account_days || 1)) + ' 天') +
      '</div></div>';

    // 规则标签 + AI 诊断
    html += '<div class="ud-section"><h4>异常状态标签</h4>';
    html += '<div class="ud-tags">' + (tagsHtml({ tags: d.tags || [], ai_tags: [] }, user.id) || '<span class="hint">一级规则未命中异常标签</span>') + '</div>';
    html += '<div class="ud-ai-box" id="udAiBox">' + aiHtml(d.ai, user.id) + '</div>';
    html += '<div class="settings-action-row ud-ai-actions">' +
      '<button class="btn ghost sm" type="button" id="btnUserAiDiagnose">AI 异常诊断</button>' +
      '<span class="hint" id="udAiHint" role="status" aria-live="polite"></span>' +
      '</div>';
    html += '</div>';

    // 设备与通道
    html += '<div class="ud-section"><h4>设备与通道信息</h4>';
    if (device) {
      html += '<div class="ud-kv">' +
        '<div><span>设备名称</span><b>' + esc(device.name || '—') + '</b></div>' +
        '<div><span>平台</span><b>' + esc(device.platform || '—') + '</b></div>' +
        '<div><span>穿透端口</span><b>' + esc(device.remote_port || '—') + '</b></div>' +
        '<div><span>调试地址</span><b>' + esc(device.local_ip || '—') + ':' + esc(device.hdc_port || '—') + '</b></div>' +
        '<div><span>客户端版本</span><b>' + esc(device.app_version_name || '旧版客户端') +
          (device.app_version_code ? ' (' + Number(device.app_version_code) + ')' : '') + '</b></div>' +
        '<div><span>最近心跳</span><b>' + esc(fmtDate(device.last_seen_at, true)) + '</b></div>' +
        '<div><span>隧道状态</span><b>' + esc(d.tunnel_state || '—') + '</b></div>' +
      '</div>';
    } else {
      html += '<p class="hint">该用户尚未绑定设备</p>';
    }
    if (invite) {
      html += '<div class="ud-meta-line"><span>专属邀请码</span><b>' + esc(invite.code || '—') + '</b></div>';
    }
    html += '</div>';

    // 下游裂变概览
    var downstream = d.downstream || {};
    html += '<div class="ud-section"><h4>下游裂变概览 <span class="hint">直邀 ' +
      Number(downstream.direct_count || 0) + ' 人 · 下游 ' + Number(downstream.downstream_total || 0) + ' 人</span></h4>' +
      downstreamHtml(downstream) + '</div>';

    // 历史封禁记录
    html += '<div class="ud-section"><h4>历史封禁记录</h4>' + banHistoryHtml(d.ban_history || []) + '</div>';

    body.innerHTML = html;
    var aiBtn = $('btnUserAiDiagnose');
    if (aiBtn) {
      aiBtn.addEventListener('click', function () { runAiDiagnose(user.id, aiBtn); });
    }
    body.scrollTop = 0;
  }

  function selectDetail(userId) {
    var id = Number(userId) || 0;
    if (!id) { return; }
    state.currentDetailId = id;
    // 左栏高亮当前节点
    Array.prototype.forEach.call(document.querySelectorAll('#userTree .node-tree-item'), function (node) {
      node.classList.toggle('active', Number(node.getAttribute('data-tree-node')) === id);
    });
    var active = document.querySelector('#userTree .node-tree-item.active');
    if (active && active.scrollIntoView) {
      try { active.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) { /* 忽略 */ }
    }
    var body = $('userDrawerBody');
    if (body) { body.innerHTML = '<p class="hint">正在读取用户详情…</p>'; }
    if ($('userDrawerQuick')) { $('userDrawerQuick').innerHTML = ''; }
    return api('/api/v1/admin/users/' + encodeURIComponent(id)).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if (body) {
          body.innerHTML = '<p class="hint">读取失败：' +
            esc(d.msg || d.detail || ('HTTP ' + r.status)) + '</p>';
        }
        return;
      }
      paintDetail(d);
    }).catch(function () {
      if (body) { body.innerHTML = '<p class="hint">网络异常，详情未读取</p>'; }
    });
  }

  function openDrawer(userId) {
    var drawer = $('userDrawer');
    var mask = $('userDrawerMask');
    if (!drawer || !mask) { return; }
    drawer.hidden = false;
    mask.hidden = false;
    window.requestAnimationFrame(function () {
      drawer.classList.add('open');
      mask.classList.add('open');
    });
    drawer.setAttribute('aria-hidden', 'false');
    paintTree(state.tree, userId);
    selectDetail(userId);
  }

  function closeDrawer() {
    var drawer = $('userDrawer');
    var mask = $('userDrawerMask');
    if (!drawer || !mask) { return; }
    drawer.classList.remove('open');
    mask.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
    window.setTimeout(function () {
      if (!drawer.classList.contains('open')) {
        drawer.hidden = true;
        mask.hidden = true;
      }
    }, 220);
    state.currentDetailId = 0;
  }

  function refreshAfterMutation(userId) {
    return loadUsers().then(function () {
      if (userId && state.currentDetailId && Number(state.currentDetailId) === Number(userId) &&
          $('userDrawer') && !$('userDrawer').hidden) {
        return selectDetail(userId);
      }
      return null;
    });
  }

  /* ---------------------------------------------------------------- AI 诊断 */
  function runAiDiagnose(userId, btn) {
    var hint = $('udAiHint');
    var box = $('udAiBox');
    if (btn) { btn.disabled = true; }
    if (hint) { hint.textContent = '正在请求大模型研判…'; hint.className = 'hint'; }
    api('/api/v1/admin/users/' + encodeURIComponent(userId) + '/ai-diagnose', {
      method: 'POST', body: { force: true }
    }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        if (hint) {
          hint.textContent = d.msg || d.detail || ('诊断失败（HTTP ' + r.status + '）');
          hint.className = 'hint err';
        }
        return;
      }
      if (hint) {
        hint.textContent = d.cached ? '已读取缓存诊断结果' : 'AI 诊断完成并已缓存';
        hint.className = 'hint ok';
      }
      if (box) {
        box.innerHTML = aiHtml({ tags: d.tags || [], advice: d.advice || '', at: d.at || 0,
          model: d.model || '' }, userId);
      }
      loadUsers();
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      if (hint) { hint.textContent = '网络异常，诊断未完成'; hint.className = 'hint err'; }
    });
  }

  /* ---------------------------------------------------------------- 封禁弹窗 */
  function openBanModal(item) {
    if (!item) { return; }
    state.banTarget = item;
    var modal = $('banModal');
    if (!modal) { return; }
    if ($('banTargetName')) {
      $('banTargetName').textContent = (item.nickname || '未命名') + ' · ' + (item.email || '');
    }
    if ($('banReasonInput')) { $('banReasonInput').value = ''; }
    Array.prototype.forEach.call(document.querySelectorAll('#banModal input[name="ban-days"]'), function (radio) {
      radio.checked = radio.value === '1';
    });
    Array.prototype.forEach.call(document.querySelectorAll('.ban-reason-tag'), function (tag) {
      tag.classList.remove('on');
    });
    if ($('banHint')) {
      $('banHint').textContent = '封禁将立即停止该用户的种植任务、清除期望运行状态并拦截会话与设备令牌访问。';
      $('banHint').className = 'hint ban-hint';
    }
    modal.hidden = false;
  }

  function closeBanModal() {
    var modal = $('banModal');
    if (modal) { modal.hidden = true; }
    state.banTarget = null;
  }

  function selectedBanDays() {
    var checked = document.querySelector('#banModal input[name="ban-days"]:checked');
    return checked ? parseInt(checked.value, 10) : 1;
  }

  function confirmBan() {
    var target = state.banTarget;
    if (!target) { return; }
    var days = selectedBanDays();
    var reason = $('banReasonInput') ? $('banReasonInput').value.trim() : '';
    var hint = $('banHint');
    if (!reason) {
      if (hint) { hint.textContent = '请选择快捷原因或填写封禁原因'; hint.className = 'hint ban-hint err'; }
      return;
    }
    var btn = $('banConfirmBtn');
    if (btn) { btn.disabled = true; }
    api('/api/v1/admin/users/' + encodeURIComponent(target.id) + '/ban', {
      method: 'POST', body: { days: days, reason: reason }
    }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        if (hint) { hint.textContent = d.msg || d.detail || ('封禁失败（HTTP ' + r.status + '）'); hint.className = 'hint ban-hint err'; }
        return;
      }
      closeBanModal();
      if (window.SfaToast) { window.SfaToast('已封禁该用户'); }
      refreshAfterMutation(target.id);
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      if (hint) { hint.textContent = '网络异常，封禁未完成'; hint.className = 'hint ban-hint err'; }
    });
  }

  function unbanUser(userId, item) {
    var name = item ? (item.nickname || item.email || ('用户 #' + userId)) : ('用户 #' + userId);
    var doUnban = function () {
      api('/api/v1/admin/users/' + encodeURIComponent(userId) + '/unban', { method: 'POST', body: {} })
        .then(function (r) {
          var d = r.body || {};
          if (!d.ok) { return; }
          refreshAfterMutation(userId);
        }).catch(function () { /* 忽略网络错误，用户可重试 */ });
    };
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '启封用户',
        message: '确认解除「' + name + '」的封禁状态？启封后该账号可重新登录并恢复使用。',
        okText: '确认启封',
        danger: false,
        onConfirm: doUnban
      });
    } else {
      doUnban();
    }
  }

  function grantAdmin(userId, item) {
    var name = item ? ((item.nickname || '未命名') + ' · ' + (item.email || '')) : ('用户 #' + userId);
    var doGrant = function () {
      return api('/api/v1/admin/users/' + encodeURIComponent(userId) + '/grant-admin', {
        method: 'POST', body: {}
      }).then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          if (window.SfaToast) { window.SfaToast('授权失败：' + (d.msg || d.detail || ('HTTP ' + r.status))); }
          return;
        }
        if (window.SfaToast) { window.SfaToast('已授权为管理员'); }
        return refreshAfterMutation(userId);
      }).catch(function () {
        if (window.SfaToast) { window.SfaToast('网络异常，授权未完成'); }
      });
    };
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '授权管理员',
        message: '确认将「' + name + '」授权为管理员？授权后将拥有系统设置、邀请码、用户管理、禁言/封禁、清空群消息等全部管理员权限。',
        okText: '确认授权',
        danger: false,
        onConfirm: doGrant
      });
    } else { doGrant(); }
  }

  function revokeAdmin(userId, item) {
    var name = item ? ((item.nickname || '未命名') + ' · ' + (item.email || '')) : ('用户 #' + userId);
    var doRevoke = function () {
      return api('/api/v1/admin/users/' + encodeURIComponent(userId) + '/revoke-admin', {
        method: 'POST', body: {}
      }).then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          if (window.SfaToast) { window.SfaToast('撤销失败：' + (d.msg || d.detail || ('HTTP ' + r.status))); }
          return;
        }
        if (window.SfaToast) { window.SfaToast('已撤销管理员身份'); }
        return refreshAfterMutation(userId);
      }).catch(function () {
        if (window.SfaToast) { window.SfaToast('网络异常，撤销未完成'); }
      });
    };
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '撤销管理员身份',
        message: '确认撤销「' + name + '」的管理员身份？撤销后该账号将失去全部管理员权限，仅保留普通用户功能。',
        okText: '确认撤销',
        danger: true,
        onConfirm: doRevoke
      });
    } else { doRevoke(); }
  }

  function deleteUser(userId, item) {
    var name = item ? ((item.nickname || '未命名') + ' · ' + (item.email || '')) : ('用户 #' + userId);
    var doDelete = function () {
      return api('/api/v1/admin/users/' + encodeURIComponent(userId), { method: 'DELETE' }).then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          if (window.SfaToast) { window.SfaToast('删除失败：' + (d.msg || d.detail || ('HTTP ' + r.status))); }
          return;
        }
        if (window.SfaToast) { window.SfaToast('已彻底删除该用户'); }
        if (Number(state.currentDetailId) === Number(userId)) { closeDrawer(); }
        return loadUsers();
      }).catch(function () {
        if (window.SfaToast) { window.SfaToast('网络异常，删除未完成'); }
      });
    };
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '删除用户',
        message: '确认彻底删除「' + name + '」？删除后该账号及其设备绑定、任务时长、通知、封禁与聊天记录将被清除，'
          + '该邮箱等同于从未注册，需要凭邀请码重新注册，且不可恢复。',
        okText: '确认删除',
        danger: true,
        onConfirm: doDelete
      });
    } else {
      doDelete();
    }
  }

  /* Gate 14G：删除单个 AI / 规则异常标签，并即时刷新列表、KPI 与当前详情抽屉 */
  function removeTag(btn) {
    if (!btn) { return; }
    var kind = btn.getAttribute('data-tag-remove') || 'rule';
    var uid = Number(btn.getAttribute('data-tag-user') || 0);
    var key = btn.getAttribute('data-tag-key') || '';
    var label = btn.getAttribute('data-tag-label') || key;
    if (!uid || (!key && !label)) { return; }
    btn.disabled = true;
    api('/api/v1/admin/users/' + encodeURIComponent(uid) + '/tags', {
      method: 'DELETE',
      body: { kind: kind, key: key, label: label }
    }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        btn.disabled = false;
        if (window.SfaToast) { window.SfaToast('删除标签失败：' + (d.msg || d.detail || ('HTTP ' + r.status))); }
        return;
      }
      if (window.SfaToast) { window.SfaToast(kind === 'ai' ? '已删除 AI 标签' : '已删除异常标签'); }
      refreshAfterMutation(uid);
    }).catch(function () {
      btn.disabled = false;
      if (window.SfaToast) { window.SfaToast('网络异常，标签未删除'); }
    });
  }

  function findItem(userId) {
    var target = Number(userId);
    for (var i = 0; i < state.items.length; i++) {
      if (Number(state.items[i].id) === target) { return state.items[i]; }
    }
    return null;
  }

  /* ---------------------------------------------------------------- 排序与筛选 */
  function setFilter(next, fromKpi) {
    next = String(next || 'all');
    // 点击当前已激活的 KPI 卡或「总用户数」→ 切回全部
    if (fromKpi && next === state.filter && next !== 'all') { next = 'all'; }
    state.filter = next;
    syncKpiActive();
    loadUsers();
  }

  function setSort(sortBy, order) {
    state.sortBy = sortBy || state.sortBy;
    state.order = order === 'asc' ? 'asc' : 'desc';
    var dirBtn = $('btnUserSortDir');
    if (dirBtn) {
      dirBtn.setAttribute('data-order', state.order);
      dirBtn.classList.toggle('asc', state.order === 'asc');
    }
    if ($('userSortDirLabel')) { $('userSortDirLabel').textContent = state.order === 'asc' ? '升序' : '降序'; }
    if ($('userSortSelect') && $('userSortSelect').value !== state.sortBy) {
      $('userSortSelect').value = state.sortBy;
    }
    loadUsers();
  }

  /* ---------------------------------------------------------------- 事件绑定 */
  function bind() {
    // Gate 14G：委托处理异常标签 × 删除（阻止冒泡，避免触发行点击打开详情抽屉）
    document.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('[data-tag-remove]') : null;
      if (!btn) { return; }
      ev.stopPropagation();
      ev.preventDefault();
      removeTag(btn);
    }, true);
    // KPI 筛选卡
    Array.prototype.forEach.call(document.querySelectorAll('[data-kpi-filter]'), function (card) {
      card.addEventListener('click', function () {
        setFilter(card.getAttribute('data-kpi-filter') || 'all', true);
      });
    });
    var filterSelect = $('userFilterSelect');
    if (filterSelect) {
      filterSelect.addEventListener('change', function () {
        setFilter(filterSelect.value || 'all', false);
      });
    }
    var sortSelect = $('userSortSelect');
    if (sortSelect) {
      sortSelect.addEventListener('change', function () {
        setSort(sortSelect.value || 'created_at', state.order);
      });
    }
    if ($('btnUserSortDir')) {
      $('btnUserSortDir').addEventListener('click', function () {
        setSort(state.sortBy, state.order === 'desc' ? 'asc' : 'desc');
      });
    }
    var search = $('userSearch');
    if (search) {
      search.addEventListener('input', function () {
        state.q = search.value.trim();
        clearTimeout(state.searchTimer);
        state.searchTimer = setTimeout(loadUsers, 220);
      });
    }
    // 列表行点击 / 三点菜单
    var table = $('usersTable');
    if (table) {
      table.addEventListener('click', function (ev) {
        var target = ev.target;
        if (!target || !target.closest) { return; }
        var menuBtn = target.closest('[data-user-menu]');
        if (menuBtn) {
          ev.stopPropagation();
          var mid = menuBtn.getAttribute('data-user-menu');
          if (state.menuTargetId && Number(state.menuTargetId) === Number(mid)) {
            closeActionMenu();
            return;
          }
          openActionMenu(menuBtn, findItem(mid) || { id: Number(mid) });
          return;
        }
        var row = target.closest('tr[data-user-id]');
        if (row) {
          closeActionMenu();
          openDrawer(row.getAttribute('data-user-id'));
        }
      });
    }
    // 三点菜单项
    var menu = $('userActionMenu');
    if (menu) {
      menu.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-menu-action]') : null;
        if (!btn) { return; }
        var id = state.menuTargetId;
        var action = btn.getAttribute('data-menu-action');
        var item = findItem(id) || { id: id };
        closeActionMenu();
        if (action === 'ban') { openBanModal(item); }
        else if (action === 'unban') { unbanUser(id, item); }
        else if (action === 'grant-admin') { grantAdmin(id, item); }
        else if (action === 'revoke-admin') { revokeAdmin(id, item); }
        else if (action === 'delete') { deleteUser(id, item); }
      });
    }
    document.addEventListener('click', function (ev) {
      if (!state.menuTargetId) { return; }
      var t = ev.target;
      if (t && t.closest && (t.closest('#userActionMenu') || t.closest('[data-user-menu]'))) { return; }
      closeActionMenu();
    });
    var listScroll = $('userListScroll');
    if (listScroll) { listScroll.addEventListener('scroll', closeActionMenu); }
    window.addEventListener('resize', closeActionMenu);
    // 左栏裂变树节点点击 → 右栏异步刷新
    var treeHost = $('userTree');
    if (treeHost) {
      treeHost.addEventListener('click', function (ev) {
        var node = ev.target && ev.target.closest ? ev.target.closest('[data-tree-node]') : null;
        if (node) { selectDetail(node.getAttribute('data-tree-node')); }
      });
    }
    var mask = $('userDrawerMask');
    if (mask) { mask.addEventListener('click', closeDrawer); }
    if ($('btnUserDrawerClose')) { $('btnUserDrawerClose').addEventListener('click', closeDrawer); }
    // 抽屉顶部快捷操作
    var quick = $('userDrawerQuick');
    if (quick) {
      quick.addEventListener('click', function (ev) {
        var t = ev.target;
        if (!t || !t.closest) { return; }
        var banBtn = t.closest('[data-drawer-ban]');
        if (banBtn) { openBanModal(findItem(banBtn.getAttribute('data-drawer-ban')) || { id: Number(banBtn.getAttribute('data-drawer-ban')) }); return; }
        var unbanBtn = t.closest('[data-drawer-unban]');
        if (unbanBtn) { unbanUser(unbanBtn.getAttribute('data-drawer-unban'), findItem(unbanBtn.getAttribute('data-drawer-unban'))); }
      });
    }
    var drawerBody = $('userDrawerBody');
    if (drawerBody) {
      drawerBody.addEventListener('click', function (ev) {
        var target = ev.target;
        if (!target || !target.closest) { return; }
        var openBtn = target.closest('[data-user-open]');
        if (openBtn) { selectDetail(openBtn.getAttribute('data-user-open')); }
      });
    }
    document.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Escape') { return; }
      var modal = $('banModal');
      if (modal && !modal.hidden) { closeBanModal(); return; }
      if (state.menuTargetId) { closeActionMenu(); return; }
      var drawer = $('userDrawer');
      if (drawer && !drawer.hidden) { closeDrawer(); }
    });
    // 封禁弹窗
    if ($('banModalClose')) { $('banModalClose').addEventListener('click', closeBanModal); }
    if ($('banCancelBtn')) { $('banCancelBtn').addEventListener('click', closeBanModal); }
    if ($('banConfirmBtn')) { $('banConfirmBtn').addEventListener('click', confirmBan); }
    var modal = $('banModal');
    if (modal) {
      modal.addEventListener('click', function (ev) {
        if (ev.target === modal) { closeBanModal(); }
      });
    }
    Array.prototype.forEach.call(document.querySelectorAll('.ban-reason-tag'), function (tag) {
      tag.addEventListener('click', function () {
        var reason = tag.getAttribute('data-ban-reason') || '';
        Array.prototype.forEach.call(document.querySelectorAll('.ban-reason-tag'), function (t) {
          t.classList.toggle('on', t === tag);
        });
        if ($('banReasonInput')) { $('banReasonInput').value = reason; }
      });
    });
  }

  function pendingHashUser() {
    var hash = String(window.location.hash || '');
    if (hash.indexOf('#users-') !== 0) { return 0; }
    var id = parseInt(hash.slice(7), 10);
    return isNaN(id) ? 0 : id;
  }

  window.SfaUserAdmin = {
    load: loadUsers,
    refresh: loadUsers,
    open: openDrawer,
    close: closeDrawer
  };

  document.addEventListener('DOMContentLoaded', function () {
    bind();
    loadUsers().then(function () {
      var target = pendingHashUser();
      if (target) { openDrawer(target); }
    });
  });
})();
