/* 自动种植控制台：对接 main 分支真实配置与动作。 */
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
  var customLabel = '自定义作物';
  var sse = null;
  var logLines = [];
  var logPaused = false;

  function $(id) { return document.getElementById(id); }

  function api(path, opt) {
    opt = opt || {};
    return fetch(path, {
      method: opt.method || 'GET',
      headers: Object.assign({ 'Content-Type': 'application/json' }, opt.headers || {}),
      body: opt.body ? JSON.stringify(opt.body) : undefined,
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().then(function (b) { return { status: r.status, body: b }; });
    });
  }

  function toast(text) {
    var el = $('live');
    if (el) { el.textContent = text; }
  }

  function appendLog(text, kind, time) {
    var stamp = time || new Date().toLocaleTimeString('zh-CN',
      { hour12: false, timeZone: 'Asia/Shanghai' });
    logLines.push({ t: stamp, text: text, kind: kind || '' });
    if (logLines.length > 500) { logLines = logLines.slice(-500); }
    if (!logPaused) { renderLogs(); }
  }

  function renderLogs() {
    var host = $('logs');
    if (!host) { return; }
    host.innerHTML = logLines.map(function (l) {
      var cls = l.kind || (/error|失败|异常/i.test(l.text) ? 'err' : (/warn|警告/i.test(l.text) ? 'warn' : ''));
      return '<span class="time">' + l.t + '</span> <span class="' + cls + '">'
        + esc(l.text) + '</span>';
    }).join('\n');
    host.scrollTop = host.scrollHeight;
  }

  function esc(t) {
    return String(t).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /* ---------------------------------------------------------------- 作物下拉 */
  function fillCrops(list, custom) {
    crops = list || [];
    customLabel = custom || '自定义作物';
    var sel = $('f-crop');
    sel.innerHTML = '<option value="">请选择作物</option>';
    crops.forEach(function (c) {
      var o = document.createElement('option');
      o.value = c.name;
      o.textContent = c.name + '（' + c.minutes + ' 分钟）';
      o.dataset.minutes = c.minutes;
      sel.appendChild(o);
    });
    var co = document.createElement('option');
    co.value = customLabel;
    co.textContent = customLabel;
    sel.appendChild(co);
  }

  function minutesFor(name) {
    if (!name) { return 0; }
    if (cropMinutes && Object.prototype.hasOwnProperty.call(cropMinutes, name)) {
      return parseInt(cropMinutes[name], 10) || 0;
    }
    for (var i = 0; i < crops.length; i++) {
      if (crops[i].name === name) { return parseInt(crops[i].minutes, 10) || 0; }
    }
    if (name === customLabel) { return 60; }
    return 0;
  }

  function onCropChange() {
    var sel = $('f-crop');
    var opt = sel.options[sel.selectedIndex];
    if (!opt || !opt.value) { return; }
    // 切换循环作物自动加载默认成熟分钟（消费后端 crop_minutes，绝不留 0）
    var def = minutesFor(opt.value);
    if (def > 0) {
      $('f-minutes').value = def;
    }
    var isCustom = opt.value === customLabel;
    $('f-custom').disabled = !isCustom;
    if (isCustom) { $('f-custom').focus(); }
    save();
  }

  /* ---------------------------------------------------------------- 表单读写 */
  function fillForm(v) {
    $('f-crop').value = v.crop || '';
    var minutes = parseInt(v.minutes, 10) || 0;
    if (minutes <= 0 && v.crop) {
      minutes = minutesFor(v.crop);
    }
    $('f-minutes').value = minutes > 0 ? minutes : '';
    $('f-interval').value = v.click_interval_ms || 600;
    $('f-scroll').value = v.seedbar_scroll_speed || 600;
    $('f-order-scroll').value = v.order_scroll_speed || 500;
    $('f-order-interval').value = v.order_interval_ms || 600;
    $('o-order-auto').checked = v.order_auto_submit !== false;
    $('f-custom').value = v.custom_name || '';
    $('f-custom').disabled = (v.crop !== customLabel);
    $('o-device-batch').checked = v.device_batch !== false;
    $('o-auto-open').checked = v.auto_open !== false;
    $('o-auto-recover').checked = v.auto_recover !== false;
    $('o-close-star').checked = !!v.close_star_after_planting;
    $('o-slow-mode').checked = !!v.slow_mode;
    setRunning(!!v.running);
    $('seed-state').textContent = v.crop ? (v.crop === customLabel ? (v.custom_name || customLabel) : v.crop) : '请选择作物';
  }

  function readForm() {
    return {
      crop: $('f-crop').value || '',
      minutes: num('f-minutes', 0),
      click_interval_ms: num('f-interval', 600),
      seedbar_scroll_speed: num('f-scroll', 600),
      order_scroll_speed: num('f-order-scroll', 500),
      order_interval_ms: num('f-order-interval', 600),
      order_auto_submit: $('o-order-auto').checked,
      custom_name: $('f-custom').value.trim(),
      device_batch: $('o-device-batch').checked,
      auto_open: $('o-auto-open').checked,
      auto_recover: $('o-auto-recover').checked,
      close_star_after_planting: $('o-close-star').checked,
      slow_mode: $('o-slow-mode').checked
    };
  }

  function num(id, fallback) {
    var v = parseInt($(id).value, 10);
    return isNaN(v) ? fallback : v;
  }

  function setRunning(running) {
    var btn = $('btn-toggle');
    if (btn) {
      btn.textContent = running ? '停止种植' : '开始种植';
      btn.className = 'btn start' + (running ? ' running' : '');
      btn.dataset.running = running ? '1' : '0';
    }
    var badge = $('task-badge');
    if (badge) {
      badge.textContent = running ? '运行中' : '未运行';
      badge.className = 'badge ' + (running ? 'online' : 'waiting');
    }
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
          toast('已被其它端更新，已同步最新设置');
          loadConfig();
          return;
        }
        if (!r.body || !r.body.ok) { toast('保存失败'); return; }
        revision = r.body.config.revision;
        toast('配置已保存');
      });
    };
    if (immediate) { run(); } else { saveTimer = setTimeout(run, 400); }
  }

  /* ---------------------------------------------------------------- 加载 */
  function loadSchema() {
    return api('/api/v1/farm/schema').then(function (r) {
      if (r.body && r.body.ok) { fillCrops(r.body.crops, r.body.custom); }
    });
  }

  function loadConfig() {
    return api('/api/v1/config/' + MODULE).then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      revision = r.body.config.revision;
      if (r.body.crop_minutes && typeof r.body.crop_minutes === 'object') {
        cropMinutes = r.body.crop_minutes;
      }
      if (Array.isArray(r.body.crops) && r.body.crops.length > 0 && crops.length === 0) {
        fillCrops(r.body.crops, customLabel);
      }
      fillForm(r.body.config.value || {});
    });
  }

  /* ---------------------------------------------------------------- 动作 */
  function toggleRun() {
    var running = $('btn-toggle').dataset.running === '1';
    var action = running ? 'stop' : 'start';
    api('/api/v1/task/' + action, { method: 'POST', body: {} }).then(function (r) {
      if (r.body && r.body.ok) {
        setRunning(!running);
        appendLog((running ? '已请求停止种植' : '已请求开始种植'), 'warn');
      } else {
        appendLog((r.body && r.body.error) || '操作失败', 'err');
      }
    });
  }

  function redetect() {
    // 先走 main 原生自动检测；失败则自动进入四角手动校准
    appendLog('正在重新检测地块…');
    api('/api/v1/farm/detect', { method: 'POST', body: {} }).then(function (r) {
      if (r.body && r.body.ok) {
        appendLog('自动检测完成：' + JSON.stringify(r.body.report));
        var g = (r.body.report || {}).garden || {};
        if (g.found) { return; }
      } else {
        appendLog('自动检测未成功：' + ((r.body && r.body.error) || '未知'), 'warn');
      }
      appendLog('自动检测未确认地块，转入手动标记四角', 'warn');
      if (window.SfaCalibrate) { window.SfaCalibrate.corners(); }
    });
  }

  function resumeCurrent() {
    // 上游 v0.2.55 已用 farm_pending.json 自动续跑，无需再写 resume_current_garden 键。
    // 这里只保存当前表单，下一次启动会按 pending 记录自动确认当前花园状态。
    save(true);
    appendLog('已保存当前配置；存在待确认批次时，下次启动会自动按当前花园状态继续');
  }

  function countOrders() {
    appendLog('正在清点花园订单…');
    api('/api/v1/orders/count', { method: 'POST', body: {} }).then(function (r) {
      if (r.body && r.body.ok) {
        $('order-state').textContent = r.body.queued ? '已排队，等待当前操作结束' : '清点中…';
        appendLog(r.body.msg || '已触发清点，结果将在日志中回报', 'warn');
      } else {
        appendLog((r.body && (r.body.msg || r.body.error)) || '清点请求失败', 'err');
      }
    });
  }

  function captureSeed() {
    if (!window.SfaCalibrate) {
      appendLog('校准模块未加载，请刷新页面', 'err');
      return;
    }
    appendLog('正在截取手机作物栏…');
    window.SfaCalibrate.seed();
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
          var from = d.source === 'app' ? '手机端' : '网页端';
          toast(d.source === 'app' ? '已同步手机端最新设置' : '已同步网页端最新设置');
          appendLog('配置已由' + from + '更新（rev ' + revision + '）', 'warn');
        }
      } catch (e) { /* 心跳帧 */ }
    };
  }

  /* ---------------------------------------------------------------- 日志轮询 */
  function pollLogs(cursor) {
    api('/api/v1/logs?cursor=' + cursor).then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      (r.body.lines || []).forEach(function (l) { appendLog(l.text || '', '', l.time); });
      if (r.body.cursor) { pollLogs(r.body.cursor); }
    });
  }

  /* ---------------------------------------------------------------- 初始化 */
  document.addEventListener('DOMContentLoaded', function () {
    $('f-crop').addEventListener('change', onCropChange);
    ['f-minutes', 'f-interval', 'f-scroll', 'f-order-scroll', 'f-order-interval',
     'f-custom'].forEach(function (id) {
      $(id).addEventListener('change', function () { save(); });
    });
    ['o-device-batch', 'o-auto-open', 'o-auto-recover', 'o-close-star',
     'o-slow-mode', 'o-order-auto'].forEach(function (id) {
      $(id).addEventListener('change', function () { save(); });
    });

    $('btn-toggle').addEventListener('click', toggleRun);
    $('btn-redetect').addEventListener('click', redetect);
    $('btn-resume').addEventListener('click', resumeCurrent);
    $('btn-count-orders').addEventListener('click', countOrders);
    $('btn-capture').addEventListener('click', captureSeed);
    $('btn-view-seed').addEventListener('click', function () {
      if (window.SfaCalibrate) { window.SfaCalibrate.previews(); }
    });

    $('btn-log-toggle').addEventListener('click', function () {
      logPaused = !logPaused;
      this.textContent = logPaused ? '恢复滚动' : '暂停滚动';
      if (!logPaused) { renderLogs(); }
    });
    $('btn-log-clear').addEventListener('click', function () {
      logLines = []; renderLogs();
    });

    loadSchema().then(function () {
      loadConfig().then(function () {
        openStream();
        pollLogs(0);
        if (window.SfaCalibrate) { window.SfaCalibrate.refreshSeedStatus(); }
      });
    });
  });
})();
