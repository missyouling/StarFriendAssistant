/* Gate 22A：好友采集工作台（Apple 极简全宽 + 吸顶 Toast 自动保存 + 流水分页 24 条）。 */
(function () {
  'use strict';

  var state = {
    status: null,
    logs: null,
    page: 1,
    pageSize: 24,
    configSaving: false,
    configPending: null,
    startBusy: false,
    toastTimer: null
  };
  var STATUS_TEXT = { ok: '成功', empty: '无可采', skipped: '跳过', error: '异常' };

  function $(id) { return document.getElementById(id); }

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }

  function api(path, opt) {
    opt = opt || {};
    return fetch(path, {
      method: opt.method || 'GET',
      headers: Object.assign({ 'Content-Type': 'application/json' }, opt.headers || {}),
      body: opt.body ? JSON.stringify(opt.body) : undefined,
      credentials: 'same-origin',
      cache: 'no-store'
    }).then(function (res) {
      return res.json().then(function (body) { return { status: res.status, body: body }; });
    });
  }

  function showCollectToast(text, kind) {
    var el = $('collectToast');
    if (!el) { return; }
    el.textContent = String(text || '');
    el.className = 'collect-toast' + (kind ? ' ' + kind : '');
    el.hidden = false;
    void el.offsetWidth;
    el.classList.add('show');
    if (state.toastTimer) { clearTimeout(state.toastTimer); }
    state.toastTimer = setTimeout(function () {
      state.toastTimer = null;
      el.classList.remove('show');
      setTimeout(function () {
        if (!el.classList.contains('show')) { el.hidden = true; }
      }, 260);
    }, 2000);
  }

  function renderStatus() {
    var d = state.status;
    if (!d || !d.ok) { return; }
    var cfg = d.config || {};
    var quota = d.quota || {};
    var runtime = d.runtime || {};
    var cap = Number(quota.daily_cap || cfg.daily_cap || 200);
    var used = Number(quota.harvested_count || 0);
    var remaining = Number(quota.remaining || 0);
    var visits = Number(quota.visits_count || 0);
    var pct = cap > 0 ? Math.max(0, Math.min(100, Math.round(used * 100 / cap))) : 0;

    var badge = $('collectBadge');
    if (badge) {
      var label = String(d.status_label || '空闲');
      badge.textContent = label;
      var cls = 'badge';
      if (label === '采集中') { cls += ' online'; }
      else if (label === '等待种植窗') { cls += ' waiting'; }
      else if (label === '今日已达上限') { cls += ' waiting'; }
      badge.className = cls;
    }
    if ($('collectQuotaText')) {
      $('collectQuotaText').textContent = '今日已采 ' + used + ' / ' + cap + ' 朵';
    }
    if ($('collectVisitsText')) {
      $('collectVisitsText').textContent = '已拜访 ' + visits + ' 位好友';
    }
    if ($('collectQuotaFill')) { $('collectQuotaFill').style.width = pct + '%'; }
    if ($('collectQuotaBar')) {
      $('collectQuotaBar').setAttribute('aria-valuemax', String(cap));
      $('collectQuotaBar').setAttribute('aria-valuenow', String(used));
    }

    var running = !!runtime.running || runtime.state === 'starting' || runtime.state === 'running';
    var toggle = $('collectToggle');
    if (toggle) {
      toggle.textContent = running ? '停止采集' : '开始采集';
      toggle.className = 'btn ' + (running ? 'collect-stop' : 'primary');
      var blocked = !cfg.enabled || (remaining <= 0 && !running);
      toggle.disabled = !!state.startBusy || blocked;
      toggle.setAttribute('aria-disabled', toggle.disabled ? 'true' : 'false');
      if (blocked) {
        toggle.title = !cfg.enabled ? '已停用好友采集' : '今日已达上限，明日 00:00 自动重置';
      } else {
        toggle.title = running ? '优雅停止本次好友采集' : '立即开始一轮好友采集';
      }
    }
    var hint = $('collectRuntimeHint');
    if (hint) {
      if (running) {
        hint.textContent = runtime.message || '采集中…';
      } else if (remaining <= 0) {
        hint.textContent = '今日配额已用完，明日 00:00 自动重置';
      } else if (runtime.message === '最近一轮已完成') {
        hint.textContent = '最近一轮已完成';
      } else if (runtime.message) {
        hint.textContent = runtime.message;
      } else {
        hint.textContent = cfg.enabled ? '就绪，可随时开始采集' : '已在配置中停用';
      }
    }

    renderTargets(d.low_stock_targets || []);
    renderConfig(cfg);
  }

  function renderTargets(targets) {
    var host = $('collectTargets');
    if (!host) { return; }
    if (!targets.length) {
      host.innerHTML = '<span class="hint collect-targets-empty">当前无低库存优先花种，按策略巡采</span>';
      return;
    }
    host.innerHTML = targets.map(function (item) {
      var code = String(item.crop_code || '');
      var icon = code
        ? '<img class="collect-target-icon" src="/api/v1/twin/crops/' +
          encodeURIComponent(code) + '/icon" width="20" height="20" alt="" loading="lazy">'
        : '';
      return '<span class="collect-target-chip" title="' + esc(item.name || code) +
        ' 还差 ' + esc(item.gap) + ' 朵">' + icon +
        '<span class="collect-target-name">' + esc(item.name || code) + '</span>' +
        '<b class="mono collect-target-num">' + esc(item.stock_qty) + '/' +
        esc(item.reserve_min_qty) + '</b></span>';
    }).join('');
  }

  function renderConfig(cfg) {
    Array.prototype.forEach.call(document.querySelectorAll('[data-collect-mode]'), function (btn) {
      var on = btn.getAttribute('data-collect-mode') === String(cfg.priority_mode || 'balanced');
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    syncCheck('collectEnabled', !!cfg.enabled);
    syncCheck('collectAllowWindow', !!cfg.allow_waiting_window);
    syncValue('collectDailyCap', cfg.daily_cap == null ? 200 : cfg.daily_cap);
    syncValue('collectMaxVisits', cfg.max_visits_per_run == null ? 15 : cfg.max_visits_per_run);
    syncValue('collectScrollSpeed', cfg.scroll_speed == null ? 600 : cfg.scroll_speed);
    syncValue('collectClickInterval', cfg.click_interval_ms == null ? 250 : cfg.click_interval_ms);
  }

  function syncCheck(id, checked) {
    var el = $(id);
    if (el && document.activeElement !== el) { el.checked = !!checked; }
  }

  function syncValue(id, value) {
    var el = $(id);
    if (el && document.activeElement !== el && String(el.value) !== String(value)) {
      el.value = String(value);
    }
  }

  function loadStatus() {
    return api('/api/v1/collect/status').then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) { return; }
      state.status = d;
      renderStatus();
    }).catch(function () { /* 网络抖动保持上次状态 */ });
  }

  function commitConfig(patch) {
    if (!patch || !Object.keys(patch).length) { return; }
    if (state.configSaving) {
      state.configPending = Object.assign({}, state.configPending || {}, patch);
      return;
    }
    state.configSaving = true;
    api('/api/v1/collect/config', { method: 'PATCH', body: patch }).then(function (r) {
      state.configSaving = false;
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        showCollectToast('保存失败：' + (d.msg || d.error || ('HTTP ' + r.status)), 'err');
        loadStatus();
      } else {
        if (state.status) { state.status.config = d.config || state.status.config; }
        showCollectToast('已自动保存');
        renderStatus();
      }
      if (state.configPending) {
        var next = state.configPending;
        state.configPending = null;
        commitConfig(next);
      }
    }).catch(function () {
      state.configSaving = false;
      showCollectToast('网络异常，配置未保存', 'err');
      if (state.configPending) {
        var next = state.configPending;
        state.configPending = null;
        commitConfig(next);
      }
    });
  }

  function intValue(id, fallback) {
    var el = $(id);
    if (!el) { return fallback; }
    var raw = String(el.value == null ? '' : el.value).trim();
    var value = parseInt(raw, 10);
    return (raw === '' || isNaN(value) || String(value) !== raw) ? NaN : value;
  }

  function bindConfigEvents() {
    var seg = $('collectModeSeg');
    if (seg) {
      seg.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-collect-mode]') : null;
        if (!btn) { return; }
        var mode = btn.getAttribute('data-collect-mode') || '';
        if (!mode) { return; }
        if (state.status && state.status.config) { state.status.config.priority_mode = mode; }
        renderConfig((state.status && state.status.config) || {});
        commitConfig({ priority_mode: mode });
      });
    }
    [['collectEnabled', 'enabled'], ['collectAllowWindow', 'allow_waiting_window']].forEach(function (pair) {
      var el = $(pair[0]);
      if (!el) { return; }
      el.addEventListener('change', function () {
        var patch = {};
        patch[pair[1]] = !!el.checked;
        commitConfig(patch);
      });
    });
    [['collectDailyCap', 'daily_cap', 1, 200],
     ['collectMaxVisits', 'max_visits_per_run', 1, 100],
     ['collectScrollSpeed', 'scroll_speed', 100, 2000],
     ['collectClickInterval', 'click_interval_ms', 50, 3000]].forEach(function (spec) {
      var el = $(spec[0]);
      if (!el) { return; }
      var checkAndSave = function () {
        var value = intValue(spec[0], NaN);
        if (isNaN(value) || value < spec[2] || value > spec[3]) {
          showCollectToast('请输入 ' + spec[2] + '~' + spec[3] + ' 的整数', 'err');
          var cfg = (state.status && state.status.config) || {};
          var fallback = { daily_cap: 200, max_visits_per_run: 15,
                           scroll_speed: 600, click_interval_ms: 250 }[spec[1]];
          el.value = String(cfg[spec[1]] == null ? fallback : cfg[spec[1]]);
          return;
        }
        var patch = {};
        patch[spec[1]] = value;
        commitConfig(patch);
      };
      el.addEventListener('change', checkAndSave);
      el.addEventListener('blur', checkAndSave);
    });
  }

  function toggleCollect() {
    if (state.startBusy) { return; }
    var runtime = (state.status && state.status.runtime) || {};
    var running = !!runtime.running || runtime.state === 'starting' || runtime.state === 'running';
    var path = running ? '/api/v1/collect/stop' : '/api/v1/collect/start';
    state.startBusy = true;
    if ($('collectToggle')) { $('collectToggle').disabled = true; }
    api(path, { method: 'POST', body: {} }).then(function (r) {
      state.startBusy = false;
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        showCollectToast('操作失败：' + (d.msg || d.error || ('HTTP ' + r.status)), 'err');
      } else {
        var msg = d.message || (d.reason ? String(d.reason) : '');
        if (d.queue && d.reason) { msg = d.message || ('本次无法开始：' + d.reason); }
        showCollectToast(msg || (running ? '已停止好友采集' : '已开始好友采集'),
          d.started === false ? 'warn' : '');
      }
      return loadStatus();
    }).catch(function () {
      state.startBusy = false;
      showCollectToast('网络异常，操作未提交', 'err');
      loadStatus();
    });
  }

  function fmtDuration(value) {
    var seconds = Number(value || 0);
    if (!isFinite(seconds) || seconds <= 0) { return '—'; }
    if (seconds < 60) { return seconds.toFixed(seconds < 10 ? 1 : 0) + ' 秒'; }
    var mins = Math.floor(seconds / 60);
    var rest = Math.round(seconds % 60);
    return mins + ' 分 ' + rest + ' 秒';
  }

  function fmtTime(value) {
    var text = String(value || '');
    var m = /T(\d{2}:\d{2}:\d{2})/.exec(text);
    if (m) { return m[1]; }
    var m2 = /(\d{2}:\d{2}:\d{2})/.exec(text);
    return m2 ? m2[1] : (text || '—');
  }

  function renderLogs() {
    var d = state.logs;
    var host = $('collectLogsBody');
    if (!host) { return; }
    if (!d || !d.ok) {
      host.innerHTML = '<p class="hint collect-logs-empty">采集流水暂时不可用，稍后自动重试</p>';
      return;
    }
    if ($('collectLogsMeta')) { $('collectLogsMeta').textContent = '共 ' + Number(d.total || 0) + ' 条'; }
    var logs = d.logs || [];
    if (!logs.length) {
      host.innerHTML = '<div class="collect-empty-state">' +
        '<span class="collect-empty-mark" aria-hidden="true">✦</span>' +
        '<p class="collect-empty-title">今日尚无采集记录</p>' +
        '<p class="hint">开始采集后，每次拜访好友的收获、耗时与状态会展示在这里。</p></div>';
    } else {
      host.innerHTML = logs.map(function (item) {
        var star = item.friend_star == null ? '' :
          '<span class="collect-star-badge mono">★ ' + esc(item.friend_star) + '</span>';
        var statusText = STATUS_TEXT[item.status] || item.status || '成功';
        var statusCls = 'collect-log-status status-' + esc(item.status || 'ok');
        return '<div class="collect-log-row" role="listitem">' +
          '<span class="collect-log-time mono">' + esc(fmtTime(item.created_at)) + '</span>' +
          '<span class="collect-log-friend"><span class="collect-log-name">' +
            esc(item.friend_name || '未命名好友') + '</span>' + star + '</span>' +
          '<span class="collect-log-count mono">' + Number(item.harvested_count || 0) + ' 朵</span>' +
          '<span class="collect-log-duration mono">' + esc(fmtDuration(item.duration_sec)) + '</span>' +
          '<span class="' + statusCls + '">' + esc(statusText) + '</span>' +
        '</div>';
      }).join('');
    }
    var pager = $('collectPager');
    var totalPages = Number(d.total_pages || 0);
    if (pager) { pager.hidden = totalPages <= 1; }
    if ($('collectPageInfo')) {
      $('collectPageInfo').textContent = Math.min(Number(d.page || 1), Math.max(1, totalPages)) +
        ' / ' + Math.max(1, totalPages);
    }
    if ($('collectPagePrev')) { $('collectPagePrev').disabled = Number(d.page || 1) <= 1; }
    if ($('collectPageNext')) {
      $('collectPageNext').disabled = Number(d.page || 1) >= Math.max(1, totalPages);
    }
  }

  function loadLogs(page) {
    if (page != null) { state.page = Math.max(1, Number(page) || 1); }
    var query = '?page=' + encodeURIComponent(String(state.page)) +
      '&page_size=' + encodeURIComponent(String(state.pageSize));
    return api('/api/v1/collect/logs' + query).then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) { return; }
      state.logs = d;
      if (d.page) { state.page = Number(d.page); }
      renderLogs();
    }).catch(function () { /* 保持上一次流水 */ });
  }

  function bindEvents() {
    if ($('collectToggle')) { $('collectToggle').addEventListener('click', toggleCollect); }
    if ($('collectPagePrev')) {
      $('collectPagePrev').addEventListener('click', function () { loadLogs(state.page - 1); });
    }
    if ($('collectPageNext')) {
      $('collectPageNext').addEventListener('click', function () { loadLogs(state.page + 1); });
    }
    bindConfigEvents();
  }

  document.addEventListener('DOMContentLoaded', function () {
    bindEvents();
    loadStatus();
    loadLogs(1);
    setInterval(function () { if (!document.hidden) { loadStatus(); } }, 5000);
    setInterval(function () { if (!document.hidden) { loadLogs(); } }, 15000);
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) { return; }
      loadStatus();
      loadLogs();
    });
  });
})();
