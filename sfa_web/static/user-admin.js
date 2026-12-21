/* Gate 14A · 用户管理（管理员设置页「用户管理」Tab）
 *  - 模块 1 用户详情：4 张汇总 KPI + 列表视图 / 裂变树视图切换 + 右侧滑出详情抽屉；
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

  var state = {
    loaded: false,
    view: 'list',
    filter: 'all',
    q: '',
    items: [],
    tree: [],
    summary: { total: 0, online: 0, anomaly: 0, banned: 0 },
    currentDetailId: 0,
    banTarget: null,
    searchTimer: null
  };

  /* ---------------------------------------------------------------- 汇总 KPI */
  function paintSummary(summary) {
    summary = summary || {};
    if ($('userSumTotal')) { $('userSumTotal').textContent = String(summary.total || 0); }
    if ($('userSumOnline')) { $('userSumOnline').textContent = String(summary.online || 0); }
    if ($('userSumAnomaly')) { $('userSumAnomaly').textContent = String(summary.anomaly || 0); }
    if ($('userSumBanned')) { $('userSumBanned').textContent = String(summary.banned || 0); }
    var badge = $('userModuleBadge');
    if (badge) {
      badge.textContent = '共 ' + Number(summary.total || 0) + ' 人';
      badge.className = 'badge';
    }
  }

  /* ---------------------------------------------------------------- 标签渲染 */
  function tagsHtml(item) {
    var parts = [];
    (item.tags || []).forEach(function (t) {
      var cls = t.level === 'danger' ? 'danger' : 'gold';
      parts.push('<span class="badge tag-pill ' + cls + '" title="' + esc(t.detail || '') + '">' +
        esc(t.label || t.key) + '</span>');
    });
    (item.ai_tags || []).forEach(function (label) {
      parts.push('<span class="badge tag-pill ai" title="AI 异常诊断">AI · ' + esc(label) + '</span>');
    });
    return parts.join('');
  }

  function statusHtml(item) {
    var parts = [];
    if (item.banned) {
      var ban = item.ban || {};
      parts.push('<span class="badge danger user-ban-badge">已封禁' +
        (ban.permanent ? ' · 永久' : '') + '</span>');
    }
    if (item.online) {
      parts.push('<span class="badge online"><span class="dot"></span>在线</span>');
    } else if (!item.banned) {
      parts.push('<span class="badge">离线</span>');
    }
    if (item.is_admin) { parts.push('<span class="badge gold">管理员</span>'); }
    return parts.join('');
  }

  /* ---------------------------------------------------------------- 列表视图 */
  function paintUsers(items) {
    var body = document.querySelector('#usersTable tbody');
    if (!body) { return; }
    if (!items || !items.length) {
      body.innerHTML = '<tr><td colspan="7" class="empty-cell">没有符合条件的用户</td></tr>';
      return;
    }
    body.innerHTML = items.map(function (it) {
      var action = it.banned
        ? '<button class="btn ghost sm" type="button" data-user-unban="' + it.id + '">启封</button>'
        : (it.is_admin ? '' : '<button class="btn danger sm" type="button" data-user-ban="' + it.id + '">封禁</button>');
      var channelCls = it.client_kind === 'app' ? 'app' : (it.client_kind === 'frp' ? 'frp' : 'none');
      return '<tr class="user-row' + (it.banned ? ' banned' : '') + '" data-user-id="' + it.id + '">' +
        '<td class="user-cell">' +
          '<div class="user-ident">' +
            '<b class="user-nick">' + esc(it.nickname || '未命名') + '</b>' +
            clientBadge(it.channel, it.client_label) +
          '</div>' +
          '<div class="user-mail mono">' + esc(it.email) + '</div>' +
        '</td>' +
        '<td class="user-status-cell">' +
          '<div class="user-status-row">' + statusHtml(it) + '</div>' +
          '<div class="user-tag-row">' + tagsHtml(it) + '</div>' +
        '</td>' +
        '<td class="small mono">' + esc(fmtDate(it.created_at)) + '</td>' +
        '<td class="num mono">' +
          (it.downstream_count > 0
            ? '<button class="link-btn user-downstream-link" type="button" data-user-locate="' + it.id +
              '" title="定位裂变子树">' + it.downstream_count + ' 人</button>'
            : '<span class="muted">0</span>') +
        '</td>' +
        '<td class="num mono small">' +
          '<div>' + esc(fmtDuration(it.session_seconds)) + '</div>' +
          '<div class="muted">累计 ' + esc(fmtDuration(it.total_seconds)) + '</div>' +
        '</td>' +
        '<td class="num mono small">' + esc(fmtBytes(it.total_down_bytes)) + '</td>' +
        '<td class="user-actions-cell">' +
          '<button class="btn ghost sm" type="button" data-user-detail="' + it.id + '">详情</button>' +
          action +
        '</td>' +
      '</tr>';
    }).join('');
  }

  /* ---------------------------------------------------------------- 裂变树视图 */
  function treeNodeHtml(node, depth, highlightId) {
    var children = (node.children || []).map(function (child) {
      return treeNodeHtml(child, depth + 1, highlightId);
    }).join('');
    var cls = 'fission-node user-tree-node' + (depth > 0 ? ' child' : ' parent') +
      (node.banned ? ' banned' : '') +
      (Number(node.user_id) === Number(highlightId) ? ' locate' : '');
    var badge = '<span class="badge client-badge ' +
      (node.client_kind === 'app' ? 'app' : (node.client_kind === 'frp' ? 'frp' : 'none')) + '">' +
      esc(node.client_label || '未绑定') + '</span>';
    var banMark = node.banned ? '<span class="badge danger tree-ban-mark">封禁</span>' : '';
    var onlineMark = node.online ? '<span class="badge online"><span class="dot"></span>在线</span>' : '';
    var inviteMeta = node.invitee_count > 0
      ? '<span class="fission-meta">直邀 ' + Number(node.invitee_count) + ' 人' +
        (node.downstream_total > node.invitee_count ? ' · 下游 ' + Number(node.downstream_total) + ' 人' : '') +
        '</span>'
      : '';
    return '<div class="user-tree-branch" data-depth="' + depth + '">' +
      '<div class="' + cls + '" data-user-id="' + node.user_id + '" role="button" tabindex="0">' +
        '<span class="fission-email">' + esc(node.nickname || '未命名') +
          ' <span class="tree-mail mono">' + esc(node.email) + '</span></span>' +
        inviteMeta + onlineMark + banMark + badge +
      '</div>' +
      (children ? '<div class="user-tree-children">' + children + '</div>' : '') +
    '</div>';
  }

  function paintTree(tree, highlightId) {
    var host = $('fissionTree');
    if (!host) { return; }
    if (!tree || !tree.length) {
      host.innerHTML = '<p class="hint">暂无用户</p>';
      return;
    }
    host.innerHTML = tree.map(function (root) {
      return '<div class="fission-root user-tree-root">' + treeNodeHtml(root, 0, highlightId) + '</div>';
    }).join('');
    if (highlightId) {
      var node = host.querySelector('.user-tree-node.locate');
      if (node && node.scrollIntoView) {
        try { node.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) { /* 忽略 */ }
      }
    }
  }

  /* ---------------------------------------------------------------- 视图切换 */
  function setView(view, highlightId) {
    state.view = view === 'tree' ? 'tree' : 'list';
    var listPane = $('userListView');
    var treePane = $('userTreeView');
    if (listPane) { listPane.hidden = state.view !== 'list'; }
    if (treePane) { treePane.hidden = state.view !== 'tree'; }
    Array.prototype.forEach.call(document.querySelectorAll('[data-user-view]'), function (btn) {
      var on = btn.getAttribute('data-user-view') === state.view;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    if (state.view === 'tree') { paintTree(state.tree, highlightId); }
  }

  /* ---------------------------------------------------------------- 数据加载 */
  function loadUsers() {
    var query = '/api/v1/admin/users?status=' + encodeURIComponent(state.filter) +
      '&q=' + encodeURIComponent(state.q || '');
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
      state.loaded = true;
      state.items = d.items || [];
      state.tree = d.tree || [];
      state.summary = d.summary || {};
      paintSummary(state.summary);
      paintUsers(state.items);
      paintTree(state.tree, 0);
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

  /* ---------------------------------------------------------------- 详情抽屉 */
  function metricCell(label, value, sub) {
    return '<div class="ud-metric"><span class="ud-metric-label">' + esc(label) + '</span>' +
      '<b class="ud-metric-value mono">' + value + '</b>' +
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
        '<span class="ud-history-meta mono">' + esc(fmtDate(row.created_at, true)) +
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
        '<span class="ud-down-name">' + esc(child.nickname || '未命名') + '</span>' +
        '<span class="ud-down-mail mono">' + esc(child.email) + '</span>' +
        clientBadge(child.channel, child.client_label) +
        (child.banned ? '<span class="badge danger">封禁</span>' : '') +
      '</button>';
    }).join('') + '</div>';
  }

  function aiHtml(ai, ruleTags) {
    var parts = [];
    if (ai && ai.tags && ai.tags.length) {
      parts.push('<div class="ud-ai-result">');
      parts.push('<div class="ud-ai-tags">' + ai.tags.map(function (t) {
        return '<span class="badge tag-pill ai">AI · ' + esc(t) + '</span>';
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

    var html = '';
    html += '<div class="ud-section ud-identity">';
    html += '<div class="ud-ident-row">' +
      '<span class="badge ' + (user.is_admin ? 'gold' : '') + '">' + (user.is_admin ? '管理员' : '普通用户') + '</span>' +
      clientBadge(client.channel, client.label) +
      (d.online ? '<span class="badge online"><span class="dot"></span>在线</span>' : '<span class="badge">离线</span>') +
      (ban.banned ? '<span class="badge danger">已封禁' + (ban.permanent ? ' · 永久' : '') + '</span>' : '') +
      '</div>';
    html += '<div class="ud-meta-line"><span>允许通道</span><b>' + esc(user.allowed_channel_label || '通用') + '</b></div>';
    html += '<div class="ud-meta-line"><span>注册时间</span><b class="mono">' + esc(fmtDate(user.created_at, true)) + '</b></div>';
    html += '<div class="ud-meta-line"><span>最近登录</span><b class="mono">' + esc(fmtDate(user.last_login_at, true)) + '</b></div>';
    if (ban.banned) {
      html += '<div class="ud-ban-banner">' +
        '<b>封禁原因：</b>' + esc(ban.reason || '未填写') +
        '<br><span class="mono">解封时间：' + (ban.permanent ? '永久封禁' : esc(fmtDate(ban.banned_until, true))) + '</span>' +
        '</div>';
    }
    html += '</div>';

    // 指标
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
    html += '<div class="ud-tags">' + (tagsHtml({ tags: d.tags || [], ai_tags: [] }) || '<span class="hint">一级规则未命中异常标签</span>') + '</div>';
    html += '<div class="ud-ai-box" id="udAiBox">' + aiHtml(d.ai, d.tags) + '</div>';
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
        '<div><span>穿透端口</span><b class="mono">' + esc(device.remote_port || '—') + '</b></div>' +
        '<div><span>调试地址</span><b class="mono">' + esc(device.local_ip || '—') + ':' + esc(device.hdc_port || '—') + '</b></div>' +
        '<div><span>客户端版本</span><b class="mono">' + esc(device.app_version_name || '旧版客户端') +
          (device.app_version_code ? ' (' + Number(device.app_version_code) + ')' : '') + '</b></div>' +
        '<div><span>最近心跳</span><b class="mono">' + esc(fmtDate(device.last_seen_at, true)) + '</b></div>' +
        '<div><span>隧道状态</span><b>' + esc(d.tunnel_state || '—') + '</b></div>' +
      '</div>';
    } else {
      html += '<p class="hint">该用户尚未绑定设备</p>';
    }
    if (invite) {
      html += '<div class="ud-meta-line"><span>专属邀请码</span><b class="mono">' + esc(invite.code || '—') + '</b></div>';
    }
    html += '</div>';

    // 下游裂变概览
    var downstream = d.downstream || {};
    html += '<div class="ud-section"><h4>下游裂变概览 <span class="hint">直邀 ' +
      Number(downstream.direct_count || 0) + ' 人 · 下游 ' + Number(downstream.downstream_total || 0) + ' 人</span></h4>' +
      downstreamHtml(downstream) + '</div>';

    // 历史封禁记录
    html += '<div class="ud-section"><h4>历史封禁记录</h4>' + banHistoryHtml(d.ban_history || []) + '</div>';

    // 底部操作
    html += '<div class="ud-footer-actions">';
    if (user.is_admin) {
      html += '<span class="hint">管理员账号不可封禁</span>';
    } else if (ban.banned) {
      html += '<button class="btn primary-solid" type="button" id="btnDrawerUnban" data-user-unban="' + user.id + '">启封该用户</button>';
    } else {
      html += '<button class="btn danger" type="button" id="btnDrawerBan" data-user-ban="' + user.id + '">封禁该用户</button>';
    }
    html += '</div>';

    body.innerHTML = html;
    var aiBtn = $('btnUserAiDiagnose');
    if (aiBtn) {
      aiBtn.addEventListener('click', function () { runAiDiagnose(user.id, aiBtn); });
    }
  }

  function openDrawer(userId) {
    state.currentDetailId = Number(userId) || 0;
    var drawer = $('userDrawer');
    var mask = $('userDrawerMask');
    if (!drawer || !mask) { return; }
    drawer.hidden = false;
    mask.hidden = false;
    // 下一帧加 open 类触发滑入过渡
    window.requestAnimationFrame(function () {
      drawer.classList.add('open');
      mask.classList.add('open');
    });
    drawer.setAttribute('aria-hidden', 'false');
    if ($('userDrawerBody')) { $('userDrawerBody').innerHTML = '<p class="hint">正在读取用户详情…</p>'; }
    api('/api/v1/admin/users/' + encodeURIComponent(userId)).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if ($('userDrawerBody')) {
          $('userDrawerBody').innerHTML = '<p class="hint">读取失败：' +
            esc(d.msg || d.detail || ('HTTP ' + r.status)) + '</p>';
        }
        return;
      }
      paintDetail(d);
    }).catch(function () {
      if ($('userDrawerBody')) { $('userDrawerBody').innerHTML = '<p class="hint">网络异常，详情未读取</p>'; }
    });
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
  }

  function refreshAfterMutation(userId) {
    loadUsers();
    if (state.currentDetailId && Number(state.currentDetailId) === Number(userId) &&
        $('userDrawer') && !$('userDrawer').hidden) {
      openDrawer(userId);
    }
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
          model: d.model || '' }, []);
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

  function findItem(userId) {
    var target = Number(userId);
    for (var i = 0; i < state.items.length; i++) {
      if (Number(state.items[i].id) === target) { return state.items[i]; }
    }
    return null;
  }

  /* ---------------------------------------------------------------- 事件绑定 */
  function bind() {
    var table = $('usersTable');
    if (table) {
      table.addEventListener('click', function (ev) {
        var target = ev.target;
        if (!target || !target.getAttribute) { return; }
        var detailId = target.getAttribute('data-user-detail');
        if (detailId) { ev.stopPropagation(); openDrawer(detailId); return; }
        var banId = target.getAttribute('data-user-ban');
        if (banId) { ev.stopPropagation(); openBanModal(findItem(banId) || { id: Number(banId) }); return; }
        var unbanId = target.getAttribute('data-user-unban');
        if (unbanId) { ev.stopPropagation(); unbanUser(unbanId, findItem(unbanId)); return; }
        var locateId = target.getAttribute('data-user-locate');
        if (locateId) { ev.stopPropagation(); setView('tree', Number(locateId)); return; }
        var row = target.closest ? target.closest('tr[data-user-id]') : null;
        if (row) { openDrawer(row.getAttribute('data-user-id')); }
      });
    }
    var tree = $('fissionTree');
    if (tree) {
      tree.addEventListener('click', function (ev) {
        var node = ev.target && ev.target.closest ? ev.target.closest('.user-tree-node') : null;
        if (node) { openDrawer(node.getAttribute('data-user-id')); }
      });
      tree.addEventListener('keydown', function (ev) {
        if (ev.key !== 'Enter' && ev.key !== ' ') { return; }
        var node = ev.target && ev.target.closest ? ev.target.closest('.user-tree-node') : null;
        if (node) { ev.preventDefault(); openDrawer(node.getAttribute('data-user-id')); }
      });
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-user-view]'), function (btn) {
      btn.addEventListener('click', function () { setView(btn.getAttribute('data-user-view'), 0); });
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-user-filter]'), function (btn) {
      btn.addEventListener('click', function () {
        state.filter = btn.getAttribute('data-user-filter') || 'all';
        Array.prototype.forEach.call(document.querySelectorAll('[data-user-filter]'), function (b) {
          b.classList.toggle('on', b === btn);
        });
        loadUsers();
      });
    });
    var search = $('userSearch');
    if (search) {
      search.addEventListener('input', function () {
        state.q = search.value.trim();
        clearTimeout(state.searchTimer);
        state.searchTimer = setTimeout(loadUsers, 220);
      });
    }
    var mask = $('userDrawerMask');
    if (mask) { mask.addEventListener('click', closeDrawer); }
    if ($('btnUserDrawerClose')) { $('btnUserDrawerClose').addEventListener('click', closeDrawer); }
    var drawerBody = $('userDrawerBody');
    if (drawerBody) {
      drawerBody.addEventListener('click', function (ev) {
        var target = ev.target;
        if (!target || !target.getAttribute) { return; }
        var openId = target.getAttribute('data-user-open');
        if (openId) { openDrawer(openId); return; }
        var banId = target.getAttribute('data-user-ban');
        if (banId) { openBanModal(findItem(banId) || { id: Number(banId) }); return; }
        var unbanId = target.getAttribute('data-user-unban');
        if (unbanId) { unbanUser(unbanId, findItem(unbanId)); }
      });
    }
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        var modal = $('banModal');
        if (modal && !modal.hidden) { closeBanModal(); return; }
        var drawer = $('userDrawer');
        if (drawer && !drawer.hidden) { closeDrawer(); }
      }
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
    load: function () {
      if (!$('panelUsers')) { return; }
      loadUsers().then(function () {
        // Gate 14B：从聊天页成员/用户管理锚点跳转（#users-<id>）自动打开详情抽屉
        var target = pendingHashUser();
        if (target) { openDrawer(target); }
      });
    },
    refresh: loadUsers,
    open: openDrawer,
    close: closeDrawer,
    setView: setView
  };

  document.addEventListener('DOMContentLoaded', function () {
    if (!$('panelUsers')) { return; }
    bind();
    // Gate 14B：聊天页「查看用户 / 成员」跳转 #users-<id> → 自动切到用户管理 Tab 并打开抽屉
    if (pendingHashUser()) {
      var tab = document.querySelector('[data-settings-tab="users"]');
      if (tab) { tab.click(); }
    }
  });
})();
