/* 自动种植控制台：对接 main 分支真实配置与动作。
 * Gate 8B / 8C：
 *   - 页面不再承载「最近日志」（日志统一在「运行日志」页查看）；
 *   - 开始按钮默认关闭态，只有隧道在线时才允许手动开启（离线禁用并轻提示）；
 *   - 12 项参数与 App 端经 SSE + LWW 双向实时同步；
 *   - 顶部控制卡只保留单行动态条：轮询 /api/v1/metrics 绑定 current_action 与
 *     task.status / task.running，彻底修复一直卡在「正在读取服务端状态…」的问题。
 */
(function () {
  'use strict';

  var MODULE = 'farm';
  var revision = 0;
  var clientId = (function () {
    try {
      if (window.crypto && window.crypto.getRandomValues) {
        var buf = new Uint8Array(8);
        window.crypto.getRandomValues(buf);
        var hex = '';
        for (var i = 0; i < buf.length; i++) {
          hex += ('0' + buf[i].toString(16)).slice(-2);
        }
        return 'web-' + hex;
      }
    } catch (e) { /* 隐私模式降级 */ }
    return 'web-' + Date.now().toString(36) + '-' + Math.floor(Math.random() * 1e9).toString(36);
  })();
  var crops = [];
  var cropMinutes = {};
  var sse = null;
  var running = false;
  var tunnelOnline = false;
  var tunnelKnown = false;
  var lastMetrics = null;
  var toastUntil = 0;
  var TASK_STATUS = {
    idle: '未运行', starting: '启动中', running: '运行中',
    stopping: '停止中', stopped: '已停止', failed: '已失败'
  };

  function $(id) { return document.getElementById(id); }

  function api(path, opt) {
    opt = opt || {};
    return fetch(path, {
      method: opt.method || 'GET',
      headers: Object.assign({ 'Content-Type': 'application/json' }, opt.headers || {}),
      body: opt.body ? JSON.stringify(opt.body) : undefined,
      credentials: 'same-origin',
      // Gate 19B：样本字典新增/修改作物后，切回自动种植页必须立刻看到最新列表
      cache: 'no-store'
    }).then(function (r) {
      return r.json().then(function (b) { return { status: r.status, body: b }; });
    });
  }

  function toast(text, kind) {
    var el = $('live');
    if (!el) { return; }
    el.textContent = text;
    el.className = 'live farm-status-bar' + (kind ? ' ' + kind : '');
    // 短暂展示操作反馈，4 秒后由实时轮询接管动态条
    toastUntil = Date.now() + 4000;
  }

  /* Gate 21L：全局吸顶自动保存反馈条（position: sticky 始终可见，约 2 秒淡出） */
  var farmToastTimer = null;
  function showFarmToast(text, kind) {
    var el = $('farmToast');
    if (!el) { toast(text, kind); return; }
    var label = $('farmToastText') || el;
    label.textContent = String(text || '');
    el.className = 'farm-toast' + (kind ? ' ' + kind : '');
    el.hidden = false;
    // 强制重排确保每次触发都能重新播放淡入动画
    void el.offsetWidth;
    el.classList.add('show');
    if (farmToastTimer) { clearTimeout(farmToastTimer); }
    farmToastTimer = setTimeout(function () {
      farmToastTimer = null;
      el.classList.remove('show');
      setTimeout(function () {
        if (!el.classList.contains('show')) { el.hidden = true; }
      }, 260);
    }, 2000);
  }

  /* ---------------------------------------------------------------- 作物下拉（Gate 19B）
     循环作物列表 100% 来自样本字典（内置预设 + 管理员上传并生效的全局作物），
     不再有「自定义作物」选项；选中任一作物即联动该样本配置的成熟时间。 */
  function fillCrops(list) {
    crops = list || [];
    var sel = $('f-crop');
    if (!sel) { return; }
    var current = String(sel.value || '');
    sel.innerHTML = '<option value="">请选择作物</option>';
    crops.forEach(function (c) {
      var o = document.createElement('option');
      o.value = c.name;
      // Gate 18D-Hotfix 兼容：样本字典新增作物标「样本字典」；括号内显示成熟分钟
      o.textContent = c.name + '（' + c.minutes + ' 分钟' + (c.extra ? ' · 样本字典' : '') + '）';
      o.dataset.minutes = c.minutes;
      if (c.extra) { o.dataset.extra = '1'; }
      if (c.source) { o.dataset.source = c.source; }
      sel.appendChild(o);
    });
    var found = false;
    for (var i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === current) { found = true; break; }
    }
    if (found) { sel.value = current; }
    fillCollectCrops();
  }

  /* Gate 19B：「实际循环作物」唯一算法 —— 统一由 crop 承载，不再有隐藏的 custom_name。 */
  function effectiveCropName(v) {
    if (!v) { return ''; }
    return String(v.crop || '').trim();
  }

  function minutesFor(name) {
    if (!name) { return 0; }
    if (cropMinutes && Object.prototype.hasOwnProperty.call(cropMinutes, name)) {
      return parseInt(cropMinutes[name], 10) || 0;
    }
    for (var i = 0; i < crops.length; i++) {
      if (crops[i].name === name) { return parseInt(crops[i].minutes, 10) || 0; }
    }
    return 0;
  }

  function onCropChange() {
    var sel = $('f-crop');
    var opt = sel.options[sel.selectedIndex];
    if (!opt || !opt.value) { return; }
    // 切换循环作物自动回填该作物在样本字典中配置的成熟分钟（绝不留 0）
    var def = minutesFor(opt.value);
    if (def > 0) {
      $('f-minutes').value = def;
    }
    save();
    ensureSingleCropMode();
    renderStrategySummary();
  }

  /* ---------------------------------------------------------------- 表单读写 */
  function fillForm(v) {
    var minutes = parseInt(v.minutes, 10) || 0;
    if (minutes <= 0 && v.crop) {
      minutes = minutesFor(v.crop);
    }
    var cropSel = $('f-crop');
    if (cropSel) {
      var wanted = String(v.crop || '');
      cropSel.value = wanted;
      if (wanted && cropSel.value !== wanted) {
        // 历史存量作物已不在样本字典：仍显式回显，避免一次保存就被清空
        var legacy = document.createElement('option');
        legacy.value = wanted;
        legacy.textContent = wanted + '（样本字典未登记，请在「样本与识别」维护）';
        legacy.dataset.minutes = minutes > 0 ? minutes : '';
        cropSel.appendChild(legacy);
        cropSel.value = wanted;
      }
    }
    $('f-minutes').value = minutes > 0 ? minutes : '';
    $('f-interval').value = v.click_interval_ms || 600;
    $('f-scroll').value = v.seedbar_scroll_speed || 600;
    $('f-order-scroll').value = v.order_scroll_speed || 500;
    $('f-order-interval').value = v.order_interval_ms || 600;
    $('o-order-auto').checked = v.order_auto_submit !== false;
    $('o-device-batch').checked = v.device_batch !== false;
    $('o-auto-open').checked = v.auto_open !== false;
    $('o-auto-recover').checked = v.auto_recover !== false;
    $('o-close-star').checked = !!v.close_star_after_planting;
    $('o-slow-mode').checked = !!v.slow_mode;
    if ($('o-grid-beta')) { $('o-grid-beta').checked = v.grid_model_beta !== false; }
    if ($('o-cloud-vlm')) { $('o-cloud-vlm').checked = v.cloud_vlm_assist !== false; }
    applyVlmGate(vlmReady);
    setRunning(!!v.running);
  }

  function readForm() {
    var chosen = $('f-crop') ? ($('f-crop').value || '') : '';
    return {
      crop: chosen,
      // Gate 19B：作物名统一由 crop 承载，custom_name 恒为空串（彻底移除隐藏字段劫持）
      custom_name: '',
      minutes: num('f-minutes', 0),
      click_interval_ms: num('f-interval', 600),
      seedbar_scroll_speed: num('f-scroll', 600),
      order_scroll_speed: num('f-order-scroll', 500),
      order_interval_ms: num('f-order-interval', 600),
      order_auto_submit: $('o-order-auto').checked,
      device_batch: $('o-device-batch').checked,
      auto_open: $('o-auto-open').checked,
      auto_recover: $('o-auto-recover').checked,
      close_star_after_planting: $('o-close-star').checked,
      slow_mode: $('o-slow-mode').checked,
      grid_model_beta: !!($('o-grid-beta') && $('o-grid-beta').checked),
      cloud_vlm_assist: !!($('o-cloud-vlm') && $('o-cloud-vlm').checked)
    };
  }

  function num(id, fallback) {
    var v = parseInt($(id).value, 10);
    return isNaN(v) ? fallback : v;
  }

  /* ---------------------------------------------------------------- 开关、门控与实时动态条 */
  function applyGate() {
    var btn = $('btn-toggle');
    if (!btn) { return; }
    // 运行中始终可停止；未运行时必须隧道在线才允许开启
    var canClick = running || tunnelOnline;
    btn.disabled = !canClick;
    btn.title = canClick ? '' : '隧道离线，请先在「服务状态」页确认在线';
  }

  function setRunning(value, fromPoll) {
    running = !!value;
    var btn = $('btn-toggle');
    if (btn) {
      // Gate 21J：开始种植恒为 Apple 蓝主按钮；仅任务真实运行中切换为红色停止种植
      btn.textContent = running ? '停止种植' : '开始种植';
      btn.className = running ? 'btn danger farm-stop' : 'btn primary';
      btn.dataset.running = running ? '1' : '0';
    }
    paintTaskBadge(fromPoll ? lastMetrics : null);
    applyGate();
    if (!fromPoll) { paintLive(lastMetrics); }
  }

  /* Gate 12A：「等待时关闭星空」反向条件显隐 —— 打开开关隐藏提醒条，关闭（取消勾选）时才显示 */
  function paintCloseStarHint() {
    var hint = $('close-star-lock-hint');
    var box = $('o-close-star');
    if (!hint || !box) { return; }
    hint.hidden = !!box.checked;
  }

  /* Gate 12A：云端视觉模型辅助定位按配置联动 —— 管理员未配置时置灰禁用并提示 */
  var vlmReady = false;
  function applyVlmGate(ready) {
    vlmReady = !!ready;
    var row = $('cloud-vlm-row');
    var box = $('o-cloud-vlm');
    var hint = $('cloud-vlm-hint');
    if (hint) { hint.hidden = vlmReady; }
    if (box) {
      box.disabled = !vlmReady;
      if (!vlmReady) { box.checked = false; }
    }
    if (row) {
      row.classList.toggle('disabled', !vlmReady);
      row.setAttribute('data-vlm-disabled', vlmReady ? '0' : '1');
    }
  }

  /* Gate 10G：运行状态徽标与倒计时状态保持一致 —— 期望运行但隧道离线/等待恢复时显示「等待恢复」，
     不再出现「未运行」却同时在倒计时唤醒的矛盾。 */
  function paintTaskBadge(metrics) {
    var badge = $('task-badge');
    if (!badge) { return; }
    var d = metrics || lastMetrics || {};
    var waiting = !!d.resume_waiting;
    var waking = !!(d.wake_at && Number(d.wake_at) > 0 && (running || d.desired_running));
    if (waiting) {
      badge.textContent = '等待隧道恢复';
      badge.className = 'badge waiting';
    } else if (running) {
      badge.textContent = waking ? '运行中 · 等待唤醒' : '运行中';
      badge.className = 'badge online';
    } else if (d.desired_running) {
      badge.textContent = '等待恢复';
      badge.className = 'badge waiting';
    } else {
      badge.textContent = '未运行';
      badge.className = 'badge waiting';
    }
  }

  /* Gate 12B：订单状态胶囊 —— 仅在运行中且有真实订单数据（含「订单总数」）时展示精简胶囊，
     无数据时隐藏，不再出现空态占位胶囊。 */
  function paintOrderState(metrics) {
    var badge = $('order-state');
    if (!badge) { return; }
    var d = metrics || lastMetrics || {};
    var task = d.task || {};
    var raw = String(task.order_state || '');
    var isRunning = running || task.running === true || task.status === 'running';
    if (!isRunning || raw.indexOf('订单总数') < 0) {
      badge.hidden = true;
      badge.textContent = '';
      return;
    }
    var compact = raw.split(' · ').slice(0, 2).join(' · ');
    badge.hidden = false;
    badge.textContent = compact;
    badge.className = 'badge online';
  }

  /* ---------------------------------------------------------------- Gate 21B：花园订单槽位孪生卡片 */
  var orderTwinState = { data: null, offset: 0, failed: false };
  function escHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function pad2(value) {
    var number = Math.max(0, Math.floor(Number(value) || 0));
    return (number < 10 ? '0' : '') + number;
  }
  function fmtOrderSeconds(seconds) {
    var total = Math.max(0, Math.floor(Number(seconds) || 0));
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var rest = total % 60;
    return pad2(hours) + ':' + pad2(minutes) + ':' + pad2(rest);
  }
  function fmtOrderClock(epoch) {
    if (!epoch) { return '—'; }
    var date = new Date(Number(epoch) * 1000);
    return pad2(date.getHours()) + ':' + pad2(date.getMinutes()) + ':' + pad2(date.getSeconds());
  }
  function orderTwinNow() {
    return Math.floor(Date.now() / 1000) + (orderTwinState.offset || 0);
  }
  function orderSlotView(slot, now) {
    var status = String(slot && slot.status || 'unknown');
    if (status === 'refreshing') {
      var remaining = slot.ready_at ? Number(slot.ready_at) - now : Number(slot.remaining_seconds || 0);
      return { key: 'refreshing', pill: fmtOrderSeconds(remaining), timer: fmtOrderSeconds(remaining), sub: '刷新冷却中' };
    }
    if (status === 'ready') {
      return { key: 'ready', pill: '可提交', timer: '可提交', sub: '等待提交订单' };
    }
    if (status === 'pending_crop') {
      var wait = slot.ready_at ? Math.max(0, Number(slot.ready_at) - now) : Number(slot.remaining_seconds || 0);
      return { key: 'pending_crop', pill: '等待作物', timer: fmtOrderSeconds(wait), sub: '等待作物成熟' };
    }
    if (status === 'locked') {
      return { key: 'locked', pill: '未解锁', timer: '未解锁', sub: '解锁后开启' };
    }
    return { key: 'unknown', pill: '待同步', timer: '待同步', sub: '等待下次巡检同步' };
  }
  function renderOrderTwin() {
    var host = $('orderTwinSlots');
    if (!host) { return; }
    var d = orderTwinState.data;
    var summary = $('orderTwinSummary');
    if (!d) {
      if (summary && orderTwinState.failed) {
        summary.textContent = '订单槽位台账暂时不可用，稍后自动重试';
      }
      return;
    }
    var expected = Number(d.expected_slots || 0);
    var now = orderTwinNow();
    var slots = d.slots || [];
    var readyCount = 0;
    var pendingCount = 0;
    var refreshingCount = 0;
    var html = slots.map(function (slot) {
      var view = orderSlotView(slot, now);
      if (view.key === 'ready') { readyCount += 1; }
      else if (view.key === 'pending_crop') { pendingCount += 1; }
      else if (view.key === 'refreshing') { refreshingCount += 1; }
      var barWidth = view.key === 'ready' ? 100 : (view.key === 'refreshing' ? 60 :
        (view.key === 'pending_crop' ? 30 : 0));
      return '<div class="order-slot-tile status-' + view.key + '" role="listitem" data-order-slot="' +
        escHtml(slot.slot_no) + '">' +
        '<div class="order-slot-head">' +
          '<span class="order-slot-label">槽位 ' + escHtml(slot.slot_no) + '</span>' +
          '<span class="order-slot-dot" aria-hidden="true"></span>' +
        '</div>' +
        '<span class="order-slot-pill status-' + view.key + '"><b class="mono order-slot-value">' +
          escHtml(view.timer) + '</b></span>' +
        '<span class="order-slot-sub">' + escHtml(view.sub) + '</span>' +
        '<span class="order-slot-bar" aria-hidden="true"><i class="order-slot-bar-fill" style="width:' +
          barWidth + '%"></i></span>' +
      '</div>';
    }).join('');
    if (!slots.length) {
      html = '<div class="order-twin-empty hint">暂无已解锁订单槽位（解锁 2 种花开启第 1 槽）</div>';
    }
    host.innerHTML = html;
    if (summary) {
      // Gate 21J：顶栏紧凑摘要（N 槽位 · 下次 HH:MM:SS / 可提交 / 等待作物）
      var parts = [];
      if (expected > 0) { parts.push(expected + ' 槽位'); }
      if (readyCount) { parts.push('可提交 ' + readyCount); }
      else if (refreshingCount) { parts.push('刷新中 ' + refreshingCount); }
      if (pendingCount) { parts.push('等待作物 ' + pendingCount); }
      if (d.next_wake_at) {
        var wait = Math.max(0, Number(d.next_wake_at) - now);
        parts.push(wait <= 0 ? '即将唤醒' : ('下次 ' + fmtOrderClock(d.next_wake_at)));
      } else if (expected <= 0) {
        parts.push('暂无订单槽位');
      }
      summary.textContent = parts.join(' · ');
    }
  }
  function pollOrderTwin() {
    api('/api/v1/twin/orders').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        orderTwinState.failed = true;
        renderOrderTwin();
        return;
      }
      orderTwinState.failed = false;
      orderTwinState.data = d;
      var serverNow = Number(d.server_now || 0);
      if (serverNow > 0) {
        orderTwinState.offset = serverNow - Math.floor(Date.now() / 1000);
      }
      renderOrderTwin();
    }).catch(function () {
      orderTwinState.failed = true;
      renderOrderTwin();
    });
  }

  /* ---------------------------------------------------------------- Gate 21C：24 格花园数字孪生面板 */
  var plotTwinState = { data: null, offset: 0, failed: false };
  function plotTwinNow() {
    return Math.floor(Date.now() / 1000) + (plotTwinState.offset || 0);
  }
  function plotProgressPct(plot, now, remaining) {
    var planted = Number(plot && plot.planted_at || 0);
    var mature = Number(plot && plot.mature_at || 0);
    var grow = Number(plot && plot.grow_minutes || 0);
    var pct = 0;
    if (planted > 0 && mature > planted) {
      pct = ((now - planted) / (mature - planted)) * 100;
    } else if (grow > 0) {
      var total = grow * 60;
      pct = ((total - Number(remaining || 0)) / total) * 100;
    }
    if (!isFinite(pct)) { return 0; }
    return Math.max(4, Math.min(100, Math.round(pct)));
  }
  function plotTwinView(plot, now) {
    var unlocked = plot && plot.is_unlocked !== false;
    var raw = String(plot && plot.state || 'unknown');
    if (!unlocked || raw === 'locked') {
      return { key: 'locked', label: '未解锁', pill: '未解锁', progress: 0 };
    }
    var cropLabel = String((plot && (plot.crop_name || plot.crop_code)) || '作物');
    if (raw === 'empty') {
      return { key: 'empty', label: '空地', pill: '空地', progress: 0 };
    }
    if (raw === 'mature') {
      return { key: 'ready', label: cropLabel, pill: '可收获', progress: 100 };
    }
    if (raw === 'growing') {
      var matureAt = Number((plot && plot.mature_at) || 0);
      var remaining = matureAt > 0 ? Math.max(0, matureAt - now)
        : Number((plot && plot.remaining_seconds) || 0);
      if ((plot && plot.is_due) || remaining <= 0) {
        return { key: 'ready', label: cropLabel, pill: '可收获', progress: 100 };
      }
      var seconds = Math.max(0, Math.floor(remaining));
      return { key: 'growing', label: cropLabel, pill: fmtOrderSeconds(seconds),
        remaining: seconds, progress: plotProgressPct(plot, now, seconds) };
    }
    return { key: 'unknown', label: cropLabel, pill: '待同步', progress: 0 };
  }
  function renderPlotTwin() {
    var host = $('plotTwinGrid');
    if (!host) { return; }
    var d = plotTwinState.data;
    var badge = $('plotTwinBadge');
    var dots = $('plotTwinDots');
    if (!d) {
      if (badge) { badge.textContent = plotTwinState.failed ? '读取失败' : '读取中…'; }
      if (dots) { dots.textContent = ''; dots.className = 'plot-twin-dots'; }
      return;
    }
    var plots = d.plots || [];
    var now = plotTwinNow();
    var counts = { unlocked: 0, locked: 0, growing: 0, ready: 0, empty: 0, unknown: 0 };
    var nextMatureAt = 0;
    var html = plots.map(function (plot) {
      var view = plotTwinView(plot, now);
      var unlocked = plot && plot.is_unlocked !== false && view.key !== 'locked';
      if (unlocked) { counts.unlocked += 1; } else { counts.locked += 1; }
      if (view.key === 'growing') {
        counts.growing += 1;
        var mature = Number(plot.mature_at || 0);
        if (mature > 0 && (!nextMatureAt || mature < nextMatureAt)) { nextMatureAt = mature; }
      } else if (view.key === 'ready') {
        counts.ready += 1;
      } else if (view.key === 'empty') {
        counts.empty += 1;
      } else if (view.key === 'unknown') {
        counts.unknown += 1;
      }
      var title = view.key === 'locked' ? '未解锁地块' :
        (String(plot.crop_name || '') + (plot.crop_code ? '（' + plot.crop_code + '）' : ''));
      var code = String(plot.crop_code || '').toUpperCase();
      var iconHtml = (code && view.key !== 'locked' && view.key !== 'empty')
        ? '<img class="plot-tile-icon" src="/api/v1/twin/crops/' + encodeURIComponent(code) +
          '/icon" width="18" height="18" alt="" loading="lazy">'
        : '';
      return '<div class="plot-tile state-' + view.key + '" role="listitem" data-plot-no="' +
        escHtml(plot.plot_no) + '" data-state="' + view.key + '" data-crop-code="' + escHtml(code) +
        '" title="' + escHtml(title) + '">' +
        '<div class="plot-tile-head"><span class="plot-tile-no mono">' + escHtml(plot.plot_no) +
        '</span>' + iconHtml + '<span class="plot-tile-crop">' + escHtml(view.label) + '</span></div>' +
        '<span class="plot-tile-pill">' + escHtml(view.pill) + '</span>' +
        '<span class="plot-tile-bar" aria-hidden="true"><i class="plot-tile-bar-fill" style="width:' +
          Number(view.progress || 0) + '%"></i></span>' +
      '</div>';
    }).join('');
    if (!plots.length) {
      html = '<div class="plot-twin-empty hint">暂无地块台账数据</div>';
    }
    host.innerHTML = html;
    if (badge) { badge.textContent = counts.unlocked + '/' + (plots.length || 24) + ' 已解锁'; }
    if (dots) {
      if (counts.ready > 0) {
        dots.textContent = '● ' + counts.ready + ' 可收获';
        dots.className = 'plot-twin-dots is-ready';
      } else if (counts.growing > 0) {
        dots.textContent = '● ' + counts.growing + ' 生长中';
        dots.className = 'plot-twin-dots is-growing';
      } else {
        dots.textContent = '';
        dots.className = 'plot-twin-dots';
      }
    }
  }
  function pollPlotTwin() {
    api('/api/v1/twin/plots').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        plotTwinState.failed = true;
        renderPlotTwin();
        return;
      }
      plotTwinState.failed = false;
      plotTwinState.data = d;
      var serverNow = Number(d.server_now || 0);
      if (serverNow > 0) {
        plotTwinState.offset = serverNow - Math.floor(Date.now() / 1000);
      }
      renderPlotTwin();
    }).catch(function () {
      plotTwinState.failed = true;
      renderPlotTwin();
    });
  }
  /* Gate 21N：手动标记地块待同步（不唤醒手机，下轮进园自动逐格核对最新状态） */
  function markPlotSync() {
    var btn = $('plotTwinSyncBtn');
    if (btn && btn.disabled) { return; }
    if (btn) { btn.disabled = true; }
    api('/api/v1/twin/plots/mark_sync', { method: 'POST' }).then(function (r) {
      var d = r.body || {};
      if (d.ok) {
        showFarmToast('已标记地块对账，下次进园将自动核对最新状态');
        pollPlotTwin();
      } else {
        showFarmToast(d.msg || '标记地块对账失败，请稍后重试', 'warn');
      }
    }).catch(function () {
      showFarmToast('标记地块对账失败，请检查网络后重试', 'warn');
    }).then(function () {
      if (btn) { btn.disabled = false; }
    });
  }

  /* ---------------------------------------------------------------- Gate 21F：游戏个人资料卡（每日首次进园自动采集） */
  var profileState = { data: null, failed: false, refreshing: false };
  function fmtProfileNumber(value) {
    if (value === null || value === undefined || value === '') { return '—'; }
    var n = Number(value);
    if (!isFinite(n)) { return '—'; }
    return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }
  function renderGameProfile() {
    var body = $('gameProfileBody');
    var badge = $('gameProfileBadge');
    if (!body) { return; }
    var d = profileState.data;
    var shareBox = $('profileSharePlaza');
    if (shareBox && document.activeElement !== shareBox) {
      shareBox.checked = !!(d && d.share_to_plaza);
    }
    if (!d) {
      if (badge) { badge.textContent = profileState.failed ? '读取失败' : '待首次采集'; }
      body.innerHTML = '<p class="hint profile-empty">' +
        (profileState.failed ? '个人资料暂时不可用，稍后自动重试；启动种植后将自动同步。'
          : '启动种植后将自动同步游戏资料。') + '</p>';
      return;
    }
    if (badge) {
      // Gate 21M：徽标精确展示最近同步时间（MM-DD HH:MM 或 YYYY-MM-DD HH:MM）
      badge.textContent = d.sync_label
        ? ('最近同步 ' + d.sync_label)
        : (d.status_label || '待首次采集');
      badge.title = d.sync_label ? ('最近同步 ' + d.sync_label) : '';
      badge.className = 'badge' + (d.sync_label ? ' online' : ' waiting');
    }
    if (!d.has_data) {
      body.innerHTML = '<div class="profile-empty-state">' +
        '<span class="profile-empty-mark" aria-hidden="true">✦</span>' +
        '<p class="profile-empty-title">尚未同步游戏资料</p>' +
        '<p class="hint profile-empty">启动种植后将自动同步游戏资料：每 4 小时顺路同步昵称、星空专属 ID、积分与勋章数据。</p>' +
      '</div>';
      return;
    }
    var nick = String(d.game_nickname || '未识别昵称');
    var card = $('gameProfileCard');
    var avatarSeed = card ? String(card.getAttribute('data-avatar-seed') || '') : '';
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(avatarSeed)) { avatarSeed = 'guest'; }
    var avatarHtml = '<span class="profile-avatar" aria-hidden="true">' +
      '<img class="chat-avatar chat-avatar-img profile-avatar-img" src="/api/v1/avatar/' +
      encodeURIComponent(avatarSeed) + '.svg" alt=""></span>';
    var starId = String(d.star_id || '');
    var badgeText = String(d.active_badge || '');
    var metrics = [
      ['星球', fmtProfileNumber(d.planets_count), '颗'],
      ['花朵', fmtProfileNumber(d.total_flowers), '朵'],
      ['徽章', fmtProfileNumber(d.badges_count), '枚'],
      ['能量', fmtProfileNumber(d.total_energy), '']
    ].map(function (item) {
      return '<div class="profile-metric"><span class="profile-metric-label">' + item[0] +
        '</span><b class="profile-metric-value mono">' + item[1] +
        (item[2] ? '<span class="profile-metric-unit">' + item[2] + '</span>' : '') +
      '</b></div>';
    }).join('');
    // Gate 21J：轻量元信息行（积分 · 探索天数 · 称号），无边框胶囊
    var meta = [
      '<span class="profile-meta-item">积分 <b class="mono">' + fmtProfileNumber(d.points) + '</b></span>',
      '<span class="profile-meta-item">已探索 <b class="mono">' +
        (d.explored_days === null || d.explored_days === undefined ? '—' : d.explored_days) +
        '</b> 天</span>'
    ];
    if (badgeText) {
      meta.push('<span class="profile-meta-item profile-meta-badge"><b>' + escHtml(badgeText) + '</b></span>');
    }
    body.innerHTML =
      '<div class="profile-band">' +
        '<div class="profile-id-col">' +
          '<div class="profile-identity">' +
            avatarHtml +
            '<span class="profile-id-block">' +
              '<span class="profile-nick">' + escHtml(nick) + '</span>' +
              '<span class="profile-id-row"><span class="profile-id-label">星空专属 ID</span>' +
                '<code class="profile-id mono">' + escHtml(starId || '—') + '</code>' +
                '<button type="button" class="profile-copy" data-copy-star-id title="复制星空专属 ID" aria-label="复制星空专属 ID">' +
                  '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="5" y="5" width="8" height="8" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M3.5 10.5V4.2c0-.7.5-1.2 1.2-1.2h6.1" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>' +
                '</button>' +
              '</span>' +
            '</span>' +
          '</div>' +
          '<div class="profile-meta-line">' + meta.join('') + '</div>' +
        '</div>' +
        '<div class="profile-metrics">' + metrics + '</div>' +
      '</div>';
  }
  function loadGameProfile() {
    return api('/api/v1/twin/profile').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        profileState.failed = true;
        renderGameProfile();
        return;
      }
      profileState.failed = false;
      profileState.data = d;
      renderGameProfile();
    }).catch(function () {
      profileState.failed = true;
      renderGameProfile();
    });
  }
  function fallbackCopyStarId(value, done) {
    try {
      var box = document.createElement('textarea');
      box.value = value;
      box.setAttribute('readonly', '');
      box.style.position = 'fixed';
      box.style.left = '-9999px';
      document.body.appendChild(box);
      box.select();
      document.execCommand('copy');
      document.body.removeChild(box);
      done();
    } catch (e) {
      toast('复制失败，请手动长按复制 ID', 'err');
    }
  }
  function copyStarId() {
    var d = profileState.data || {};
    var value = String(d.star_id || '');
    if (!value) { return; }
    var done = function () { toast('已复制星空专属 ID：' + value, 'ok'); };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(value).then(done).catch(function () {
          fallbackCopyStarId(value, done);
        });
        return;
      }
    } catch (e) { /* 忽略降级 */ }
    fallbackCopyStarId(value, done);
  }
  function saveProfileShare(checked) {
    var next = !!checked;
    api('/api/v1/twin/profile', {
      method: 'PUT',
      body: { share_to_plaza: next }
    }).then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        var box = $('profileSharePlaza');
        if (box) { box.checked = !next; }
        toast((d.msg || d.error) || '同步广场保存失败', 'err');
        return;
      }
      if (profileState.data) { profileState.data.share_to_plaza = !!d.share_to_plaza; }
      showFarmToast('已自动保存');
    }).catch(function () {
      var box = $('profileSharePlaza');
      if (box) { box.checked = !next; }
      toast('网络异常，同步广场未保存', 'err');
    });
  }

  /* Gate 10A：按绝对时间戳 wake_at 每秒刷新顶部状态条倒计时 */
  var lastLiveText = '';
  function renderLiveCountdown() {
    var el = $('live');
    if (!el || Date.now() < toastUntil) { return; }
    if (!lastLiveText) { return; }
    var wakeAt = lastMetrics ? Number(lastMetrics.wake_at) || 0 : 0;
    var fmt = window.SfaTaskCountdown && window.SfaTaskCountdown.formatMessage;
    el.textContent = fmt ? fmt(lastLiveText, wakeAt) : lastLiveText;
  }

  /** 单行动态条：实时展示隧门控 / current_action / task.status（toast 期间让位）。 */
  function paintLive(metrics) {
    var el = $('live');
    if (!el || Date.now() < toastUntil) { return; }
    if (!tunnelKnown) {
      el.textContent = '正在读取服务端状态…';
      el.className = 'live farm-status-bar';
      return;
    }
    var d = metrics || lastMetrics || {};
    var task = d.task || {};
    var isRunning = running || task.running === true || task.status === 'running';
    // Gate 11A：消除矛盾红字 —— 运行中/等待唤醒且隧道在线时绝不显示「隧道离线」；
    // 仅当隧道真正离线时才按真实状态提示（运行中断联 → 柔和橙色自动续种提示）。
    if (!tunnelOnline) {
      if (isRunning || d.desired_running) {
        el.textContent = '隧道暂时离线，恢复后将自动续种';
        el.className = 'live farm-status-bar warn';
      } else {
        el.textContent = '隧道离线：请先在「服务状态」页确认在线，在线后才能开启自动种植';
        el.className = 'live farm-status-bar err';
      }
      paintTaskBadge(d);
      return;
    }
    var action = d.current_action || '空闲';
    var statusText = TASK_STATUS[task.status] || task.status || (isRunning ? '运行中' : '未运行');
    var text = (action && action !== '空闲')
      ? action
      : ('当前无执行操作 · 任务' + (isRunning ? '运行中' : statusText));
    // Gate 10B：期望运行但隧道离线/等待恢复 → 明确提示自动续种（停止按钮仍可真正取消）
    if (d.resume_waiting) {
      text = '等待隧道恢复后自动续种…（点击「停止种植」可取消自动续种）';
      lastLiveText = text;
      el.textContent = text;
      el.className = 'live farm-status-bar warn';
      paintTaskBadge(d);
      return;
    }
    lastLiveText = text;
    el.textContent = text;
    el.className = 'live farm-status-bar';
    renderLiveCountdown();
  }

  function pollStatus() {
    api('/api/v1/metrics').then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      var d = r.body;
      lastMetrics = d;
      tunnelOnline = !!d.tunnel_online;
      tunnelKnown = true;
      if (d.task && typeof d.task.running === 'boolean') {
        setRunning(d.task.running, true);
      }
      paintTaskBadge(d);
      paintOrderState(d);
      applyGate();
      paintLive(d);
    }).catch(function () { /* 网络抖动保持上一次状态 */ });
  }

  /* ---------------------------------------------------------------- 保存 */
  var saveTimer = null;
  function save(immediate) {
    if (saveTimer) { clearTimeout(saveTimer); }
    var run = function () {
      api('/api/v1/config/' + MODULE, {
        method: 'PUT',
        body: { value: readForm(), expected_revision: revision, source: 'web', client_id: clientId }
      }).then(function (r) {
        if (r.status === 409) {
          // 兼容旧后端：旧版返回 409 时自动刷新为服务端最新值
          toast('已被其它端更新，已同步最新设置', 'warn');
          loadConfig();
          return;
        }
        if (!r.body || !r.body.ok) { toast('保存失败', 'err'); return; }
        revision = r.body.config.revision;
        showFarmToast('已自动保存');
      }).catch(function () { toast('网络异常，配置未保存', 'err'); });
    };
    if (immediate) { run(); } else { saveTimer = setTimeout(run, 400); }
  }

  /* ---------------------------------------------------------------- 加载 */
  function loadSchema() {
    return api('/api/v1/farm/schema').then(function (r) {
      if (r.body && r.body.ok) { fillCrops(r.body.crops); }
    });
  }

  function loadConfig() {
    return api('/api/v1/config/' + MODULE).then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      revision = r.body.config.revision;
      if (r.body.crop_minutes && typeof r.body.crop_minutes === 'object') {
        cropMinutes = r.body.crop_minutes;
      }
      if (Array.isArray(r.body.crops) && r.body.crops.length > 0) {
        fillCrops(r.body.crops);
      }
      fillForm(r.body.config.value || {});
    });
  }

  /* ---------------------------------------------------------------- 动作 */
  function toggleRun() {
    if (!running) {
      // Gate 16C：空作物防呆 —— 未选择循环作物前先前端拦截，不发起启动请求
      var form = readForm();
      var chosen = String(form.crop || '').trim();
      if (!chosen) {
        toast('请先选择循环作物后再启动', 'err');
        if ($('f-crop')) { $('f-crop').focus(); }
        return;
      }
    }
    if (!running && !tunnelOnline) {
      toast('请先在「服务状态」页确认隧道在线，在线后才能开始种植', 'err');
      applyGate();
      return;
    }
    var wasRunning = running;
    var action = wasRunning ? 'stop' : 'start';
    var submit = function () {
      api('/api/v1/task/' + action, { method: 'POST', body: {} }).then(function (r) {
        if (r.body && r.body.ok) {
          setRunning(!wasRunning, true);
          toast(wasRunning ? '已请求停止种植' : '已请求开始种植', 'ok');
          pollStatus();
        } else {
          toast((r.body && (r.body.msg || r.body.error)) || '操作失败', 'err');
        }
      }).catch(function () { toast('网络异常，操作未提交', 'err'); });
    };
    // Gate 11A：停止种植为危险操作，必须二次确认（提醒将关闭自动续种）
    if (wasRunning && window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '停止种植',
        message: '停止后将立即结束当前任务并关闭自动续种（隧道恢复也不会自动重新开始），确认停止吗？',
        okText: '确认停止',
        danger: true,
        onConfirm: submit
      });
      return;
    }
    submit();
  }

  /* ---------------------------------------------------------------- SSE（Gate 7B 统一事件总线） */
  function activeElementIsInput() {
    var el = document.activeElement;
    if (!el) { return false; }
    var tag = (el.tagName || '').toUpperCase();
    return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA';
  }

  function openStream() {
    if (sse) { sse.close(); }
    sse = new EventSource('/api/v1/events/stream');
    sse.onmessage = function (ev) {
      try {
        var d = JSON.parse(ev.data);
        if (!d || d.type !== 'config' || d.module !== MODULE) { return; }
        // 防回声：自己发出的变更不重复回填
        if (d.origin_client_id && d.origin_client_id === clientId) {
          if (d.revision && d.revision > revision) { revision = d.revision; }
          return;
        }
        if (d.revision && d.revision > revision) {
          revision = d.revision;
          // 正在聚焦输入框时跳过回填，避免打断输入；仅提示
          if (!activeElementIsInput()) {
            fillForm(d.value || {});
          }
          toast(d.source === 'app' ? '已同步手机端最新设置' : '已同步网页端最新设置', 'ok');
        }
      } catch (e) { /* 心跳帧 */ }
    };
  }

  /* ---------------------------------------------------------------- Gate 21F：智能种植策略（系统推荐 3 方案 + 自主配置 + 进度与库存） */
  var STRATEGY_LABELS = {
    recommended: '推荐方案', single_crop: '单作物种植', day_night: '昼夜平衡',
    fast_leveling: '极速升阶', long_cycle: '长效省电', custom_blocks: '花式种植'
  };
  var STRATEGY_CONFIG_MODES = ['day_night', 'fast_leveling', 'custom_blocks'];
  var RESERVE_ACTION_LABELS = { auto: '自动', plant: '补种', friend_harvest: '好友采集' };
  var PIXEL_PRESETS = [
    { key: 'heart', name: '爱心', rows: ['0110', '1111', '1111', '0110', '0100', '0000'] },
    { key: 'star', name: '星芒', rows: ['0010', '0110', '1111', '0110', '0010', '0000'] },
    { key: 'rainbow', name: '彩虹条纹', rows: ['1111', '2222', '3333', '1111', '2222', '3333'] },
    { key: 'checker', name: '棋盘格', rows: ['1212', '2121', '1212', '2121', '1212', '2121'] },
    { key: 'gradient', name: '渐变花海', rows: ['1111', '1122', '1222', '2223', '2333', '3333'] },
    { key: 'frame', name: '双色边框', rows: ['1111', '1221', '1221', '1221', '1221', '1111'] }
  ];
  var strategyState = {
    data: null, initialized: false,
    draftMode: 'recommended', dayStart: '08:30', dayEnd: '22:00', dayMin: 120,
    customPlan: {}, brush: '', paintHint: '', previewError: '',
    previewTimer: null, previewSeq: 0, saving: false, adopting: '',
    planHint: '', planHintKind: '',
    batchAlignEnabled: false, batchAlignWait: 15, batchAlignSaving: false, batchAlignPending: false,
    presetKey: '',
    // Gate 21L：手风琴默认全部折叠（同时仅展开一张）+ 自定义预置方案 + 吸顶反馈
    accordionOpen: '',
    fancyPresets: [], fancyPresetHint: '',
    // Gate 21K：全局失焦/变更自动保存（防抖合并 + 单飞待提交队列）与短暂已保存反馈
    autoTimer: null, autoSaving: false, autoPending: null, autoPendingOpts: null, saveHintTimer: null,
    progressTimers: {}, progressBusy: {}, progressPending: {},
    lastProgressPayload: {}
  };

  function strategyPayload() {
    var policy = (strategyState.data && strategyState.data.policy) || {};
    var mode = String(strategyState.draftMode || policy.mode || 'single_crop');
    var payload = {
      mode: mode,
      day_start: strategyState.dayStart,
      day_end: strategyState.dayEnd,
      day_min_minutes: Number(strategyState.dayMin) || 120,
      low_stock_action: String(policy.low_stock_action || 'plant_first')
    };
    if (mode === 'custom_blocks') {
      payload.custom_plan = strategyState.customPlan;
    }
    return payload;
  }

  function formatStrategyDuration(minutes) {
    var total = Math.max(0, Math.round(Number(minutes) || 0));
    if (total < 60) { return total + ' 分钟'; }
    var hours = Math.floor(total / 60);
    var rest = total % 60;
    return rest ? (hours + ' 小时 ' + rest + ' 分钟') : (hours + ' 小时');
  }

  function parseStrategyHHMM(text) {
    var value = String(text == null ? '' : text).trim();
    var m = /^(\d{2}):(\d{2})$/.exec(value);
    if (!m) { return -1; }
    var h = parseInt(m[1], 10);
    var mi = parseInt(m[2], 10);
    if (h > 23 || mi > 59) { return -1; }
    return h * 60 + mi;
  }

  function strategyNowMinutes() {
    var d = strategyState.data || {};
    var preview = d.preview || {};
    if (preview.now_hhmm) {
      var parsed = parseStrategyHHMM(preview.now_hhmm);
      if (parsed >= 0) { return parsed; }
    }
    var now = Number(d.server_now || 0);
    if (now > 0) {
      var bj = new Date((now + 8 * 3600) * 1000);
      return bj.getUTCHours() * 60 + bj.getUTCMinutes();
    }
    var local = new Date();
    return local.getHours() * 60 + local.getMinutes();
  }

  function strategyDaytime(nowMin, startMin, endMin) {
    if (startMin < 0 || endMin < 0) { return null; }
    if (startMin === endMin) { return true; }
    if (startMin < endMin) { return nowMin >= startMin && nowMin < endMin; }
    return nowMin >= startMin || nowMin < endMin;
  }

  function strategyPickBrush(code) {
    strategyState.brush = String(code || '').trim().toUpperCase();
    strategyState.paintHint = strategyState.brush
      ? ('当前画笔：' + strategyCropName(strategyState.brush))
      : '当前画笔：橡皮擦 / 恢复默认花种';
    renderStrategy();
  }

  function strategyCropInfo(code) {
    var d = strategyState.data || {};
    var map = d.crops_by_code || {};
    return map[String(code || '').toUpperCase()] || null;
  }

  function strategyCropName(code) {
    var info = strategyCropInfo(code);
    return info && info.name ? info.name : String(code || '默认');
  }

  function strategyTone(code) {
    var digit = parseInt(String(code || '').replace(/\D/g, ''), 10);
    if (!isFinite(digit) || digit <= 0) { return 'tone-0'; }
    return 'tone-' + ((digit - 1) % 5);
  }

  function strategyIconHtml(code, size) {
    var px = size || 16;
    var info = strategyCropInfo(code);
    if (!info) { return ''; }
    return '<img class="strategy-crop-icon" src="/api/v1/twin/crops/' +
      encodeURIComponent(String(code).toUpperCase()) + '/icon" width="' + px +
      '" height="' + px + '" alt="" loading="lazy">';
  }

  function strategyAdoptedKey() {
    var d = strategyState.data || {};
    var policy = d.policy || {};
    var override = d.reserve_override || {};
    // Gate 21L：低库存保底临时接管期间实际执行单作物补种；扩展模式由 effective_mode 给出
    var mode = String(d.effective_mode || policy.mode || 'single_crop');
    if (override.active) { mode = 'single_crop'; }
    if (mode === 'single_crop' || mode === 'fast_leveling' ||
        mode === 'day_night' || mode === 'long_cycle' || mode === 'custom_blocks') {
      return mode;
    }
    return '';
  }

  function strategyActiveInfo() {
    var d = strategyState.data || {};
    return d.active_strategy || null;
  }

  function strategyIsReserveActive() {
    var d = strategyState.data || {};
    return !!(d.reserve_override && d.reserve_override.active);
  }

  function strategyAdoptedPlan() {
    var key = strategyAdoptedKey();
    if (!key) { return null; }
    var plans = (strategyState.data || {}).recommended_plans || [];
    for (var i = 0; i < plans.length; i++) {
      if (plans[i] && plans[i].key === key) { return plans[i]; }
    }
    return null;
  }

  function applyStrategyState(d, resetDraft, keepTab) {
    strategyState.data = d || {};
    strategyState.adopting = '';
    var policy = strategyState.data.policy || {};
    if (resetDraft || !strategyState.initialized) {
      strategyState.dayStart = policy.day_start || '08:30';
      strategyState.dayEnd = policy.day_end || '22:00';
      strategyState.dayMin = Number(policy.day_min_minutes || 120);
      strategyState.customPlan = Object.assign({}, policy.custom_plan || {});
      strategyState.batchAlignEnabled = !!policy.batch_align_enabled;
      strategyState.batchAlignWait = 15;
      strategyState.presetKey = '';
      strategyState.paintHint = '';
      var available = strategyState.data.available_crops || [];
      if (!strategyState.brush || !strategyCropInfo(strategyState.brush)) {
        strategyState.brush = available.length ? String(available[0].crop_code || '') : '';
      }
      strategyState.draftMode = String(policy.mode || 'single_crop');
      strategyState.initialized = true;
    } else {
      // Gate 21K/21L：自动保存回执保留编辑中的本地草稿，仅刷新服务端数据与推荐/排序
      var availableList = strategyState.data.available_crops || [];
      strategyState.batchAlignEnabled = !!policy.batch_align_enabled;
      strategyState.batchAlignWait = 15;
      if (strategyState.brush && !strategyCropInfo(strategyState.brush)) {
        strategyState.brush = availableList.length ? String(availableList[0].crop_code || '') : '';
      }
    }
    strategyState.previewError = '';
    renderStrategy();
  }

  function loadStrategy(keepTab, preserveDraft) {
    return api('/api/v1/twin/policy').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if ($('strategyBadge')) { $('strategyBadge').textContent = '读取失败'; }
        if ($('strategySummary')) {
          $('strategySummary').textContent = '种植策略读取失败：' +
            (d.msg || d.error || ('HTTP ' + r.status));
        }
        return;
      }
      applyStrategyState(d, !preserveDraft, !!keepTab);
    }).catch(function () {
      if ($('strategyBadge')) { $('strategyBadge').textContent = '读取失败'; }
      if ($('strategySummary')) { $('strategySummary').textContent = '种植策略暂时不可用，稍后自动重试'; }
    });
  }

  function scheduleStrategyPreview(delay) {
    if (strategyState.previewTimer) { clearTimeout(strategyState.previewTimer); }
    strategyState.previewTimer = setTimeout(function () {
      strategyState.previewTimer = null;
      requestStrategyPreview();
    }, delay == null ? 220 : delay);
  }

  function requestStrategyPreview() {
    if (!strategyState.data) { return; }
    var seq = ++strategyState.previewSeq;
    var payload = strategyPayload();
    // 预览时一并带上当前绘制方案，保证切换模式后的画板草稿也能即时预览
    payload = Object.assign({}, payload, {
      custom_plan: strategyState.customPlan
    });
    api('/api/v1/twin/policy/preview', { method: 'POST', body: payload }).then(function (r) {
      if (seq !== strategyState.previewSeq) { return; }
      var d = r.body || {};
      if (!d.ok) {
        strategyState.previewError = String(d.msg || d.error || ('HTTP ' + r.status));
        renderStrategy();
        return;
      }
      strategyState.previewError = '';
      var data = strategyState.data || {};
      data.preview = d.preview || {};
      data.available_crops = d.available_crops || data.available_crops || [];
      data.plots = d.plots || data.plots || [];
      data.crops_by_code = d.crops_by_code || data.crops_by_code || {};
      data.day_min_choices = d.day_min_choices || data.day_min_choices || [];
      data.recommended_plans = d.recommended_plans || data.recommended_plans || [];
      data.server_now = d.server_now || data.server_now;
      strategyState.data = data;
      renderStrategy();
    }).catch(function () {
      if (seq !== strategyState.previewSeq) { return; }
      strategyState.previewError = '网络异常，预览未更新';
      renderStrategy();
    });
  }

  function setStrategyInput(id, value) {
    var el = $(id);
    if (!el) { return; }
    if (document.activeElement === el) { return; }
    if (el.value !== String(value)) { el.value = String(value); }
  }

  function renderStockSyncLabel() {
    var el = $('strategyStockSync');
    if (!el) { return; }
    var d = strategyState.data || {};
    var ts = Number(d.stock_calibrated_at || 0);
    var dirty = !!d.stock_dirty;
    if (!ts) {
      el.textContent = dirty ? '库存待校准' : '';
      el.className = 'hint strategy-progress-sync' + (dirty ? ' is-dirty' : '');
      return;
    }
    var sh = new Date((ts + 8 * 3600) * 1000);
    var pad = function (n) { return (n < 10 ? '0' : '') + n; };
    var hm = pad(sh.getUTCHours()) + ':' + pad(sh.getUTCMinutes());
    var nowSh = new Date(Date.now() + 8 * 3600 * 1000);
    var sameDay = sh.getUTCFullYear() === nowSh.getUTCFullYear() &&
      sh.getUTCMonth() === nowSh.getUTCMonth() && sh.getUTCDate() === nowSh.getUTCDate();
    var when = sameDay ? hm : (pad(sh.getUTCMonth() + 1) + '-' + pad(sh.getUTCDate()) + ' ' + hm);
    el.textContent = '库存已校准 ' + when + (dirty ? ' · 待校准' : '');
    el.className = 'hint strategy-progress-sync' + (dirty ? ' is-dirty' : '');
  }

  function renderStrategySummary() {
    var d = strategyState.data;
    var badge = $('strategyBadge');
    var summary = $('strategySummary');
    var activeBadge = $('activeStrategyBadge');
    var cardSummary = $('strategyCardSummary');
    var fancySummary = $('fancyCardSummary');
    var fancyBadge = $('fancyBadge');
    var info = (d && d.active_strategy) || null;
    var display = info ? String(info.display || info.label || '') : '';
    var reserve = !!(d && d.reserve_override && d.reserve_override.active);
    if (activeBadge) {
      if (display) {
        activeBadge.textContent = '当前策略：' + display;
        activeBadge.hidden = false;
        activeBadge.className = 'strategy-active-badge' + (reserve ? ' is-reserve' : '');
      } else {
        activeBadge.hidden = true;
        activeBadge.textContent = '';
      }
    }
    if (cardSummary) {
      cardSummary.textContent = display || (d ? '尚未选择种植策略' : '正在读取种植策略…');
      cardSummary.className = 'accordion-summary hint' + (reserve ? ' is-reserve' : '');
    }
    if (fancySummary) {
      var estimate = computeFancyEstimate();
      if (strategyAdoptedKey() === 'custom_blocks') {
        fancySummary.textContent = (display || '花式种植') + ' · 预估 ' + estimate.label;
      } else {
        var count = Object.keys(strategyState.customPlan || {}).length;
        fancySummary.textContent = count
          ? ('6×4 画板已排布 ' + count + ' 格 · 预估 ' + estimate.label)
          : '6×4 所见即所得画板 · 未排布';
      }
      fancySummary.className = 'accordion-summary hint';
    }
    if (fancyBadge) {
      var onFancy = strategyAdoptedKey() === 'custom_blocks';
      fancyBadge.textContent = onFancy ? '生效中' : '未生效';
      fancyBadge.className = 'badge' + (onFancy ? ' online' : '');
    }
    if (badge) {
      badge.textContent = display || (d ? '单作物种植' : '读取中…');
    }
    if (!summary) { return; }
    if (!d) {
      summary.textContent = '正在读取种植策略…';
      summary.className = 'hint strategy-summary';
      return;
    }
    if (strategyState.planHint && strategyState.planHintKind === 'err') {
      summary.textContent = strategyState.planHint;
      summary.className = 'hint strategy-summary err';
      return;
    }
    if (strategyState.previewError) {
      summary.textContent = '预览校验：' + strategyState.previewError;
      summary.className = 'hint strategy-summary err';
      return;
    }
    summary.className = 'hint strategy-summary';
    var adoptedKey = strategyAdoptedKey();
    if (adoptedKey === 'single_crop') {
      summary.textContent = display || '单作物种植';
      return;
    }
    var adopted = strategyAdoptedPlan();
    if (adopted) {
      summary.textContent = adopted.summary || display;
      return;
    }
    if (adoptedKey === 'custom_blocks') {
      summary.textContent = (display || '花式种植') + ' · 预估成型耗时 ' + computeFancyEstimate().label;
      return;
    }
    var preview = d.preview || {};
    if (preview.summary_text) {
      summary.textContent = preview.summary_text;
    } else {
      summary.textContent = display ? ('当前执行：' + display) : '点击任一方案卡即生效';
    }
  }

  function renderStrategyPlans() {
    var host = $('strategyPlans');
    if (!host) { return; }
    var d = strategyState.data;
    var adoptedKey = strategyAdoptedKey();
    var singleToggle = $('strategySingleToggle');
    if (singleToggle && document.activeElement !== singleToggle) {
      singleToggle.checked = adoptedKey === 'single_crop';
    }
    var singleState = $('strategySingleState');
    if (singleState) {
      singleState.hidden = adoptedKey !== 'single_crop';
      singleState.textContent = strategyState.adopting === 'single_crop' ? '保存中…' : '生效中';
    }
    if (!d) {
      host.innerHTML = '<div class="strategy-empty hint">正在生成推荐方案…</div>';
      return;
    }
    var plans = d.recommended_plans || [];
    if (!plans.length) {
      host.innerHTML = '<div class="strategy-empty hint">暂无可测算的已解锁作物</div>';
      return;
    }
    host.innerHTML = plans.map(function (plan) {
      var key = String(plan.key || '');
      var adopted = key === adoptedKey;
      var saving = strategyState.adopting === key;
      var tierText = (plan.target_tier_from && plan.target_tier_to)
        ? (plan.target_tier_from + '阶 → ' + plan.target_tier_to + '阶') : '—';
      var metricPairs;
      if (key === 'day_night') {
        var dayTier = (plan.day_tier_from && plan.day_tier_to)
          ? (plan.day_tier_from + '阶 → ' + plan.day_tier_to + '阶') : '—';
        var nightTier = (plan.night_tier_from && plan.night_tier_to)
          ? (plan.night_tier_from + '阶 → ' + plan.night_tier_to + '阶') : '—';
        metricPairs = [
          ['白天阶数', String(plan.day_crop_name || '') + ' ' + dayTier],
          ['白天缺口', Number(plan.day_remaining_qty || 0) + ' 朵'],
          ['夜间阶数', String(plan.night_crop_name || '') + ' ' + nightTier],
          ['夜间缺口', Number(plan.night_remaining_qty || 0) + ' 朵'],
          ['夜间轮数', Number(plan.night_rounds || plan.rounds || 0) + ' 轮'],
          ['预计耗时', plan.total_label || formatStrategyDuration(plan.total_minutes)]
        ];
      } else {
        metricPairs = [
          ['目标阶数', tierText],
          ['还需种植', Number(plan.remaining_qty || 0) + ' 朵'],
          ['预计轮数', Number(plan.rounds || 0) + ' 轮'],
          ['预计耗时', plan.total_label || formatStrategyDuration(plan.total_minutes)]
        ];
        if (Number(plan.exp_reward || 0) > 0) {
          metricPairs.push(['升阶奖励', '+' + Number(plan.exp_reward) + ' 经验']);
        }
      }
      var metrics = metricPairs.map(function (pair) {
        return '<span class="strategy-plan-metric"><em>' + escHtml(pair[0]) +
          '</em><b>' + escHtml(pair[1]) + '</b></span>';
      }).join('');
      var bullets = (plan.bullets || []).map(function (line) {
        return '<li>' + escHtml(line) + '</li>';
      }).join('');
      return '<article class="strategy-plan-card' + (adopted ? ' is-adopted' : '') +
        (saving ? ' is-saving' : '') + '" role="listitem" tabindex="0" data-plan-key="' +
        escHtml(key) + '" data-adopt-plan="' + escHtml(key) +
        '" aria-pressed="' + (adopted ? 'true' : 'false') + '">' +
        '<div class="strategy-plan-head">' +
          '<span class="strategy-plan-tag">' + escHtml(plan.tag || '推荐') + '</span>' +
          '<h3 class="strategy-plan-title">' + escHtml(plan.title || key) + '</h3>' +
          ((adopted || saving) ? '<span class="strategy-plan-state">' +
            (saving ? '保存中…' : '生效中') + '</span>' : '') +
        '</div>' +
        '<p class="strategy-plan-headline">' + strategyIconHtml(plan.primary_crop_code, 18) +
          '<span>' + escHtml(plan.headline || '') + '</span></p>' +
        '<div class="strategy-plan-metrics">' + metrics + '</div>' +
        '<ul class="strategy-plan-bullets">' + bullets + '</ul>' +
      '</article>';
    }).join('');
  }

  function renderStrategyProgressList() {
    var host = $('strategyProgressList');
    if (!host) { return; }
    var d = strategyState.data || {};
    var crops = d.available_crops || [];
    if (!crops.length) {
      host.innerHTML = '<div class="strategy-empty hint">暂无可维护的已解锁作物</div>';
      return;
    }
    host.innerHTML = crops.map(function (crop) {
      var code = String(crop.crop_code || '');
      var maxTier = Math.max(1, Number(crop.tier_count || 5));
      var current = Math.max(1, Number(crop.current_tier || 1));
      if (current > maxTier) { current = maxTier; }
      var isMaxed = !!crop.is_maxed || current >= maxTier;
      var options = '';
      for (var tier = 1; tier < maxTier; tier++) {
        options += '<option value="' + tier + '"' + (tier === current ? ' selected' : '') +
          '>' + tier + ' 阶</option>';
      }
      options += '<option value="' + maxTier + '"' + (current >= maxTier || isMaxed ? ' selected' : '') +
        '>已满阶</option>';
      var reserveAction = String(crop.reserve_action || 'auto');
      if (!RESERVE_ACTION_LABELS[reserveAction]) { reserveAction = 'auto'; }
      var actionOptions = ['auto', 'plant', 'friend_harvest'].map(function (value) {
        return '<option value="' + value + '"' + (value === reserveAction ? ' selected' : '') +
          '>' + RESERVE_ACTION_LABELS[value] + '</option>';
      }).join('');
      var busy = !!strategyState.progressBusy[code];
      var meta = isMaxed ? '已满阶'
        : ('还差 ' + Number(crop.remaining_qty || 0) + ' 朵 · ' + Number(crop.rounds || 0) + ' 轮');
      return '<div class="strategy-progress-row' + (busy ? ' is-saving' : '') +
        '" role="listitem" data-progress-code="' + escHtml(code) +
        '" data-max-tier="' + maxTier + '">' +
        '<span class="strategy-progress-name" data-col="name">' + strategyIconHtml(code, 18) +
          '<span class="strategy-progress-title"><b>' + escHtml(crop.name || code) + '</b>' +
          '<span class="strategy-progress-gap">' + escHtml(meta) + '</span></span></span>' +
        '<label class="strategy-progress-field" data-col="tier"><span>当前阶数</span>' +
          '<select data-progress-tier aria-label="' + escHtml((crop.name || code) + ' 当前阶数') + '">' +
          options + '</select></label>' +
        '<div class="strategy-progress-qty-col" data-col="qty">' +
          '<label class="strategy-progress-field" data-progress-qty-field' + (isMaxed ? ' hidden' : '') +
            '><span>已培育朵数</span>' +
            '<input type="number" class="mono" data-progress-qty min="0" step="1" value="' +
            Number(crop.harvested_qty || 0) + '"></label>' +
          '<span class="strategy-progress-maxed" data-progress-maxed' + (isMaxed ? '' : ' hidden') +
            '>已满阶</span>' +
        '</div>' +
        '<label class="strategy-progress-field" data-col="stock"><span>实时库存</span>' +
          '<input type="number" class="mono" data-progress-stock min="0" step="1" value="' +
          Number(crop.stock_qty || 0) + '"></label>' +
        '<label class="strategy-progress-field" data-col="reserve"><span>保底数量</span>' +
          '<input type="number" class="mono" data-progress-reserve min="0" step="1" value="' +
          Number(crop.reserve_min_qty || 0) + '"></label>' +
        '<label class="strategy-progress-field" data-col="reserve-action"><span>保底方式</span>' +
          '<select data-progress-reserve-action aria-label="' + escHtml((crop.name || code) + ' 保底方式') + '">' +
          actionOptions + '</select></label>' +
      '</div>';
    }).join('');
  }

  /* ---------------------------------------------------------------- Gate 21I：拼积木像素画模板与效果预览 */
  function strategyPalette() {
    var d = strategyState.data || {};
    var list = [];
    (d.available_crops || []).forEach(function (crop) {
      var code = String(crop && crop.crop_code || '').toUpperCase();
      if (code && list.indexOf(code) < 0) { list.push(code); }
    });
    if (!list.length && d.crops_by_code) {
      Object.keys(d.crops_by_code).forEach(function (code) {
        var info = d.crops_by_code[code];
        var upper = String(code || '').toUpperCase();
        if (upper && (!info || info.is_unlocked !== false) && list.indexOf(upper) < 0) {
          list.push(upper);
        }
      });
    }
    return list;
  }

  function strategyPixelPalette(fallback) {
    var all = strategyPalette();
    var fb = String(fallback || '').toUpperCase();
    var distinct = all.filter(function (code) { return code !== fb; });
    return distinct.length ? distinct : all;
  }

  function strategyPixelPreset(key) {
    for (var i = 0; i < PIXEL_PRESETS.length; i++) {
      if (PIXEL_PRESETS[i].key === key) { return PIXEL_PRESETS[i]; }
    }
    return null;
  }

  function pixelCodeForChar(ch, palette, fallback) {
    if (!ch || ch === '0') { return fallback || ''; }
    var idx = parseInt(ch, 10) - 1;
    if (isNaN(idx) || idx < 0) { return fallback || ''; }
    if (palette.length) { return palette[idx % palette.length]; }
    return fallback || '';
  }

  function strategyPlotNo(row, visualCol) {
    return row * 4 + (3 - visualCol) + 1;
  }

  function computeFancyEstimate() {
    var d = strategyState.data || {};
    var plan = strategyState.customPlan || {};
    var counts = {};
    Object.keys(plan).forEach(function (no) {
      var code = String(plan[no] || '').toUpperCase();
      if (!code) { return; }
      counts[code] = (counts[code] || 0) + 1;
    });
    var codes = Object.keys(counts);
    var fallback = String((((d.preview || {}).fallback_crop_code) || '') || '').toUpperCase();
    if (!codes.length && fallback) { counts[fallback] = 1; codes = [fallback]; }
    var totalMinutes = 0;
    var dominant = '';
    var assigned = 0;
    codes.forEach(function (code) {
      var info = strategyCropInfo(code) || {};
      var grow = Number(info.grow_minutes || 0);
      assigned += counts[code] || 0;
      if (grow > totalMinutes) { totalMinutes = grow; dominant = code; }
    });
    return {
      total_minutes: totalMinutes,
      label: totalMinutes > 0 ? formatStrategyDuration(totalMinutes) : '0 分钟',
      parallel_plots: assigned,
      dominant_crop_code: dominant,
      by_crop: counts
    };
  }

  function renderFancyEstimate() {
    var el = $('fancyEstimate');
    if (!el) { return; }
    var est = computeFancyEstimate();
    var cells = Object.keys(strategyState.customPlan || {}).length;
    if (!cells) {
      el.textContent = '预估成型耗时：约 ' + est.label + '（使用默认花种）';
    } else {
      el.textContent = '预估成型耗时：约 ' + est.label + ' · 并行 ' + cells + ' 格';
    }
  }

  function loadFancyPresets() {
    return api('/api/v1/twin/fancy-presets').then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      strategyState.fancyPresets = Array.isArray(d.presets) ? d.presets : [];
      renderStrategy();
    }).catch(function () { /* 预置方案读取失败不影响画板使用 */ });
  }

  function saveFancyPreset() {
    var input = $('fancyPresetName');
    var hint = $('fancyPresetHint');
    if (!input) { return; }
    var name = String(input.value || '').trim();
    var plan = Object.assign({}, strategyState.customPlan || {});
    if (!name) {
      strategyState.fancyPresetHint = '请输入预置方案名称';
      if (hint) { hint.textContent = strategyState.fancyPresetHint; }
      input.focus();
      return;
    }
    if (!Object.keys(plan).length) {
      strategyState.fancyPresetHint = '当前画板为空，请先排布至少一格花种';
      if (hint) { hint.textContent = strategyState.fancyPresetHint; }
      return;
    }
    api('/api/v1/twin/fancy-presets', {
      method: 'POST', body: { name: name, custom_plan: plan }
    }).then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        strategyState.fancyPresetHint = '保存失败：' + (d.msg || d.error || ('HTTP ' + r.status));
        if (hint) { hint.textContent = strategyState.fancyPresetHint; }
        showFarmToast('预置方案保存失败', 'err');
        return;
      }
      var saved = d.preset || {};
      var list = (strategyState.fancyPresets || []).filter(function (item) {
        return String(item.id) !== String(saved.id);
      });
      list.unshift(saved);
      strategyState.fancyPresets = list;
      strategyState.fancyPresetHint = '已保存自定义预置「' + String(saved.name || name) + '」';
      input.value = '';
      showFarmToast('已保存预置方案');
      renderStrategy();
    }).catch(function () {
      strategyState.fancyPresetHint = '网络异常，预置方案未保存';
      if (hint) { hint.textContent = strategyState.fancyPresetHint; }
      showFarmToast('网络异常，预置方案未保存', 'err');
    });
  }

  function deleteFancyPreset(presetId) {
    if (!presetId) { return; }
    api('/api/v1/twin/fancy-presets/' + encodeURIComponent(String(presetId)), {
      method: 'DELETE'
    }).then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        showFarmToast('删除预置方案失败', 'err');
        return;
      }
      strategyState.fancyPresets = (strategyState.fancyPresets || []).filter(function (item) {
        return String(item.id) !== String(presetId);
      });
      if (String(strategyState.presetKey) === ('custom-' + String(presetId))) {
        strategyState.presetKey = '';
      }
      strategyState.fancyPresetHint = '已删除自定义预置「' + String(d.name || '') + '」';
      showFarmToast('已删除预置方案');
      renderStrategy();
    }).catch(function () { showFarmToast('网络异常，预置方案未删除', 'err'); });
  }

  function renderStrategyPixelPresets() {
    var host = $('strategyPixelPresets');
    if (!host) { return; }
    var builtinHtml = PIXEL_PRESETS.map(function (preset) {
      var on = strategyState.presetKey === preset.key;
      var mini = preset.rows.map(function (line) {
        var cells = '';
        for (var v = 0; v < 4; v++) {
          var ch = String(line.charAt(v) || '0');
          cells += '<i class="px-mini-cell px-c-' + ch + '"></i>';
        }
        return '<span class="px-mini-row">' + cells + '</span>';
      }).join('');
      return '<button type="button" class="strategy-pixel-btn' + (on ? ' on' : '') +
        '" data-pixel-preset="' + escHtml(preset.key) + '" aria-pressed="' + (on ? 'true' : 'false') +
        '"><span class="strategy-pixel-mini" aria-hidden="true">' + mini + '</span>' +
        '<span class="strategy-pixel-name">' + escHtml(preset.name) + '</span></button>';
    }).join('');
    var customHtml = (strategyState.fancyPresets || []).map(function (preset) {
      var key = 'custom-' + String(preset.id || '');
      var on = strategyState.presetKey === key;
      var plan = preset.custom_plan || {};
      var mini = '';
      for (var row = 0; row < 6; row++) {
        var cells = '';
        for (var v = 0; v < 4; v++) {
          var no = strategyPlotNo(row, v);
          var assigned = !!plan[String(no)];
          cells += '<i class="px-mini-cell ' + (assigned ? 'px-c-1' : 'px-c-0') + '"></i>';
        }
        mini += '<span class="px-mini-row">' + cells + '</span>';
      }
      return '<span class="fancy-preset-item">' +
        '<button type="button" class="strategy-pixel-btn fancy-preset-btn' + (on ? ' on' : '') +
        '" data-fancy-preset="' + escHtml(String(preset.id || '')) +
        '" aria-pressed="' + (on ? 'true' : 'false') + '">' +
        '<span class="strategy-pixel-mini" aria-hidden="true">' + mini + '</span>' +
        '<span class="strategy-pixel-name">' + escHtml(preset.name || '自定义') + '</span></button>' +
        '<button type="button" class="fancy-preset-del" data-fancy-delete="' +
        escHtml(String(preset.id || '')) + '" title="删除自定义预置" aria-label="删除自定义预置 ' +
        escHtml(preset.name || '') + '">×</button></span>';
    }).join('');
    host.innerHTML = builtinHtml + customHtml;
    var hint = $('fancyPresetHint');
    if (hint) { hint.textContent = strategyState.fancyPresetHint || ''; }
  }

  function loadPixelPreset(key) {
    var preset = strategyPixelPreset(key);
    if (!preset) { return; }
    var fallback = String((((strategyState.data || {}).preview || {}).fallback_crop_code) || '');
    var palette = strategyPixelPalette(fallback);
    var plan = {};
    strategyUnlockedNos().forEach(function (no) {
      var row = Math.floor((no - 1) / 4);
      var visualCol = 3 - ((no - 1) % 4);
      var ch = String(preset.rows[row] || '0000').charAt(visualCol) || '0';
      var code = pixelCodeForChar(ch, palette, fallback);
      if (code) { plan[String(no)] = code; }
    });
    strategyState.customPlan = plan;
    strategyState.presetKey = key;
    strategyState.paintHint = '已加载预置方案「' + preset.name + '」';
    renderStrategy();
  }

  function loadCustomPreset(presetId) {
    var found = null;
    (strategyState.fancyPresets || []).forEach(function (item) {
      if (String(item.id) === String(presetId)) { found = item; }
    });
    if (!found) { return; }
    strategyState.customPlan = Object.assign({}, found.custom_plan || {});
    strategyState.presetKey = 'custom-' + String(found.id || '');
    strategyState.paintHint = '已加载自定义预置「' + String(found.name || '') + '」';
    renderStrategy();
  }

  function applyFancyPlan() {
    if (!strategyState.data || strategyState.adopting) { return; }
    strategyState.adopting = 'custom_blocks';
    strategyState.planHint = '';
    strategyState.planHintKind = '';
    if (strategyState.data.policy) { strategyState.data.policy.mode = 'custom_blocks'; }
    renderStrategy();
    commitStrategyPolicy({
      mode: 'custom_blocks',
      custom_plan: Object.assign({}, strategyState.customPlan)
    }, {
      onSuccess: function (d) {
        strategyState.adopting = '';
        strategyState.paintHint = '花式种植方案已应用，下一轮生效';
        applyStrategyState(d, false, true);
      },
      onError: function () {
        strategyState.adopting = '';
        loadStrategy(true);
      }
    });
  }

  function renderStrategyBatchAlign() {
    var chk = $('strategyBatchAlign');
    if (chk && document.activeElement !== chk) {
      chk.checked = !!strategyState.batchAlignEnabled;
    }
    strategyState.batchAlignWait = 15;
  }

  function saveStrategyBatchAlign() {
    if (!strategyState.data) { return; }
    if (strategyState.batchAlignSaving) {
      strategyState.batchAlignPending = true;
      return;
    }
    // Gate 21L：等待间隔固定 15 分钟（UI 不再开放编辑，后端固定按 15 分钟执行）
    var payload = { batch_align_enabled: !!strategyState.batchAlignEnabled };
    var policy = (strategyState.data && strategyState.data.policy) || {};
    var prevEnabled = !!policy.batch_align_enabled;
    strategyState.batchAlignSaving = true;
    strategyState.batchAlignPending = false;
    api('/api/v1/twin/policy', { method: 'PUT', body: payload }).then(function (r) {
      strategyState.batchAlignSaving = false;
      if (strategyState.batchAlignPending) {
        saveStrategyBatchAlign();
        return;
      }
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        strategyState.batchAlignEnabled = prevEnabled;
        renderStrategyBatchAlign();
        setStrategySaveHint('保存失败', 'err');
        return;
      }
      var saved = d.policy || {};
      strategyState.data.policy = Object.assign({}, policy, saved);
      strategyState.batchAlignEnabled = !!saved.batch_align_enabled;
      strategyState.batchAlignWait = 15;
      renderStrategyBatchAlign();
      flashStrategySaved();
    }).catch(function () {
      strategyState.batchAlignSaving = false;
      if (strategyState.batchAlignPending) {
        saveStrategyBatchAlign();
        return;
      }
      strategyState.batchAlignEnabled = prevEnabled;
      renderStrategyBatchAlign();
      setStrategySaveHint('网络异常，未保存', 'err');
    });
  }

  function computeFastRanking() {
    // Gate 21K：前端实时重算未满阶作物升阶缺口 / 轮数 / 耗时并排序（过滤已满阶）
    var d = strategyState.data || {};
    var crops = d.available_crops || [];
    var unlocked = Math.max(1, strategyUnlockedNos().length || 20);
    var preview = d.preview || {};
    var prevByCode = {};
    (preview.ranked_crops || []).forEach(function (entry) {
      if (entry && entry.crop_code) { prevByCode[String(entry.crop_code)] = entry; }
    });
    var rows = [];
    crops.forEach(function (crop) {
      var maxTier = Math.max(1, Number(crop.tier_count || 0));
      var tier = Number(crop.current_tier || 1);
      var isMaxed = !!crop.is_maxed || tier >= maxTier;
      if (isMaxed) { return; }
      var need = Number(crop.tier_need_qty || 0);
      var grown = Math.max(0, Number(crop.harvested_qty || 0));
      var remaining = Math.max(0, need - grown);
      var grow = Math.max(0, Number(crop.grow_minutes || 0));
      var rounds = remaining > 0 ? Math.ceil(remaining / unlocked) : 0;
      var prev = prevByCode[String(crop.crop_code)] || {};
      rows.push({
        crop_code: String(crop.crop_code || ''),
        name: String(crop.name || crop.crop_code || ''),
        grow_minutes: grow,
        current_tier: tier,
        harvested_qty: grown,
        tier_need_qty: need,
        remaining_qty: remaining,
        is_maxed: false,
        rounds: rounds,
        total_minutes: rounds * grow,
        in_flight: Number(prev.in_flight || 0),
        allocated_qty: Number(prev.allocated_qty || 0)
      });
    });
    rows.sort(function (a, b) {
      if (a.total_minutes !== b.total_minutes) { return a.total_minutes - b.total_minutes; }
      if (a.remaining_qty !== b.remaining_qty) { return a.remaining_qty - b.remaining_qty; }
      if (a.grow_minutes !== b.grow_minutes) { return a.grow_minutes - b.grow_minutes; }
      return a.crop_code < b.crop_code ? -1 : (a.crop_code > b.crop_code ? 1 : 0);
    });
    return rows;
  }

  function renderStrategyFast() {
    var host = $('strategyFastRank');
    if (!host) { return; }
    var ranked = computeFastRanking();
    if (!ranked.length) {
      host.innerHTML = '<div class="strategy-empty hint">暂无可参与冲级的未满阶作物（可能全部满阶或暂无可补种地块）</div>';
      return;
    }
    host.innerHTML = ranked.slice(0, 3).map(function (item, index) {
      var code = String(item.crop_code || '');
      var sub = '差 ' + Number(item.remaining_qty || 0) + ' 朵升阶';
      if (Number(item.in_flight || 0) > 0) { sub += ' · 在田 ' + Number(item.in_flight) + ' 朵'; }
      var metric = '预计 ' + Number(item.rounds || 0) + ' 轮 · ' +
        formatStrategyDuration(item.total_minutes);
      return '<div class="strategy-fast-row" role="listitem" data-ranked-code="' + escHtml(code) + '">' +
        '<span class="strategy-rank-no mono">' + (index + 1) + '</span>' +
        '<span class="strategy-fast-icon">' + strategyIconHtml(code, 22) + '</span>' +
        '<span class="strategy-fast-main">' +
          '<b class="strategy-fast-name">' + escHtml(item.name || code) + '</b>' +
          '<span class="strategy-fast-sub">' + escHtml(sub) + '</span>' +
        '</span>' +
        '<span class="strategy-fast-metric mono">' + escHtml(metric) + '</span>' +
        '<span class="strategy-fast-grow">' + Number(item.grow_minutes || 0) + ' 分钟/轮</span>' +
      '</div>';
    }).join('');
  }

  function renderStrategyBrush() {
    var host = $('strategyBrushBar');
    if (!host) { return; }
    var d = strategyState.data || {};
    var crops = d.available_crops || [];
    var html = '<button type="button" class="strategy-brush-pill strategy-brush-eraser' +
      (strategyState.brush === '' ? ' on' : '') + '" data-brush-crop="" ' +
      'title="橡皮擦：恢复默认花种"><span class="strategy-eraser-glyph" aria-hidden="true">⌫</span>' +
      '<span class="strategy-brush-name">恢复默认</span></button>';
    html += crops.map(function (crop) {
      var code = String(crop.crop_code || '');
      var on = strategyState.brush === code;
      return '<button type="button" class="strategy-brush-pill ' + strategyTone(code) +
        (on ? ' on' : '') + '" data-brush-crop="' + escHtml(code) + '" ' +
        'title="' + escHtml((crop.name || code) + ' · ' + Number(crop.grow_minutes || 0) + ' 分钟') + '">' +
        strategyIconHtml(code, 18) +
        '<span class="strategy-brush-name">' + escHtml(crop.name || code) + '</span>' +
        '<span class="strategy-brush-min mono">' + Number(crop.grow_minutes || 0) + 'm</span>' +
      '</button>';
    }).join('');
    host.innerHTML = html;
  }

  function renderStrategyBoard() {
    var host = $('strategyBoard');
    if (!host) { return; }
    var d = strategyState.data || {};
    var preview = d.preview || {};
    var plots = (d.plots || []).slice().sort(function (a, b) {
      return Number(a.plot_no) - Number(b.plot_no);
    });
    if (!plots.length) {
      host.innerHTML = '<div class="strategy-empty hint">暂未读取到地块台账</div>';
      return;
    }
    var fallback = String(preview.fallback_crop_code || '');
    var plan = strategyState.customPlan || {};
    host.innerHTML = plots.map(function (plot) {
      var no = Number(plot.plot_no);
      if (!plot.is_unlocked) {
        return '<div class="strategy-cell locked" role="listitem" data-plot-no="' + no +
          '" aria-label="第 ' + no + ' 号地块未解锁"><span class="strategy-cell-no mono">' +
          no + '</span><span class="strategy-cell-name">未解锁</span></div>';
      }
      var chosen = String(plan[String(no)] || '').toUpperCase();
      var display = chosen || fallback;
      var isDefault = !chosen;
      var name = display ? strategyCropName(display) : '默认';
      var tone = display ? strategyTone(display) : 'tone-0';
      return '<div class="strategy-cell ' + tone + (isDefault ? ' is-default' : '') +
        '" role="listitem" tabindex="0" data-plot-no="' + no +
        '" data-crop-code="' + escHtml(chosen) + '" data-display-code="' + escHtml(display) +
        '" aria-label="第 ' + no + ' 号地块：' + (isDefault ? '默认花种 ' : '已选 ') +
        escHtml(name) + '" title="' + (isDefault ? '未单独配置，使用默认花种：' : '已涂花种：') +
        escHtml(name) + '">' +
        '<span class="strategy-cell-top"><span class="strategy-cell-no mono">' + no +
          '</span>' + strategyIconHtml(display, 18) + '</span>' +
        '<span class="strategy-cell-name">' + escHtml(name) + '</span>' +
      '</div>';
    }).join('');
  }

  var ACCORDIONS = [
    { key: 'strategy', toggle: 'strategyAccordionToggle', body: 'strategyAccordionBody' },
    { key: 'fancy', toggle: 'fancyAccordionToggle', body: 'fancyAccordionBody' },
    { key: 'options', toggle: 'optionsAccordionToggle', body: 'optionsAccordionBody' }
  ];

  function renderAccordion() {
    ACCORDIONS.forEach(function (item) {
      var toggle = $(item.toggle);
      var body = $(item.body);
      var open = strategyState.accordionOpen === item.key;
      if (toggle) {
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        var card = toggle.closest ? toggle.closest('.accordion-card') : null;
        if (card) { card.classList.toggle('is-open', open); }
      }
      if (body) { body.hidden = !open; }
    });
  }

  function toggleAccordion(key) {
    strategyState.accordionOpen = strategyState.accordionOpen === key ? '' : key;
    renderAccordion();
  }

  function renderStrategy() {
    var card = $('strategyCard');
    if (!card) { return; }
    renderAccordion();
    renderStrategySummary();
    var d = strategyState.data;
    if (!d) { return; }
    setStrategyInput('strategyDayStart', strategyState.dayStart);
    setStrategyInput('strategyDayEnd', strategyState.dayEnd);
    var daySelect = $('strategyDayMin');
    if (daySelect && document.activeElement !== daySelect &&
        String(daySelect.value) !== String(strategyState.dayMin)) {
      daySelect.value = String(strategyState.dayMin);
    }
    var phase = $('strategyDayPhase');
    if (phase) {
      var startMin = parseStrategyHHMM(strategyState.dayStart);
      var endMin = parseStrategyHHMM(strategyState.dayEnd);
      var nowMin = strategyNowMinutes();
      var daytime = strategyDaytime(nowMin, startMin, endMin);
      var hh = Math.floor(nowMin / 60);
      var mm = nowMin % 60;
      var nowText = (hh < 10 ? '0' : '') + hh + ':' + (mm < 10 ? '0' : '') + mm;
      if (startMin < 0 || endMin < 0) {
        phase.textContent = '白天起止时间格式需为 HH:MM（例如 08:30 / 22:00）';
        phase.className = 'hint strategy-day-phase err';
      } else {
        phase.className = 'hint strategy-day-phase';
        phase.textContent = '当前北京时间 ' + nowText + ' · ' +
          (daytime
            ? ('白天时段（仅种 ≥' + Number(strategyState.dayMin) + ' 分钟长周期作物）')
            : '夜间时段（全量极速冲级）');
      }
    }
    var adopted = strategyAdoptedKey();
    var fastDetail = $('strategyFastDetail');
    if (fastDetail) { fastDetail.hidden = adopted !== 'fast_leveling'; }
    var dayEditor = $('strategyDayEditor');
    if (dayEditor) { dayEditor.hidden = adopted !== 'day_night'; }
    renderStrategyPlans();
    renderStrategyProgressList();
    renderStrategyFast();
    renderStrategyBrush();
    renderStrategyBoard();
    renderFancyEstimate();
    renderStockSyncLabel();
    renderStrategyBatchAlign();
    renderStrategyPixelPresets();
    if ($('strategyPaintHint')) {
      $('strategyPaintHint').textContent = strategyState.paintHint || '';
    }
  }

  function setStrategySaveHint(text, kind) {
    if (!text) { return; }
    // Gate 21L：统一走页面顶部吸顶 Toast，不再在卡片内散落孤立「已保存」文字
    showFarmToast(text, kind);
  }

  function flashStrategySaved() {
    setStrategySaveHint('已自动保存', '');
  }

  function commitStrategyPolicy(patch, opts) {
    opts = opts || {};
    if (!strategyState.data || !patch) { return; }
    if (strategyState.autoSaving) {
      strategyState.autoPending = Object.assign({}, strategyState.autoPending || {}, patch);
      strategyState.autoPendingOpts = opts;
      return;
    }
    strategyState.autoSaving = true;
    api('/api/v1/twin/policy', { method: 'PUT', body: patch }).then(function (r) {
      strategyState.autoSaving = false;
      var d = r.body || {};
      if (r.status < 400 && d.ok) {
        strategyState.previewError = '';
        strategyState.planHint = '';
        strategyState.planHintKind = '';
        if (opts.onSuccess) { opts.onSuccess(d); } else { applyStrategyState(d, false, true); }
        flashStrategySaved();
      } else {
        strategyState.planHint = '保存失败：' + (d.msg || d.error || ('HTTP ' + r.status));
        strategyState.planHintKind = 'err';
        setStrategySaveHint('保存失败', 'err');
        if (opts.onError) { opts.onError(d); } else { renderStrategy(); }
      }
      if (strategyState.autoPending) {
        var next = strategyState.autoPending;
        var nextOpts = strategyState.autoPendingOpts || {};
        strategyState.autoPending = null;
        strategyState.autoPendingOpts = null;
        commitStrategyPolicy(next, nextOpts);
      }
    }).catch(function () {
      strategyState.autoSaving = false;
      setStrategySaveHint('网络异常，未保存', 'err');
      if (strategyState.autoPending) {
        var next = strategyState.autoPending;
        var nextOpts = strategyState.autoPendingOpts || {};
        strategyState.autoPending = null;
        strategyState.autoPendingOpts = null;
        commitStrategyPolicy(next, nextOpts);
      } else if (opts.onError) {
        opts.onError({});
      } else {
        loadStrategy(true);
      }
    });
  }

  function adoptStrategyPlan(key) {
    if (!strategyState.data || strategyState.adopting) { return; }
    var plan = null;
    if (key !== 'single_crop') {
      var plans = strategyState.data.recommended_plans || [];
      for (var i = 0; i < plans.length; i++) {
        if (plans[i] && plans[i].key === key) { plan = plans[i]; break; }
      }
      if (!plan) { return; }
    }
    var patch = key === 'single_crop'
      ? { mode: 'single_crop' }
      : Object.assign({}, plan.policy_patch || {});
    if (!patch.mode) { patch.mode = key; }
    strategyState.adopting = key;
    strategyState.planHint = '';
    strategyState.planHintKind = '';
    if (strategyState.data.policy) { strategyState.data.policy.mode = patch.mode; }
    renderStrategy();
    commitStrategyPolicy(patch, {
      onSuccess: function (d) {
        strategyState.adopting = '';
        applyStrategyState(d, false, true);
      },
      onError: function () {
        strategyState.adopting = '';
        loadStrategy(true);
      }
    });
  }

  function ensureSingleCropMode() {
    if (!strategyState.data || strategyState.adopting) { return; }
    var mode = String((strategyState.data.policy || {}).mode || 'single_crop');
    if (mode === 'single_crop') { return; }
    adoptStrategyPlan('single_crop');
  }

  function scheduleCustomAutoSave(delay) {
    if (strategyState.autoTimer) { clearTimeout(strategyState.autoTimer); }
    strategyState.autoTimer = setTimeout(function () {
      strategyState.autoTimer = null;
      commitStrategyPolicy({
        mode: 'custom_blocks',
        custom_plan: Object.assign({}, strategyState.customPlan)
      });
    }, delay == null ? 500 : delay);
  }

  function syncProgressRowMaxed(row) {
    if (!row) { return; }
    var sel = row.querySelector('[data-progress-tier]');
    if (!sel) { return; }
    var maxTier = Number(row.getAttribute('data-max-tier') || 0);
    var isMaxed = Number(sel.value) >= maxTier;
    var qtyField = row.querySelector('[data-progress-qty-field]');
    var badge = row.querySelector('[data-progress-maxed]');
    if (qtyField) { qtyField.hidden = isMaxed; }
    if (badge) { badge.hidden = !isMaxed; }
    if (isMaxed) {
      var qtyEl = row.querySelector('[data-progress-qty]');
      if (qtyEl) { qtyEl.value = '0'; }
    }
  }

  function scheduleProgressSave(row, delay) {
    if (!row) { return; }
    var code = String(row.getAttribute('data-progress-code') || '');
    if (!code) { return; }
    row.dataset.dirty = '1';
    if (strategyState.progressTimers[code]) {
      clearTimeout(strategyState.progressTimers[code]);
    }
    strategyState.progressTimers[code] = setTimeout(function () {
      delete strategyState.progressTimers[code];
      saveCropProgress(row);
    }, delay == null ? 380 : delay);
  }

  function saveCropProgress(row) {
    if (!row || !row.parentNode) { return; }
    var code = String(row.getAttribute('data-progress-code') || '');
    if (!code) { return; }
    var tierEl = row.querySelector('[data-progress-tier]');
    var qtyEl = row.querySelector('[data-progress-qty]');
    var stockEl = row.querySelector('[data-progress-stock]');
    var reserveEl = row.querySelector('[data-progress-reserve]');
    var reserveActionEl = row.querySelector('[data-progress-reserve-action]');
    var maxTier = Number(row.getAttribute('data-max-tier') || 0);
    var body = { crop_code: code };
    var fail = function (message) {
      strategyState.planHint = message;
      strategyState.planHintKind = 'err';
      setStrategySaveHint(message, 'err');
      renderStrategy();
    };
    if (tierEl && tierEl.value !== '') {
      var tier = parseInt(tierEl.value, 10);
      if (isNaN(tier)) { fail('当前阶数必须是整数'); return; }
      body.current_tier = tier;
      if (maxTier > 0 && tier >= maxTier) {
        body.harvested_qty = 0;
      }
    }
    if (!(body.current_tier && maxTier > 0 && body.current_tier >= maxTier)) {
      if (qtyEl && qtyEl.value !== '' && !qtyEl.hidden) {
        var qty = parseInt(qtyEl.value, 10);
        if (isNaN(qty)) { fail('已培育朵数必须是非负整数'); return; }
        body.harvested_qty = qty;
      }
    }
    if (stockEl && stockEl.value !== '') {
      var stock = parseInt(stockEl.value, 10);
      if (isNaN(stock)) { fail('实时库存必须是非负整数'); return; }
      body.stock_qty = stock;
    }
    if (reserveEl && reserveEl.value !== '') {
      var reserve = parseInt(reserveEl.value, 10);
      if (isNaN(reserve)) { fail('保底数量必须是非负整数'); return; }
      body.reserve_min_qty = reserve;
    }
    if (reserveActionEl && RESERVE_ACTION_LABELS[reserveActionEl.value]) {
      body.reserve_action = reserveActionEl.value;
    }
    var payloadKey = JSON.stringify(body);
    if (row.dataset.dirty !== '1' && strategyState.lastProgressPayload[code] === payloadKey) {
      return;
    }
    if (strategyState.progressBusy[code]) {
      strategyState.progressPending[code] = true;
      return;
    }
    strategyState.progressBusy[code] = true;
    row.classList.add('is-saving');
    api('/api/v1/twin/crop-progress', { method: 'PUT', body: body }).then(function (r) {
      strategyState.progressBusy[code] = false;
      row.classList.remove('is-saving');
      if (strategyState.progressPending[code]) {
        strategyState.progressPending[code] = false;
        saveCropProgress(row);
        return;
      }
      var d = r.body || {};
      if (!d.ok) {
        fail('保存失败：' + (d.msg || d.error || ('HTTP ' + r.status)));
        return;
      }
      strategyState.lastProgressPayload[code] = payloadKey;
      row.dataset.dirty = '';
      flashStrategySaved();
      loadStrategy(true, true);
    }).catch(function () {
      strategyState.progressBusy[code] = false;
      row.classList.remove('is-saving');
      strategyState.progressPending[code] = false;
      fail('网络异常，进度未保存');
    });
  }

  function strategyUnlockedNos() {
    var d = strategyState.data || {};
    return (d.plots || []).filter(function (plot) { return !!plot.is_unlocked; })
      .map(function (plot) { return Number(plot.plot_no); });
  }

  function dayNightPayload() {
    return {
      mode: 'day_night',
      day_start: strategyState.dayStart,
      day_end: strategyState.dayEnd,
      day_min_minutes: Number(strategyState.dayMin) || 120
    };
  }

  function bindStrategyEvents() {
    var suppressBoardClickUntil = 0;
    var suppressBrushClickUntil = 0;
    var dragState = null;
    var ghostEl = null;

    function removeGhost() {
      if (ghostEl && ghostEl.parentNode) { ghostEl.parentNode.removeChild(ghostEl); }
      ghostEl = null;
    }
    function showGhost(code, x, y) {
      removeGhost();
      ghostEl = document.createElement('div');
      ghostEl.className = 'strategy-drag-ghost';
      ghostEl.textContent = code ? strategyCropName(code) : '恢复默认';
      ghostEl.style.left = x + 'px';
      ghostEl.style.top = y + 'px';
      document.body.appendChild(ghostEl);
    }
    function moveGhost(x, y) {
      if (!ghostEl) { return; }
      ghostEl.style.left = x + 'px';
      ghostEl.style.top = y + 'px';
    }
    function cellFromPoint(x, y) {
      var el = document.elementFromPoint(x, y);
      return el && el.closest ? el.closest('#strategyBoard .strategy-cell') : null;
    }
    function clearDragHighlights() {
      Array.prototype.forEach.call(
        document.querySelectorAll('#strategyBoard .strategy-cell.drag-over'),
        function (cell) { cell.classList.remove('drag-over'); });
    }
    function paintPlanCell(no, code) {
      var key = String(no || '');
      if (!key) { return; }
      if (code) { strategyState.customPlan[key] = code; }
      else { delete strategyState.customPlan[key]; }
    }

    /* ---- 拼积木配田：指针拖拽（花种胶囊拖入 / 连续刷涂 / 格间互换） ---- */
    var brushBar = $('strategyBrushBar');
    var board = $('strategyBoard');
    if (brushBar) {
      brushBar.addEventListener('pointerdown', function (ev) {
        if (ev.pointerType === 'mouse' && ev.button !== 0) { return; }
        var pill = ev.target && ev.target.closest ? ev.target.closest('[data-brush-crop]') : null;
        if (!pill) { return; }
        dragState = {
          kind: 'pill', code: String(pill.getAttribute('data-brush-crop') || ''),
          startX: ev.clientX, startY: ev.clientY, moved: false, pointerId: ev.pointerId
        };
      });
    }
    if (board) {
      board.addEventListener('pointerdown', function (ev) {
        if (ev.pointerType === 'mouse' && ev.button !== 0) { return; }
        var cell = ev.target && ev.target.closest ? ev.target.closest('.strategy-cell') : null;
        if (!cell || cell.classList.contains('locked')) { return; }
        var no = String(cell.getAttribute('data-plot-no') || '');
        if (!no) { return; }
        var chosen = String(cell.getAttribute('data-crop-code') || '');
        dragState = {
          kind: 'cell', fromNo: no, fromCode: chosen,
          mode: chosen ? 'swap' : 'paint', code: strategyState.brush,
          visited: [no], startX: ev.clientX, startY: ev.clientY,
          moved: false, pointerId: ev.pointerId
        };
      });
    }
    window.addEventListener('pointermove', function (ev) {
      if (!dragState) { return; }
      if (dragState.pointerId != null && ev.pointerId !== dragState.pointerId) { return; }
      var dx = ev.clientX - dragState.startX;
      var dy = ev.clientY - dragState.startY;
      if (!dragState.moved) {
        if (Math.abs(dx) < 6 && Math.abs(dy) < 6) { return; }
        dragState.moved = true;
        document.body.classList.add('strategy-dragging');
        if (dragState.kind === 'pill') { showGhost(dragState.code, ev.clientX, ev.clientY); }
      }
      if (dragState.kind === 'pill') {
        moveGhost(ev.clientX, ev.clientY);
        if (ev.preventDefault) { ev.preventDefault(); }
        return;
      }
      var cell = cellFromPoint(ev.clientX, ev.clientY);
      if (cell && !cell.classList.contains('locked')) {
        var no = String(cell.getAttribute('data-plot-no') || '');
        if (no && dragState.visited.indexOf(no) < 0) { dragState.visited.push(no); }
        // 从已配田格按下并经过 3 格以上 → 视为连续拖涂（刷子模式）；仅拖到另一格 → 互换
        if (dragState.mode === 'swap' && dragState.visited.length >= 3) {
          dragState.mode = 'paint';
        }
        if (dragState.mode === 'paint') { cell.classList.add('drag-over'); }
      }
      if (ev.preventDefault) { ev.preventDefault(); }
    }, { passive: false });
    window.addEventListener('pointerup', function (ev) {
      if (!dragState) { return; }
      if (dragState.pointerId != null && ev.pointerId !== dragState.pointerId) { return; }
      var st = dragState;
      dragState = null;
      document.body.classList.remove('strategy-dragging');
      removeGhost();
      clearDragHighlights();
      if (!st.moved) { return; }
      var changed = false;
      if (st.kind === 'pill') {
        suppressBrushClickUntil = Date.now() + 350;
        var dropCell = cellFromPoint(ev.clientX, ev.clientY);
        if (!dropCell || dropCell.classList.contains('locked')) { return; }
        var dropNo = String(dropCell.getAttribute('data-plot-no') || '');
        if (!dropNo) { return; }
        var dropCode = String(st.code || '').toUpperCase();
        if (dropCode && !strategyCropInfo(dropCode)) { return; }
        paintPlanCell(dropNo, dropCode);
        strategyState.brush = dropCode;
        strategyState.presetKey = '';
        strategyState.paintHint = dropCode
          ? ('已将 ' + strategyCropName(dropCode) + ' 拖入第 ' + dropNo + ' 号地块')
          : ('第 ' + dropNo + ' 号地块已恢复默认花种');
        changed = true;
      } else if (st.mode === 'swap') {
        suppressBoardClickUntil = Date.now() + 350;
        var swapCell = cellFromPoint(ev.clientX, ev.clientY);
        if (!swapCell || swapCell.classList.contains('locked')) { return; }
        var toNo = String(swapCell.getAttribute('data-plot-no') || '');
        if (!toNo || toNo === st.fromNo) { return; }
        var toCode = String(swapCell.getAttribute('data-crop-code') || '');
        if (toCode) { strategyState.customPlan[String(st.fromNo)] = toCode; }
        else { delete strategyState.customPlan[String(st.fromNo)]; }
        if (st.fromCode) { strategyState.customPlan[String(toNo)] = st.fromCode; }
        else { delete strategyState.customPlan[String(toNo)]; }
        strategyState.presetKey = '';
        strategyState.paintHint = '已互换第 ' + st.fromNo + ' 号与第 ' + toNo + ' 号地块花种';
        changed = true;
      } else if (st.mode === 'paint') {
        suppressBoardClickUntil = Date.now() + 350;
        var brushCode = String(strategyState.brush || '').toUpperCase();
        var targets = (st.visited || []).filter(Boolean);
        if (!targets.length) { return; }
        targets.forEach(function (no) { paintPlanCell(no, brushCode); });
        strategyState.presetKey = '';
        strategyState.paintHint = brushCode
          ? ('已用 ' + strategyCropName(brushCode) + ' 连续拖涂 ' + targets.length + ' 格')
          : ('已恢复 ' + targets.length + ' 格为默认花种');
        changed = true;
      }
      if (changed) {
        renderStrategy();
        scheduleStrategyPreview(140);
      }
    });
    window.addEventListener('pointercancel', function () {
      dragState = null;
      document.body.classList.remove('strategy-dragging');
      removeGhost();
      clearDragHighlights();
    });

    var planGrid = $('strategyPlanGrid');
    if (planGrid) {
      planGrid.addEventListener('click', function (ev) {
        var card = ev.target && ev.target.closest ? ev.target.closest('[data-adopt-plan]') : null;
        if (!card) { return; }
        if (card.id === 'strategySingleCard' &&
            ev.target.closest('select,input,label,button')) {
          return;
        }
        adoptStrategyPlan(card.getAttribute('data-adopt-plan') ||
          card.getAttribute('data-plan-key') || '');
      });
      planGrid.addEventListener('keydown', function (ev) {
        if (ev.key !== 'Enter' && ev.key !== ' ') { return; }
        var tag = (ev.target && ev.target.tagName || '').toUpperCase();
        if (tag === 'SELECT' || tag === 'INPUT' || tag === 'BUTTON') { return; }
        var card = ev.target && ev.target.closest ? ev.target.closest('[data-adopt-plan]') : null;
        if (!card) { return; }
        ev.preventDefault();
        adoptStrategyPlan(card.getAttribute('data-adopt-plan') ||
          card.getAttribute('data-plan-key') || '');
      });
    }
    if ($('strategyProgressList')) {
      $('strategyProgressList').addEventListener('change', function (ev) {
        var row = ev.target && ev.target.closest ? ev.target.closest('.strategy-progress-row') : null;
        if (!row) { return; }
        if (ev.target.closest('[data-progress-tier]')) {
          syncProgressRowMaxed(row);
        }
        scheduleProgressSave(row, 60);
      });
      $('strategyProgressList').addEventListener('input', function (ev) {
        var row = ev.target && ev.target.closest ? ev.target.closest('.strategy-progress-row') : null;
        if (!row || !ev.target.matches || !ev.target.matches('input[type="number"]')) { return; }
        row.dataset.dirty = '1';
        scheduleProgressSave(row, 520);
      });
      $('strategyProgressList').addEventListener('focusout', function (ev) {
        var row = ev.target && ev.target.closest ? ev.target.closest('.strategy-progress-row') : null;
        if (!row) { return; }
        scheduleProgressSave(row, 0);
      });
    }
    if ($('strategyBatchAlign')) {
      $('strategyBatchAlign').addEventListener('change', function () {
        strategyState.batchAlignEnabled = !!this.checked;
        saveStrategyBatchAlign();
      });
    }
    if ($('strategyPixelPresets')) {
      $('strategyPixelPresets').addEventListener('click', function (ev) {
        var del = ev.target && ev.target.closest ? ev.target.closest('[data-fancy-delete]') : null;
        if (del) {
          deleteFancyPreset(del.getAttribute('data-fancy-delete') || '');
          return;
        }
        var custom = ev.target && ev.target.closest ? ev.target.closest('[data-fancy-preset]') : null;
        if (custom) {
          loadCustomPreset(custom.getAttribute('data-fancy-preset') || '');
          return;
        }
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-pixel-preset]') : null;
        if (!btn) { return; }
        loadPixelPreset(btn.getAttribute('data-pixel-preset') || '');
      });
    }
    if ($('fancyPresetSave')) {
      $('fancyPresetSave').addEventListener('click', saveFancyPreset);
    }
    if ($('fancyPresetName')) {
      $('fancyPresetName').addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') { ev.preventDefault(); saveFancyPreset(); }
      });
    }
    if ($('strategyFancyApply')) {
      $('strategyFancyApply').addEventListener('click', applyFancyPlan);
    }
    ACCORDIONS.forEach(function (item) {
      var toggle = $(item.toggle);
      if (toggle) {
        toggle.addEventListener('click', function () { toggleAccordion(item.key); });
      }
    });
    if ($('strategySingleToggle')) {
      $('strategySingleToggle').addEventListener('change', function () {
        if (this.checked) {
          adoptStrategyPlan('single_crop');
          return;
        }
        // 关闭单作物开关且当前生效为单作物 → 自动切到第一套推荐方案（严格互斥）
        if (strategyAdoptedKey() === 'single_crop') {
          var plans = (strategyState.data && strategyState.data.recommended_plans) || [];
          if (plans.length && plans[0] && plans[0].key) {
            adoptStrategyPlan(plans[0].key);
          } else {
            this.checked = true;
          }
        }
      });
    }
    ['strategyDayStart', 'strategyDayEnd'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('input', function () {
        if (id === 'strategyDayStart') { strategyState.dayStart = String(this.value || '').trim(); }
        else { strategyState.dayEnd = String(this.value || '').trim(); }
        renderStrategy();
        scheduleStrategyPreview(260);
      });
      var commit = function () {
        if (id === 'strategyDayStart') { strategyState.dayStart = String(this.value || '').trim(); }
        else { strategyState.dayEnd = String(this.value || '').trim(); }
        if (strategyState.data && strategyState.data.policy) {
          strategyState.data.policy.mode = 'day_night';
        }
        commitStrategyPolicy(dayNightPayload());
      };
      el.addEventListener('change', commit);
      el.addEventListener('blur', commit);
    });
    if ($('strategyDayMin')) {
      $('strategyDayMin').addEventListener('change', function () {
        strategyState.dayMin = Number(this.value) || 120;
        if (strategyState.data && strategyState.data.policy) {
          strategyState.data.policy.mode = 'day_night';
        }
        renderStrategy();
        scheduleStrategyPreview(120);
        commitStrategyPolicy(dayNightPayload());
      });
    }
    if ($('strategyBrushBar')) {
      $('strategyBrushBar').addEventListener('click', function (ev) {
        if (Date.now() < suppressBrushClickUntil) { return; }
        var pill = ev.target && ev.target.closest ? ev.target.closest('[data-brush-crop]') : null;
        if (!pill) { return; }
        strategyPickBrush(pill.getAttribute('data-brush-crop') || '');
      });
    }
    function paintCell(cell) {
      if (!cell || cell.classList.contains('locked')) { return; }
      var no = String(cell.getAttribute('data-plot-no') || '');
      if (!no) { return; }
      strategyState.presetKey = '';
      var brush = strategyState.brush;
      var existing = String((strategyState.customPlan || {})[no] || '').toUpperCase();
      if (existing) {
        // Gate 21L：点击画板中已有作物的地块直接清除该格作物（恢复空/默认）
        delete strategyState.customPlan[no];
        strategyState.paintHint = '已清除第 ' + no + ' 号地块的 ' + strategyCropName(existing);
      } else if (brush) {
        strategyState.customPlan[no] = brush;
        strategyState.paintHint = '第 ' + no + ' 号地块已排布 ' + strategyCropName(brush);
      } else {
        strategyState.paintHint = '请先在花篮选择一种花，或拖拽花种到地块';
      }
      renderStrategy();
      scheduleStrategyPreview(140);
    }
    if ($('strategyBoard')) {
      $('strategyBoard').addEventListener('click', function (ev) {
        if (Date.now() < suppressBoardClickUntil) { return; }
        paintCell(ev.target && ev.target.closest ? ev.target.closest('.strategy-cell') : null);
      });
      $('strategyBoard').addEventListener('keydown', function (ev) {
        if (ev.key !== 'Enter' && ev.key !== ' ') { return; }
        var cell = ev.target && ev.target.closest ? ev.target.closest('.strategy-cell') : null;
        if (!cell || cell.classList.contains('locked')) { return; }
        ev.preventDefault();
        paintCell(cell);
      });
    }
    if ($('strategyFillAll')) {
      $('strategyFillAll').addEventListener('click', function () {
        if (!strategyState.brush) {
          strategyState.paintHint = '请先在画笔栏选择一种花（橡皮擦用于恢复默认）';
          renderStrategy();
          return;
        }
        var brush = strategyState.brush;
        strategyState.presetKey = '';
        strategyUnlockedNos().forEach(function (no) {
          strategyState.customPlan[String(no)] = brush;
        });
        strategyState.paintHint = '已用 ' + strategyCropName(brush) + ' 一键填满全部已解锁地块，点击「应用方案」生效';
        renderStrategy();
        scheduleStrategyPreview(140);
      });
    }
    if ($('strategyClearPlan')) {
      $('strategyClearPlan').addEventListener('click', function () {
        strategyState.customPlan = {};
        strategyState.presetKey = '';
        strategyState.paintHint = '已清空画板，全部已解锁地块将使用默认花种';
        renderStrategy();
        scheduleStrategyPreview(140);
      });
    }
  }

  /* ---------------------------------------------------------------- Gate 22A-v2：好友采集融合卡片 */
  var collectState = {
    status: null, logs: null, page: 1, pageSize: 24,
    saving: false, pending: null, startBusy: false
  };
  var COLLECT_STATUS_TEXT = { ok: '成功', empty: '无可采', skipped: '跳过', error: '异常' };
  var COLLECT_STRATEGY_LABELS = {
    high_star: '高星优先', low_stock: '库存优先', long_cycle: '高耗时优先', fast_cap: '极速满额'
  };

  function collectSyncCheck(id, checked) {
    var el = $(id);
    if (el && document.activeElement !== el) { el.checked = !!checked; }
  }

  function collectSyncValue(id, value) {
    var el = $(id);
    if (el && document.activeElement !== el && String(el.value) !== String(value)) {
      el.value = String(value);
    }
  }

  function fillCollectCrops() {
    var sel = $('collectManualCrop');
    if (!sel) { return; }
    var current = String(sel.value || '');
    sel.innerHTML = '<option value="">请选择已解锁花种</option>';
    (crops || []).forEach(function (c) {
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

  function collectStatusSummary(cfg, quota) {
    var mode = String(cfg.mode_type || 'auto');
    if (mode === 'manual') {
      var targets = Array.isArray(cfg.manual_targets) ? cfg.manual_targets : [];
      return '手动模式 · ' + targets.length + ' 种目标';
    }
    var strategy = COLLECT_STRATEGY_LABELS[String(cfg.auto_strategy || 'high_star')] || '高星优先';
    return strategy + ' · ' + Number(quota.harvested_count || 0) + ' / ' + Number(quota.daily_cap || 200) + ' 朵';
  }

  function renderCollectManual(cfg) {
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

  function renderCollectConfig(cfg) {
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
    if ($('collectModeHint')) {
      $('collectModeHint').textContent = modeType === 'manual'
        ? '仅采清单内未达标花种，全部达标或达到每日上限即安全退园'
        : '自动策略单选生效，手动与自动严格互斥';
    }
    renderCollectManual(cfg);
    collectSyncCheck('collectEnabled', !!cfg.enabled);
    collectSyncCheck('collectAllowWindow', !!cfg.allow_waiting_window);
    collectSyncCheck('collectRecordProfile', !!cfg.record_friend_profile);
    collectSyncCheck('collectSharePlaza', !!cfg.share_friend_to_plaza);
    var shareInput = $('collectSharePlaza');
    if (shareInput) { shareInput.disabled = !cfg.record_friend_profile; }
    var shareRow = $('collectShareRow');
    if (shareRow) { shareRow.classList.toggle('collect-share-disabled', !cfg.record_friend_profile); }
    collectSyncValue('collectDailyCap', cfg.daily_cap == null ? 200 : cfg.daily_cap);
    collectSyncValue('collectMaxVisits', cfg.max_visits_per_run == null ? 15 : cfg.max_visits_per_run);
    collectSyncValue('collectScrollSpeed', cfg.scroll_speed == null ? 600 : cfg.scroll_speed);
    collectSyncValue('collectClickInterval', cfg.click_interval_ms == null ? 250 : cfg.click_interval_ms);
  }

  function renderCollectStatus() {
    var d = collectState.status;
    if (!d || !d.ok) { return; }
    var cfg = d.config || {};
    var quota = d.quota || {};
    var runtime = d.runtime || {};
    var cap = Number(quota.daily_cap || cfg.daily_cap || 200);
    var used = Number(quota.harvested_count || 0);
    var remaining = Number(quota.remaining || 0);
    var visits = Number(quota.visits_count != null ? quota.visits_count : (d.today_visits || 0));
    var pct = cap > 0 ? Math.max(0, Math.min(100, Math.round(used * 100 / cap))) : 0;
    var kinds = Number(d.today_crop_kinds || 0);

    if ($('collectSummary')) { $('collectSummary').textContent = collectStatusSummary(cfg, quota); }
    if ($('collectKpiQuota')) { $('collectKpiQuota').textContent = used + ' / ' + cap; }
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

    var running = !!runtime.running || runtime.state === 'starting' || runtime.state === 'running';
    var toggle = $('collectToggle');
    if (toggle) {
      toggle.textContent = running ? '停止采集' : '开始采集';
      toggle.className = 'btn sm collect-action ' + (running ? 'collect-stop' : 'primary');
      var blocked = !cfg.enabled || (remaining <= 0 && !running);
      toggle.disabled = !!collectState.startBusy || blocked;
      toggle.setAttribute('aria-disabled', toggle.disabled ? 'true' : 'false');
      toggle.title = blocked
        ? (!cfg.enabled ? '已停用好友采集' : '今日已达上限，明日 00:00 自动重置')
        : (running ? '优雅停止本次好友采集' : '立即开始一轮好友采集');
    }
    renderCollectConfig(cfg);
  }

  function loadCollectStatus() {
    return api('/api/v1/collect/status').then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) { return; }
      collectState.status = d;
      renderCollectStatus();
    }).catch(function () { /* 网络抖动保持上次状态 */ });
  }

  function commitCollectConfig(patch) {
    if (!patch || !Object.keys(patch).length) { return; }
    if (collectState.saving) {
      collectState.pending = Object.assign({}, collectState.pending || {}, patch);
      return;
    }
    collectState.saving = true;
    api('/api/v1/collect/config', { method: 'PATCH', body: patch }).then(function (r) {
      collectState.saving = false;
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        showFarmToast('保存失败：' + (d.msg || d.error || ('HTTP ' + r.status)), 'err');
        loadCollectStatus();
      } else {
        if (collectState.status) {
          collectState.status.config = d.config || collectState.status.config;
        }
        showFarmToast('已自动保存');
        renderCollectStatus();
      }
      if (collectState.pending) {
        var next = collectState.pending;
        collectState.pending = null;
        commitCollectConfig(next);
      }
    }).catch(function () {
      collectState.saving = false;
      showFarmToast('网络异常，配置未保存', 'err');
      if (collectState.pending) {
        var next = collectState.pending;
        collectState.pending = null;
        commitCollectConfig(next);
      }
    });
  }

  function collectIntValue(id) {
    var el = $(id);
    if (!el) { return NaN; }
    var raw = String(el.value == null ? '' : el.value).trim();
    var value = parseInt(raw, 10);
    return (raw === '' || isNaN(value) || String(value) !== raw) ? NaN : value;
  }

  function toggleCollect() {
    if (collectState.startBusy) { return; }
    var runtime = (collectState.status && collectState.status.runtime) || {};
    var running = !!runtime.running || runtime.state === 'starting' || runtime.state === 'running';
    var path = running ? '/api/v1/collect/stop' : '/api/v1/collect/start';
    collectState.startBusy = true;
    if ($('collectToggle')) { $('collectToggle').disabled = true; }
    api(path, { method: 'POST', body: {} }).then(function (r) {
      collectState.startBusy = false;
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) {
        showFarmToast('操作失败：' + (d.msg || d.error || ('HTTP ' + r.status)), 'err');
      } else {
        var msg = d.message || (d.reason ? String(d.reason) : '');
        showFarmToast(msg || (running ? '已停止好友采集' : '已开始好友采集'),
          d.started === false ? 'warn' : '');
      }
      return loadCollectStatus();
    }).catch(function () {
      collectState.startBusy = false;
      showFarmToast('网络异常，操作未提交', 'err');
      loadCollectStatus();
    });
  }

  function collectFmtDuration(value) {
    var seconds = Number(value || 0);
    if (!isFinite(seconds) || seconds <= 0) { return '—'; }
    if (seconds < 60) { return seconds.toFixed(seconds < 10 ? 1 : 0) + ' 秒'; }
    var mins = Math.floor(seconds / 60);
    var rest = Math.round(seconds % 60);
    return mins + ' 分 ' + rest + ' 秒';
  }

  function collectFmtTime(value) {
    var text = String(value || '');
    var m = /T(\d{2}:\d{2}:\d{2})/.exec(text);
    if (m) { return m[1]; }
    var m2 = /(\d{2}:\d{2}:\d{2})/.exec(text);
    return m2 ? m2[1] : (text || '—');
  }

  function renderCollectLogs() {
    var d = collectState.logs;
    var host = $('collectLogsBody');
    if (!host) { return; }
    if ($('collectLogsFoldLabel')) {
      var total = (d && d.ok) ? Number(d.total || 0) : 0;
      $('collectLogsFoldLabel').textContent = '查看今日采集流水（共 ' + total + ' 条）';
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
        '<p class="hint">开始采集后，每次拜访好友的收获、耗时与状态会展示在这里。</p></div>';
    } else {
      host.innerHTML = logs.map(function (item) {
        var star = item.friend_star == null ? '' :
          '<span class="collect-star-badge mono">★ ' + escHtml(item.friend_star) + '</span>';
        var statusText = COLLECT_STATUS_TEXT[item.status] || item.status || '成功';
        var statusCls = 'collect-log-status status-' + escHtml(item.status || 'ok');
        return '<div class="collect-log-row" role="listitem">' +
          '<span class="collect-log-time mono">' + escHtml(collectFmtTime(item.created_at)) + '</span>' +
          '<span class="collect-log-friend"><span class="collect-log-name">' +
            escHtml(item.friend_name || '未命名好友') + '</span>' + star + '</span>' +
          '<span class="collect-log-count mono">' + Number(item.harvested_count || 0) + ' 朵</span>' +
          '<span class="collect-log-duration mono">' + escHtml(collectFmtDuration(item.duration_sec)) + '</span>' +
          '<span class="' + statusCls + '">' + escHtml(statusText) + '</span>' +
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

  function loadCollectLogs(page) {
    if (page != null) { collectState.page = Math.max(1, Number(page) || 1); }
    var query = '?page=' + encodeURIComponent(String(collectState.page)) +
      '&page_size=' + encodeURIComponent(String(collectState.pageSize));
    return api('/api/v1/collect/logs' + query).then(function (r) {
      var d = r.body || {};
      if (r.status >= 400 || !d.ok) { return; }
      collectState.logs = d;
      if (d.page) { collectState.page = Number(d.page); }
      renderCollectLogs();
    }).catch(function () { /* 保持上一次流水 */ });
  }

  function addCollectManualTarget() {
    var sel = $('collectManualCrop');
    var qtyEl = $('collectManualQty');
    if (!sel || !qtyEl) { return; }
    var code = String(sel.value || '');
    if (!code) {
      showFarmToast('请先选择花种', 'err');
      return;
    }
    var opt = sel.options[sel.selectedIndex];
    var name = opt && opt.dataset ? String(opt.dataset.name || '') : '';
    var qty = collectIntValue('collectManualQty');
    if (isNaN(qty) || qty < 1 || qty > 200) {
      showFarmToast('目标朵数请输入 1~200 的整数', 'err');
      return;
    }
    var cfg = (collectState.status && collectState.status.config) || {};
    var targets = Array.isArray(cfg.manual_targets) ? cfg.manual_targets.slice() : [];
    for (var i = 0; i < targets.length; i++) {
      if (String(targets[i].crop_code) === code) {
        showFarmToast('该花种已在目标清单中', 'err');
        return;
      }
    }
    if (targets.length >= 15) {
      showFarmToast('手动目标清单最多 15 项', 'err');
      return;
    }
    targets.push({ crop_code: code, crop_name: name || code, target_qty: qty });
    cfg.manual_targets = targets;
    if (collectState.status) { collectState.status.config = cfg; }
    renderCollectStatus();
    commitCollectConfig({ manual_targets: targets });
  }

  function bindCollectEvents() {
    if ($('collectToggle')) { $('collectToggle').addEventListener('click', toggleCollect); }
    var seg = $('collectModeTypeSeg');
    if (seg) {
      seg.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-collect-mode-type]') : null;
        if (!btn) { return; }
        var mode = btn.getAttribute('data-collect-mode-type') || '';
        if (!mode) { return; }
        if (collectState.status && collectState.status.config) {
          collectState.status.config.mode_type = mode;
        }
        renderCollectStatus();
        commitCollectConfig({ mode_type: mode });
      });
    }
    var strategies = $('collectAutoStrategies');
    if (strategies) {
      strategies.addEventListener('click', function (ev) {
        var card = ev.target && ev.target.closest ? ev.target.closest('[data-collect-strategy]') : null;
        if (!card) { return; }
        var strategy = card.getAttribute('data-collect-strategy') || '';
        if (!strategy) { return; }
        if (collectState.status && collectState.status.config) {
          collectState.status.config.auto_strategy = strategy;
        }
        renderCollectStatus();
        commitCollectConfig({ auto_strategy: strategy });
      });
    }
    if ($('collectManualAdd')) { $('collectManualAdd').addEventListener('click', addCollectManualTarget); }
    if ($('collectManualList')) {
      $('collectManualList').addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-collect-remove]') : null;
        if (!btn) { return; }
        var code = btn.getAttribute('data-collect-remove') || '';
        var cfg = (collectState.status && collectState.status.config) || {};
        var targets = (Array.isArray(cfg.manual_targets) ? cfg.manual_targets : []).filter(function (item) {
          return String(item.crop_code) !== code;
        });
        cfg.manual_targets = targets;
        if (collectState.status) { collectState.status.config = cfg; }
        renderCollectStatus();
        commitCollectConfig({ manual_targets: targets });
      });
    }
    [['collectEnabled', 'enabled'], ['collectAllowWindow', 'allow_waiting_window'],
     ['collectRecordProfile', 'record_friend_profile'], ['collectSharePlaza', 'share_friend_to_plaza']
    ].forEach(function (pair) {
      var el = $(pair[0]);
      if (!el) { return; }
      el.addEventListener('change', function () {
        var patch = {};
        patch[pair[1]] = !!el.checked;
        if (pair[1] === 'record_friend_profile' && !el.checked) {
          patch.share_friend_to_plaza = false;
          var cfg = (collectState.status && collectState.status.config) || {};
          cfg.share_friend_to_plaza = false;
          if (collectState.status) { collectState.status.config = cfg; }
          renderCollectStatus();
        }
        commitCollectConfig(patch);
      });
    });
    [['collectDailyCap', 'daily_cap', 1, 200, 200],
     ['collectMaxVisits', 'max_visits_per_run', 1, 100, 15],
     ['collectScrollSpeed', 'scroll_speed', 100, 2000, 600],
     ['collectClickInterval', 'click_interval_ms', 50, 3000, 250]
    ].forEach(function (spec) {
      var el = $(spec[0]);
      if (!el) { return; }
      var checkAndSave = function () {
        var value = collectIntValue(spec[0]);
        if (isNaN(value) || value < spec[2] || value > spec[3]) {
          showFarmToast('请输入 ' + spec[2] + '~' + spec[3] + ' 的整数', 'err');
          var cfg = (collectState.status && collectState.status.config) || {};
          el.value = String(cfg[spec[1]] == null ? spec[4] : cfg[spec[1]]);
          return;
        }
        var patch = {};
        patch[spec[1]] = value;
        commitCollectConfig(patch);
      };
      el.addEventListener('change', checkAndSave);
      el.addEventListener('blur', checkAndSave);
    });
    if ($('collectPagePrev')) {
      $('collectPagePrev').addEventListener('click', function () { loadCollectLogs(collectState.page - 1); });
    }
    if ($('collectPageNext')) {
      $('collectPageNext').addEventListener('click', function () { loadCollectLogs(collectState.page + 1); });
    }
  }

  /* ---------------------------------------------------------------- 初始化 */
  document.addEventListener('DOMContentLoaded', function () {
    $('f-crop').addEventListener('change', onCropChange);
    // Gate 14G/19B：作物列表与成熟时间统一来自样本字典，此处只绑定种植参数输入
    ['f-minutes', 'f-interval', 'f-scroll', 'f-order-scroll', 'f-order-interval'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        save();
        if (id === 'f-minutes') {
          ensureSingleCropMode();
          renderStrategySummary();
        }
      });
      el.addEventListener('blur', function () {
        save();
        if (id === 'f-minutes') {
          ensureSingleCropMode();
          renderStrategySummary();
        }
      });
    });
    ['o-device-batch', 'o-auto-open', 'o-auto-recover', 'o-close-star',
     'o-slow-mode', 'o-order-auto', 'o-grid-beta', 'o-cloud-vlm'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        // Gate 12A：被禁用的云端视觉开关不触发保存
        if (el.disabled) { return; }
        save();
        if (id === 'o-close-star') { paintCloseStarHint(); }
      });
    });
    paintCloseStarHint();
    applyVlmGate(false);

    $('btn-toggle').addEventListener('click', toggleRun);
    if ($('gameProfileBody')) {
      $('gameProfileBody').addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('[data-copy-star-id]') : null;
        if (btn) { copyStarId(); }
      });
    }
    if ($('profileSharePlaza')) {
      $('profileSharePlaza').addEventListener('change', function () {
        saveProfileShare(this.checked);
      });
    }
    if ($('plotTwinSyncBtn')) {
      $('plotTwinSyncBtn').addEventListener('click', markPlotSync);
    }

    applyGate();
    paintLive(null);
    pollStatus();
    pollOrderTwin();
    pollPlotTwin();
    loadGameProfile();
    bindStrategyEvents();
    loadStrategy();
    loadFancyPresets();
    bindCollectEvents();
    loadCollectStatus();
    loadCollectLogs(1);
    setInterval(function () {
      if (!document.hidden) { loadCollectStatus(); }
    }, 5000);
    setInterval(function () {
      if (!document.hidden) { loadCollectLogs(); }
    }, 15000);
    setInterval(function () {
      if (!document.hidden) { pollStatus(); }
    }, 3000);
    setInterval(function () {
      if (!document.hidden) { renderLiveCountdown(); }
    }, 1000);
    setInterval(function () {
      if (!document.hidden) { pollOrderTwin(); }
    }, 10000);
    setInterval(function () {
      if (!document.hidden && orderTwinState.data) { renderOrderTwin(); }
    }, 1000);
    setInterval(function () {
      if (!document.hidden) { pollPlotTwin(); }
    }, 10000);
    setInterval(function () {
      if (!document.hidden && plotTwinState.data) { renderPlotTwin(); }
    }, 1000);
    setInterval(function () {
      if (!document.hidden) { loadGameProfile(); }
    }, 15000);
    // Gate 21K：定期同步孪生/进度变化并实时重算极速冲级（编辑输入框或保存中暂不打断）
    setInterval(function () {
      if (document.hidden || strategyState.autoSaving || strategyState.adopting) { return; }
      if (activeElementIsInput()) { return; }
      loadStrategy(true, true);
    }, 30000);
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) { return; }
      pollStatus();
      pollOrderTwin();
      pollPlotTwin();
      loadGameProfile();
      loadStrategy(true, true);
      loadCollectStatus();
      loadCollectLogs();
      // Gate 19B：在「样本与识别」新增/修改作物后切回本页，立即刷新下拉列表
      loadSchema();
    });

    api('/api/v1/meta').then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      applyVlmGate(!!r.body.cloud_vlm_ready);
    }).catch(function () {});
    loadSchema().then(function () {
      loadConfig().then(function () {
        openStream();
        paintCloseStarHint();
      });
    });
  });
})();
