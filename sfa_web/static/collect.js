/* Gate 22A-fix4：好友采集独立工作台（新增资料库进度条与高级设置变量）（顶栏仅开关 / 单行 4 格 KPI / 模式区 / 流水 / 底部高级设置）。
   自动保存 + 吸顶 Toast；「开始采集」按钮已移除，Web 端开启开关即按策略在等待窗/空闲自动运行。 */
(function () {
  'use strict';

  var state = {
    status: null, logs: null, page: 1, pageSize: 24,
    saving: false, pending: null, crops: [], toastTimer: null
  };
  var STATUS_TEXT = { ok: '成功', empty: '无可采', skipped: '跳过', error: '异常' };
  var STRATEGY_LABELS = {
    high_star: '高星优先', low_stock: '库存优先', long_cycle: '高耗时优先', fast_cap: '极速满额'
  };

  function $(id) { return document.getElementById(id); }

  function escHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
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

  function showToast(text, kind) {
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
    }, 2500);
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

  function intValue(id) {
    var el = $(id);
    if (!el) { return NaN; }
    var raw = String(el.value == null ? '' : el.value).trim();
    var value = parseInt(raw, 10);
    return (raw === '' || isNaN(value) || String(value) !== raw) ? NaN : value;
  }

  function loadCrops() {
    return api('/api/v1/farm/schema').then(function (r) {
      var d = r.body || {};
      if (d.ok && Array.isArray(d.crops)) { state.crops = d.crops; }
      fillCrops();
    }).catch(function () { /* 花种加载失败不阻塞状态轮询 */ });
  }

  function fillCrops() {
    var sel = $('collectManualCrop');
    if (!sel) { return; }
    var current = String(sel.value || '');
    sel.innerHTML = '<option value="">请选择已解锁花种</option>';
    state.crops.forEach(function (c) {
      if (!c || !c.name) { return; }
      var code = String(c.crop_code || '');
      if (!code) { return; }
      var o = document.createElement('option');
      o.value = code;
      o.dataset.name = c.name;
      o.textContent = c.name + '（' + (c.minutes || 0) + ' 分钟）';
      sel.appendChild(o);
    });
    if (current) { sel.value = current; }
  }

  function statusSummary(cfg, quota) {
    var mode = String(cfg.mode_type || 'auto');
    if (mode === 'manual') {
      var targets = Array.isArray(cfg.manual_targets) ? cfg.manual_targets : [];
      return '手动模式 · ' + targets.length + ' 种目标';
    }
    var strategy = STRATEGY_LABELS[String(cfg.auto_strategy || 'high_star')] || '高星优先';
    return strategy + ' · ' + Number(quota.harvested_count || 0) + ' / ' +
      Number(quota.daily_cap || 200) + ' 朵';
  }

  function renderManual(cfg) {
    var host = $('collectManualList');
    if (!host) { return; }
    var targets = Array.isArray(cfg.manual_targets) ? cfg.manual_targets : [];
    if (!targets.length) {
      host.innerHTML = '<p class="hint collect-manual-empty" id="collectManualEmpty">' +
        '尚未添加目标，可从上方选择花种并输入目标朵数。</p>';
      return;
    }
    host.innerHTML = targets.map(function (item) {
      var code = String(item.crop_code || '');
      var name = String(item.crop_name || code);
      var icon = code
        ? '<img class="collect-manual-icon" src="/api/v1/twin/crops/' +
          encodeURIComponent(code) + '/icon" width="18" height="18" alt="" loading="lazy">'
        : '';
      return '<span class="collect-manual-item" role="listitem" data-crop-code="' + escHtml(code) + '">' +
        icon + '<span class="collect-manual-name">' + escHtml(name) + '</span>' +
        '<span class="collect-manual-target mono">目标 ' + Number(item.target_qty || 0) + ' 朵</span>' +
        '<button class="collect-manual-del" type="button" data-collect-remove="' + escHtml(code) +
        '" aria-label="删除目标 ' + escHtml(name) + '" title="删除">×</button></span>';
    }).join('');
  }

  function renderConfig(cfg, d) {
    var modeType = String(cfg.mode_type || 'auto');
    Array.prototype.forEach.call(document.querySelectorAll('[data-collect-mode-type]'), function (btn) {
      var on = btn.getAttribute('data-collect-mode-type') === modeType;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-collect-strategy]'), function (card) {
      var on = card.getAttribute('data-collect-strategy') === String(cfg.auto_strategy || 'high_star');
      card.classList.toggle('is-active', on);
      card.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    var strategies = $('collectAutoStrategies');
    if (strategies) { strategies.hidden = modeType !== 'auto'; }
    var manual = $('collectManualEditor');
    if (manual) { manual.hidden = modeType !== 'manual'; }
    renderManual(cfg);
    syncCheck('collectEnabled', !!cfg.enabled);
    syncCheck('collectPreferPure', cfg.prefer_pure_easy_theme !== false);
    syncCheck('collectAllowWindow', !!cfg.allow_waiting_window);
    syncCheck('collectRecordProfile', !!cfg.record_friend_profile);
    syncCheck('collectSharePlaza', !!cfg.share_friend_to_plaza);
    var shareInput = $('collectSharePlaza');
    if (shareInput) { shareInput.disabled = !cfg.record_friend_profile; }
    var shareRow = $('collectShareRow');
    if (shareRow) { shareRow.classList.toggle('collect-share-disabled', !cfg.record_friend_profile); }
    syncValue('collectMixedStrategy', cfg.mixed_garden_strategy || 'pct80');
    syncValue('collectProfileRefreshDays', cfg.profile_refresh_days == null ? 7 : cfg.profile_refresh_days);
    syncValue('collectProfileBuildLimit', cfg.profile_build_limit == null ? 20 : cfg.profile_build_limit);
    syncValue('collectMaxPerFriend', cfg.max_harvest_per_friend == null ? 0 : cfg.max_harvest_per_friend);
    syncValue('collectBottomBarPages', cfg.bottom_bar_max_pages == null ? 8 : cfg.bottom_bar_max_pages);
    syncValue('collectScheduleMode', cfg.schedule_mode || 'night_window');
    syncValue('collectWindowStart', cfg.window_start || '00:30');
    syncValue('collectWindowEnd', cfg.window_end || '06:00');
    syncScheduleUi(cfg, d);
    syncValue('collectDailyCap', cfg.daily_cap == null ? 200 : cfg.daily_cap);
    syncValue('collectMaxVisits', cfg.max_visits_per_run == null ? 15 : cfg.max_visits_per_run);
    syncValue('collectScrollSpeed', cfg.scroll_speed == null ? 600 : cfg.scroll_speed);
    syncValue('collectClickInterval', cfg.click_interval_ms == null ? 250 : cfg.click_interval_ms);
  }

  // Gate 22A-v3：执行时段精简配置展示（深夜模式显示起止时间；manual 隐藏时间范围）
  function syncScheduleUi(cfg, d) {
    var mode = String((cfg && cfg.schedule_mode) || 'night_window');
    var range = $('collectScheduleRange');
    if (range) { range.style.display = mode === 'night_window' ? '' : 'none'; }
    var state = $('collectScheduleState');
    if (state) {
      var inWin = d && d.in_schedule_window != null
        ? !!d.in_schedule_window : true;
      if (mode === 'manual') {
        state.textContent = '仅手动触发';
      } else if (mode === 'always') {
        state.textContent = '全天允许';
      } else {
        state.textContent = inWin ? '当前在采集时段' : '当前不在采集时段';
      }
      state.classList.toggle('is-open', mode === 'always' || (mode === 'night_window' && inWin));
    }
  }

  // Gate 22A-fix4：好友资料库建库进度条（分子=已建库人数，分母=好友列表 OCR 读到的好友总数）
  function renderProfileProgress(d) {
    var badge = $('collectProfileBadge');
    var count = $('collectProfileCount');
    var fill = $('collectProfileFill');
    var bar = $('collectProfileBar');
    if (!badge || !count || !fill || !bar) { return; }
    var roster = Math.max(0, Number(d.roster_count || 0));
    var total = Math.max(0, Number(d.total_friends_observed || 0));
    var status = String(d.profile_build_status || 'off');
    var labels = { building: '建库中', incremental_ready: '增量就绪', done: '已完成', off: '未开启' };
    badge.textContent = labels[status] || '建库中';
    var cls = 'badge collect-profile-badge';
    if (status === 'done') { cls += ' online'; }
    else if (status === 'building') { cls += ' waiting'; }
    badge.className = cls;
    count.textContent = total > 0
      ? ('资料库 ' + roster + ' / ' + total + ' 人')
      : ('资料库 ' + roster + ' 人');
    var pct = total > 0 ? Math.max(0, Math.min(100, Math.round(roster * 100 / total))) : 0;
    fill.style.width = pct + '%';
    bar.setAttribute('aria-valuenow', String(pct));
    var phase = $('collectProfilePhase');
    if (phase) {
      var phaseText = {
        building: '列表建库中（不消耗配额），完成后自动定向采集',
        incremental_ready: '增量建库中（新好友自动补全）',
        done: '建库完成，当前为定向采集',
        off: '未开启好友资料采集'
      };
      phase.textContent = phaseText[status] || phaseText.building;
    }
  }

  function renderStatus() {
    var d = state.status;
    if (!d || !d.ok) { return; }
    var cfg = d.config || {};
    var quota = d.quota || {};
    var runtime = d.runtime || {};
    var cap = Number(quota.daily_cap || cfg.daily_cap || 200);
    var used = Number(quota.harvested_count || 0);
    var visits = Number(quota.visits_count != null ? quota.visits_count : (d.today_visits || 0));
    var pct = cap > 0 ? Math.max(0, Math.min(100, Math.round(used * 100 / cap))) : 0;
    var kinds = Number(d.today_crop_kinds || 0);

    var badge = $('collectBadge');
    if (badge) {
      var label = String(d.status_label || '空闲');
      var cls = 'badge';
      // Gate 23E：满额即停联动——达到 200/200 时头部徽标显示「今日已满额」
      if (cap > 0 && used >= cap) {
        label = '今日已满额';
        cls += ' waiting';
      } else if (label === '采集中') {
        cls += ' online';
      } else if (label === '等待种植窗' || label === '今日已达上限') {
        cls += ' waiting';
      }
      badge.textContent = label;
      badge.className = cls;
    }
    if ($('collectSummary')) { $('collectSummary').textContent = statusSummary(cfg, quota); }
    if ($('collectKpiQuota')) {
      $('collectKpiQuota').textContent = used + ' / ' + cap;
      var qsrc = String(d.quota_source || (d.daily && d.daily.quota_source) || 'local');
      $('collectKpiQuota').setAttribute('data-quota-source', qsrc);
      $('collectKpiQuota').title = qsrc === 'game' ? '已按游戏内修剪次数校准' : '';
    }
    if ($('collectQuotaFill')) { $('collectQuotaFill').style.width = pct + '%'; }
    if ($('collectKpiQuotaBar')) {
      $('collectKpiQuotaBar').setAttribute('aria-valuemax', String(cap));
      $('collectKpiQuotaBar').setAttribute('aria-valuenow', String(used));
    }
    if ($('collectKpiVisits')) { $('collectKpiVisits').textContent = visits + ' 位'; }
    if ($('collectKpiHarvested')) { $('collectKpiHarvested').textContent = used + ' 朵'; }
    if ($('collectKpiKinds')) { $('collectKpiKinds').textContent = kinds + ' 种'; }
    if ($('collectKpiKindsHint')) {
      var detail = Array.isArray(d.today_crops) ? d.today_crops : [];
      $('collectKpiKindsHint').textContent = detail.map(function (item) {
        return String(item.name || '') + ' ' + Number(item.count || 0);
      }).filter(function (text) { return text.trim(); }).join(' · ');
      $('collectKpiKindsHint').title = $('collectKpiKindsHint').textContent;
    }
    renderProfileProgress(d);
    renderConfig(cfg, d);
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
    if (state.saving) {
      state.pending = Object.assign({}, state.pending || {}, patch);
      return;
    }
    state.saving = true;
    api('/api/v1/collect/config', { method: 'PATCH', body: patch }).then(function (r) {
      state.saving = false;
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        showToast('保存失败：' + (d.msg || d.error || ('HTTP ' + r.status)), 'err');
        loadStatus();
      } else {
        if (state.status) { state.status.config = d.config || state.status.config; }
        showToast('已自动保存');
        renderStatus();
      }
      if (state.pending) {
        var next = state.pending;
        state.pending = null;
        commitConfig(next);
      }
    }).catch(function () {
      state.saving = false;
      showToast('网络异常，配置未保存', 'err');
      if (state.pending) {
        var next = state.pending;
        state.pending = null;
        commitConfig(next);
      }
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
    if ($('collectLogsMeta')) {
      $('collectLogsMeta').textContent = '共 ' + ((d && d.ok) ? Number(d.total || 0) : 0) + ' 条';
    }
    if (!d || !d.ok) {
      host.innerHTML = '<p class="hint collect-logs-empty">采集流水暂时不可用，稍后自动重试</p>';
      return;
    }
    var logs = d.logs || [];
    if (!logs.length) {
      host.innerHTML = '<div class="collect-empty-state">' +
        '<span class="collect-empty-mark" aria-hidden="true">✦</span>' +
        '<p class="collect-empty-title">今日尚无采集记录</p>' +
        '<p class="hint">开启自动好友采集后，每次拜访的收获、耗时与状态会展示在这里。</p></div>';
    } else {
      host.innerHTML = logs.map(function (item) {
        // Gate 23E：资料库真实昵称优先，旧数据回退 friend_name；空值统一显示 —
        var name = String(item.nickname || item.friend_name || '').trim() || '未知好友';
        var star = item.friend_star == null ? '' :
          '<span class="collect-star-badge mono" title="好友星级">★ ' +
          escHtml(item.friend_star) + '</span>';
        var sid = String(item.star_id || '').trim();
        var planet = item.planets == null ? '—' : Number(item.planets);
        var flowers = item.total_flowers == null ? '—' : Number(item.total_flowers);
        var energy = item.energy == null ? '—' : Number(item.energy);
        var cropName = String(item.harvested_crop_name || '').trim() || '—';
        var statusText = STATUS_TEXT[item.status] || item.status || '成功';
        var statusCls = 'collect-log-status status-' + escHtml(item.status || 'ok');
        return '<div class="collect-log-row" role="listitem">' +
          '<span class="collect-log-time mono">' + escHtml(fmtTime(item.created_at)) + '</span>' +
          '<span class="collect-log-friend"><span class="collect-log-name">' +
            escHtml(name) + '</span>' + star + '</span>' +
          '<span class="collect-log-id mono" title="' + escHtml(sid || '未建档') + '">' +
            escHtml(sid || '—') + '</span>' +
          '<span class="collect-log-num mono">' + escHtml(String(planet)) + '</span>' +
          '<span class="collect-log-num mono">' + escHtml(String(flowers)) + '</span>' +
          '<span class="collect-log-num mono">' + escHtml(String(energy)) + '</span>' +
          '<span class="collect-log-crop">' + escHtml(cropName) + '</span>' +
          '<span class="collect-log-count mono">' + Number(item.harvested_count || 0) + '</span>' +
          '<span class="collect-log-state"><span class="' + statusCls + '">' +
            escHtml(statusText) + '</span>' +
            '<span class="collect-log-duration mono">' +
              escHtml(fmtDuration(item.duration_sec)) + '</span></span>' +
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

  function addManualTarget() {
    var sel = $('collectManualCrop');
    if (!sel) { return; }
    var code = String(sel.value || '');
    if (!code) {
      showToast('请先选择花种', 'err');
      return;
    }
    var opt = sel.options[sel.selectedIndex];
    var name = opt && opt.dataset ? String(opt.dataset.name || '') : '';
    var qty = intValue('collectManualQty');
    if (isNaN(qty) || qty < 1 || qty > 200) {
      showToast('目标朵数请输入 1~200 的整数', 'err');
      return;
    }
    var cfg = (state.status && state.status.config) || {};
    var targets = Array.isArray(cfg.manual_targets) ? cfg.manual_targets.slice() : [];
    for (var i = 0; i < targets.length; i++) {
      if (String(targets[i].crop_code) === code) {
        showToast('该花种已在目标清单中', 'err');
        return;
      }
    }
    if (targets.length >= 15) {
      showToast('手动目标清单最多 15 项', 'err');
      return;
    }
    targets.push({ crop_code: code, crop_name: name || code, target_qty: qty });
    cfg.manual_targets = targets;
    if (state.status) { state.status.config = cfg; }
    renderStatus();
    commitConfig({ manual_targets: targets });
  }

  function bindEvents() {
    var seg = $('collectModeTypeSeg');
    if (seg) {
      seg.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-collect-mode-type]') : null;
        if (!btn) { return; }
        var mode = btn.getAttribute('data-collect-mode-type') || '';
        if (!mode) { return; }
        if (state.status && state.status.config) { state.status.config.mode_type = mode; }
        renderStatus();
        commitConfig({ mode_type: mode });
      });
    }
    var strategies = $('collectAutoStrategies');
    if (strategies) {
      strategies.addEventListener('click', function (ev) {
        var card = ev.target && ev.target.closest ? ev.target.closest('[data-collect-strategy]') : null;
        if (!card) { return; }
        var strategy = card.getAttribute('data-collect-strategy') || '';
        if (!strategy) { return; }
        if (state.status && state.status.config) { state.status.config.auto_strategy = strategy; }
        renderStatus();
        commitConfig({ auto_strategy: strategy });
      });
    }
    if ($('collectManualAdd')) { $('collectManualAdd').addEventListener('click', addManualTarget); }
    if ($('collectManualList')) {
      $('collectManualList').addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-collect-remove]') : null;
        if (!btn) { return; }
        var code = btn.getAttribute('data-collect-remove') || '';
        var cfg = (state.status && state.status.config) || {};
        var targets = (Array.isArray(cfg.manual_targets) ? cfg.manual_targets : []).filter(function (item) {
          return String(item.crop_code) !== code;
        });
        cfg.manual_targets = targets;
        if (state.status) { state.status.config = cfg; }
        renderStatus();
        commitConfig({ manual_targets: targets });
      });
    }
    [['collectEnabled', 'enabled'], ['collectPreferPure', 'prefer_pure_easy_theme'],
     ['collectAllowWindow', 'allow_waiting_window'],
     ['collectRecordProfile', 'record_friend_profile'], ['collectSharePlaza', 'share_friend_to_plaza']
    ].forEach(function (pair) {
      var el = $(pair[0]);
      if (!el) { return; }
      el.addEventListener('change', function () {
        var patch = {};
        patch[pair[1]] = !!el.checked;
        if (pair[1] === 'record_friend_profile' && !el.checked) {
          patch.share_friend_to_plaza = false;
          var cfg = (state.status && state.status.config) || {};
          cfg.share_friend_to_plaza = false;
          if (state.status) { state.status.config = cfg; }
          renderStatus();
        }
        commitConfig(patch);
      });
    });
    var scheduleMode = $('collectScheduleMode');
    if (scheduleMode) {
      scheduleMode.addEventListener('change', function () {
        var value = String(scheduleMode.value || 'night_window');
        var cfg = (state.status && state.status.config) || {};
        cfg.schedule_mode = value;
        if (state.status) { state.status.config = cfg; }
        syncScheduleUi(cfg, state.status);
        commitConfig({ schedule_mode: value });
      });
    }
    [['collectWindowStart', 'window_start'], ['collectWindowEnd', 'window_end']].forEach(function (pair) {
      var el = $(pair[0]);
      if (!el) { return; }
      el.addEventListener('change', function () {
        var value = String(el.value || '').trim();
        if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(value)) {
          var cfg = (state.status && state.status.config) || {};
          el.value = cfg[pair[1]] || (pair[1] === 'window_start' ? '00:30' : '06:00');
          showToast('时间格式必须为 HH:MM（如 00:30）');
          return;
        }
        var payload = {};
        payload[pair[1]] = value;
        commitConfig(payload);
      });
    });
    var mixed = $('collectMixedStrategy');
    if (mixed) {
      mixed.addEventListener('change', function () {
        var value = String(mixed.value || 'pct80');
        var cfg = (state.status && state.status.config) || {};
        cfg.mixed_garden_strategy = value;
        if (state.status) { state.status.config = cfg; }
        commitConfig({ mixed_garden_strategy: value });
      });
    }
    [['collectDailyCap', 'daily_cap', 1, 200, 200],
     ['collectMaxVisits', 'max_visits_per_run', 1, 100, 15],
     ['collectScrollSpeed', 'scroll_speed', 100, 2000, 600],
     ['collectClickInterval', 'click_interval_ms', 50, 3000, 250],
     ['collectProfileRefreshDays', 'profile_refresh_days', 1, 90, 7],
     ['collectProfileBuildLimit', 'profile_build_limit', 5, 100, 20],
     ['collectMaxPerFriend', 'max_harvest_per_friend', 0, 200, 0],
     ['collectBottomBarPages', 'bottom_bar_max_pages', 1, 30, 8]
    ].forEach(function (spec) {
      var el = $(spec[0]);
      if (!el) { return; }
      var checkAndSave = function () {
        var value = intValue(spec[0]);
        if (isNaN(value) || value < spec[2] || value > spec[3]) {
          showToast('请输入 ' + spec[2] + '~' + spec[3] + ' 的整数', 'err');
          var cfg = (state.status && state.status.config) || {};
          el.value = String(cfg[spec[1]] == null ? spec[4] : cfg[spec[1]]);
          return;
        }
        var patch = {};
        patch[spec[1]] = value;
        commitConfig(patch);
      };
      el.addEventListener('change', checkAndSave);
      el.addEventListener('blur', checkAndSave);
    });
    if ($('collectPagePrev')) {
      $('collectPagePrev').addEventListener('click', function () { loadLogs(state.page - 1); });
    }
    if ($('collectPageNext')) {
      $('collectPageNext').addEventListener('click', function () { loadLogs(state.page + 1); });
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    bindEvents();
    loadCrops();
    loadStatus();
    loadLogs(1);
    setInterval(function () {
      if (!document.hidden) { loadStatus(); }
    }, 5000);
    setInterval(function () {
      if (!document.hidden) { loadLogs(); }
    }, 15000);
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) { return; }
      loadStatus();
      loadLogs();
    });
  });
})();
