/* 自动种植控制台：配置读写 + SSE 实时同步 + 地块矩阵渲染 + 指标轮询。 */
(function () {
  'use strict';

  var MODULE = 'farm';
  var revision = 0;
  var sse = null;
  var logLines = [];
  var logPaused = false;
  var metricsTimer = null;

  function $(id) { return document.getElementById(id); }

  function api(path, options) {
    options = options || {};
    return fetch(path, {
      method: options.method || 'GET',
      headers: Object.assign({ 'Content-Type': 'application/json' }, options.headers || {}),
      body: options.body ? JSON.stringify(options.body) : undefined,
      credentials: 'same-origin'
    }).then(function (resp) {
      return resp.json().then(function (body) { return { status: resp.status, body: body }; });
    });
  }

  function fmtCountdown(seconds) {
    if (!seconds || seconds <= 0) { return '—'; }
    var h = Math.floor(seconds / 3600);
    var m = Math.floor((seconds % 3600) / 60);
    var s = seconds % 60;
    if (h > 0) { return h + 'h ' + String(m).padStart(2, '0') + 'm'; }
    if (m > 0) { return m + 'm ' + String(s).padStart(2, '0') + 's'; }
    return s + 's';
  }

  /* ---------------------------------------------------------------- 地块矩阵 */
  function renderPlots(plots) {
    var host = $('plots');
    if (!host) { return; }
    if (!plots || !plots.length) {
      // 首帧无数据时先铺 24 个占位，避免布局跳动
      plots = [];
      for (var i = 1; i <= 24; i++) {
        plots.push({ index: i, crop: '', mature: false, empty: true, countdown_seconds: 0 });
      }
    }
    var html = '';
    plots.forEach(function (p) {
      var cls = 'plot';
      if (p.mature) { cls += ' mature'; }
      else if (p.empty) { cls += ' empty'; }
      var crop = p.empty ? '空地' : (p.crop || '—');
      var cd = p.mature ? '可收获' : fmtCountdown(p.countdown_seconds);
      // 进度条：成熟 100%，否则按倒计时估算
      var pct = p.mature ? 100 : (p.empty ? 0 : Math.min(96, Math.max(4, 100 - Math.min(100, (p.countdown_seconds || 0) / 60))));
      html += '<div class="' + cls + '">'
        + '<span class="no">#' + String(p.index).padStart(2, '0') + '</span>'
        + '<span class="crop">' + escapeHtml(crop) + '</span>'
        + '<span class="cd">' + cd + '</span>'
        + '<span class="bar"><i style="width:' + pct + '%"></i></span>'
        + '</div>';
    });
    host.innerHTML = html;
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  /* ---------------------------------------------------------------- 表单 */
  function fillForm(value) {
    $('f-enabled').checked = !!value.enabled;
    $('f-enabled-label').textContent = value.enabled ? '已开启' : '已关闭';
    $('f-crop').value = value.crop || '';
    $('f-maturity').value = value.maturity_minutes || 120;
    $('f-batch').value = value.batch_size || 24;
    $('f-harvest').checked = value.auto_harvest !== false;
    $('f-sow').checked = value.auto_sow !== false;
    $('f-awake').checked = !!value.keep_screen_awake;
  }

  function readForm() {
    return {
      enabled: $('f-enabled').checked,
      crop: ($('f-crop').value || '').trim() || '向日葵',
      maturity_minutes: Math.max(1, Math.min(1440, parseInt($('f-maturity').value, 10) || 120)),
      batch_size: Math.max(1, Math.min(24, parseInt($('f-batch').value, 10) || 24)),
      auto_harvest: $('f-harvest').checked,
      auto_sow: $('f-sow').checked,
      keep_screen_awake: $('f-awake').checked
    };
  }

  function setSaveState(text, cls) {
    var el = $('save-state');
    if (!el) { return; }
    el.textContent = text;
    el.className = 'badge' + (cls ? ' ' + cls : '');
  }

  /* ---------------------------------------------------------------- 加载 */
  function loadConfig() {
    return api('/api/v1/config/' + MODULE).then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      revision = r.body.config.revision;
      fillForm(r.body.config.value || {});
      $('rev-badge').textContent = 'rev ' + revision;
      setSaveState('已同步', 'ok');
    });
  }

  function loadMetrics() {
    return api('/api/v1/metrics').then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      var m = r.body;
      var tunnel = $('m-tunnel');
      tunnel.textContent = m.tunnel_online ? '在线' : '离线';
      tunnel.className = 'v ' + (m.tunnel_online ? 'ok' : 'off');
      $('m-online').textContent = m.online_devices;
      $('m-parallel').textContent = m.parallel + ' / ' + m.parallel_max;
      $('m-action').textContent = m.current_action || '空闲';
      var enabled = $('m-enabled');
      enabled.textContent = m.farm_enabled ? '已开启' : '已关闭';
      enabled.className = 'v ' + (m.farm_enabled ? 'gold' : 'off');
      if (typeof m.farm_revision === 'number' && m.farm_revision !== revision) {
        // 另一端改了配置：拉一次保持一致
        loadConfig();
      }
    });
  }

  /* ---------------------------------------------------------------- 保存 */
  function save() {
    setSaveState('保存中…');
    api('/api/v1/config/' + MODULE, {
      method: 'PUT',
      body: { value: readForm(), expected_revision: revision, source: 'web' }
    }).then(function (r) {
      if (r.status === 409) {
        var cur = r.body.current_revision;
        $('conflict-hint').textContent = '已被其它端修改（当前 rev ' + cur + '），已刷新';
        $('conflict-hint').className = 'badge danger';
        loadConfig();
        return;
      }
      if (!r.body.ok) {
        setSaveState('保存失败', 'danger');
        return;
      }
      revision = r.body.config.revision;
      $('rev-badge').textContent = 'rev ' + revision;
      setSaveState('已保存', 'ok');
      $('conflict-hint').textContent = '';
      loadMetrics();
    });
  }

  /* ---------------------------------------------------------------- 任务控制 */
  function taskAction(name, label) {
    api('/api/v1/task/' + name, { method: 'POST', body: {} }).then(function (r) {
      appendLog('[' + label + '] ' + (r.body && r.body.ok ? '已下发' : '失败'));
      loadMetrics();
    });
  }

  /* ---------------------------------------------------------------- 日志 */
  function appendLog(text) {
    logLines.push({ t: new Date().toLocaleTimeString('zh-CN', { hour12: false }), text: text });
    if (logLines.length > 400) { logLines = logLines.slice(-400); }
    if (!logPaused) { renderLogs(); }
  }

  function renderLogs() {
    var host = $('logs');
    if (!host) { return; }
    host.innerHTML = logLines.map(function (line) {
      var cls = /error|失败|异常/i.test(line.text) ? 'err'
        : (/warn|警告/i.test(line.text) ? 'warn' : '');
      return '<span class="time">' + line.t + '</span> <span class="' + cls + '">'
        + escapeHtml(line.text) + '</span>';
    }).join('\n');
    host.scrollTop = host.scrollHeight;
  }

  function pollLogs(cursor) {
    api('/api/v1/logs?cursor=' + cursor).then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      var lines = r.body.lines || [];
      lines.forEach(function (item) {
        appendLog(item.text || '');
      });
      if (r.body.cursor) { pollLogs(r.body.cursor); }
    });
  }

  /* ---------------------------------------------------------------- SSE */
  function openStream() {
    if (sse) { sse.close(); }
    sse = new EventSource('/api/v1/config/' + MODULE + '/stream');
    sse.onmessage = function (ev) {
      try {
        var data = JSON.parse(ev.data);
        if (data.revision && data.revision > revision) {
          revision = data.revision;
          fillForm(data.value || {});
          $('rev-badge').textContent = 'rev ' + revision;
          setSaveState('已同步', 'ok');
          appendLog('配置已由其它端更新（rev ' + revision + '）');
        }
      } catch (e) { /* 忽略心跳等非 JSON 帧 */ }
    };
    sse.onerror = function () {
      // 浏览器会自动重连，这里只记录
      appendLog('实时同步断开，正在重连…');
    };
  }

  /* ---------------------------------------------------------------- 初始化 */
  document.addEventListener('DOMContentLoaded', function () {
    $('f-enabled').addEventListener('change', function () {
      $('f-enabled-label').textContent = this.checked ? '已开启' : '已关闭';
    });
    $('btn-save').addEventListener('click', save);
    $('btn-start').addEventListener('click', function () { taskAction('start', '启动'); });
    $('btn-stop').addEventListener('click', function () { taskAction('stop', '停止'); });
    $('btn-restart').addEventListener('click', function () { taskAction('restart', '重启'); });

    $('btn-log-toggle').addEventListener('click', function () {
      logPaused = !logPaused;
      this.textContent = logPaused ? '恢复滚动' : '暂停滚动';
      if (!logPaused) { renderLogs(); }
    });
    $('btn-log-clear').addEventListener('click', function () {
      logLines = [];
      renderLogs();
    });

    renderPlots(null);
    loadConfig().then(function () {
      loadMetrics();
      openStream();
      pollLogs(0);
      metricsTimer = setInterval(loadMetrics, 5000);
    });

    // 顶部看板的"当前操作"由服务端任务态驱动，这里只做展示层刷新
    setInterval(function () {
      api('/api/v1/metrics').then(function (r) {
        if (!r.body || !r.body.ok) { return; }
        var plots = r.body.plots;
        if (plots && plots.length) { renderPlots(plots); }
      });
    }, 8000);
  });
})();
