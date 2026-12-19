/* 连接页：任务状态三栏 + 服务端实时监测（/api/v1/metrics 单一真相源）。
 * 外置脚本，遵守 CSP script-src 'self'；仅页面可见时轮询，切后台/隐藏立即停表。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var panel = $('monitorPanel');
  var canvas = $('monCanvas');
  if (!panel || !canvas) { return; }

  var ctx = canvas.getContext('2d');
  var timer = null;
  var tickTimer = null;
  var history = [];
  var latest = null;
  var lastActionText = '';

  function fmtRatePct(v) {
    var n = Number(v);
    if (!isFinite(n)) { return '--%'; }
    return n.toFixed(1) + '%';
  }

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) { return n.toFixed(0) + ' B'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB'; }
    if (n < 1024 * 1024 * 1024) { return (n / 1024 / 1024).toFixed(2) + ' MB'; }
    return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  }

  function fmtHms(total) {
    var sec = Math.max(0, Math.floor(Number(total) || 0));
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec % 60;
    function pad(n) { return n < 10 ? '0' + n : '' + n; }
    return pad(h) + ':' + pad(m) + ':' + pad(s);
  }

  function paintStats(d) {
    var online = $('monOnline');
    var onlineCount = Number(d.online_devices) || 0;
    if (online) {
      online.textContent = String(onlineCount);
      online.className = 'stat-value mono ' + (onlineCount > 0 ? 'ok' : 'bad');
    }
    var parallel = $('monParallel');
    // Gate 10B：主数值固定显示 active_tasks / max_parallel_tasks，颜色随三色负载联动
    var activeTasks = Number(d.active_tasks);
    if (!isFinite(activeTasks)) { activeTasks = Number(d.parallel) || 0; }
    var maxParallel = Number(d.max_parallel_tasks) || Number(d.parallel_max) ||
      Number(d.parallel_limit) || 0;
    var queueState = d.queue_state || 'ok';
    var stateClass = queueState === 'congested' ? 'bad' : (queueState === 'busy' ? 'warn' : 'ok');
    if (parallel) {
      parallel.textContent = activeTasks + ' / ' + maxParallel;
      parallel.className = 'stat-value mono ' + stateClass;
      parallel.title = '系统设置的最大并发任务数 ' + maxParallel +
        '（队列状态：' + (d.queue_label || '运行顺畅') + '）';
    }
    var parallelSub = $('monParallelSub');
    if (parallelSub) {
      if ((queueState === 'busy' || queueState === 'congested') && d.queue_label) {
        parallelSub.hidden = false;
        parallelSub.className = 'stat-sub ' + (queueState === 'congested' ? 'bad' : 'warn');
        var extra = queueState === 'congested' && Number(d.eta_seconds) > 0
          ? ' · 预计延迟约 ' + Number(d.eta_seconds) + ' 秒' : '';
        parallelSub.textContent = d.queue_label + extra;
      } else {
        parallelSub.hidden = true;
        parallelSub.className = 'stat-sub';
        parallelSub.textContent = '';
      }
    }
    var on = !!(d.business_active || d.farm_enabled);
    var biz = $('monBusiness');
    if (biz) {
      biz.textContent = on ? '运行中' : '已停止';
      biz.className = 'stat-value ' + (on ? 'ok' : 'bad');
    }
    var phase = $('monPhase');
    if (phase) {
      var p = d.phase || (d.task && d.task.phase) || '';
      phase.textContent = '阶段：' + (p || '--');
    }
    var action = d.current_action || '空闲';
    if (d.resume_waiting) {
      // Gate 10B：期望运行但隧道离线/等待恢复
      action = '等待隧道恢复后自动续种…';
    }
    lastActionText = action;
    var strip = $('taskStrip');
    if (strip) {
      if (action && action !== '空闲') {
        strip.hidden = false;
        paintTaskAction();
      } else {
        strip.hidden = true;
      }
    }
  }

  /* Gate 10A：顶部状态条每秒按绝对时间戳 wake_at 递减刷新倒计时 */
  function paintTaskAction() {
    var actionEl = $('taskAction');
    if (!actionEl) { return; }
    var wakeAt = latest ? Number(latest.wake_at) || 0 : 0;
    var fmt = window.SfaTaskCountdown && window.SfaTaskCountdown.formatMessage;
    actionEl.textContent = fmt ? fmt(lastActionText, wakeAt) : lastActionText;
  }

  function startTick() {
    if (tickTimer !== null) { return; }
    tickTimer = setInterval(paintTaskAction, 1000);
  }

  function stopTick() {
    if (tickTimer !== null) {
      clearInterval(tickTimer);
      tickTimer = null;
    }
  }

  function paintMonitor(d) {
    var cpu = Number(d.server_cpu_pct) || 0;
    var memUsed = Number(d.server_mem_used_mb) || 0;
    var cpuEl = $('monCpu');
    if (cpuEl) { cpuEl.textContent = cpu.toFixed(1) + ' %'; }
    var memEl = $('monMem');
    if (memEl) { memEl.textContent = memUsed.toFixed(1) + ' MB'; }
    var cpuLegend = $('monCpuLegend');
    if (cpuLegend) { cpuLegend.textContent = fmtRatePct(cpu); }
    paintHeartbeats(d);

    var session = $('monSession');
    if (session) {
      session.textContent = '本次时长 ' + fmtHms(d.session_online_seconds);
    }
    var sessionValue = $('monSessionValue');
    if (sessionValue) { sessionValue.textContent = fmtHms(d.session_online_seconds); }
    var total = $('monTotal');
    if (total) { total.textContent = fmtHms(d.total_online_seconds); }
    var sessionDown = $('monSessionDown');
    if (sessionDown) {
      // Gate 10A：后端始终返回 session_down_bytes（0 也显示 0 B），不再空白显示「—」
      var sbytes = Number(d.session_down_bytes);
      sessionDown.textContent = fmtBytes(isFinite(sbytes) && sbytes > 0 ? sbytes : 0);
    }
    var down = $('monDown');
    if (down) { down.textContent = fmtBytes(d.total_down_bytes); }

    var points = Array.isArray(d.server_metrics_history) ? d.server_metrics_history : [];
    if (points.length > 0) {
      history = points.slice(-60);
    }
    draw();
  }

  function cssVar(name, fallback) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name);
      return v && v.trim() ? v.trim() : fallback;
    } catch (e) {
      return fallback;
    }
  }

  function resize() {
    var ratio = window.devicePixelRatio || 1;
    var rect = canvas.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width * ratio));
    var h = Math.max(1, Math.round(rect.height * ratio));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
  }

  function drawSeries(points, pick, max, color, width, height, ratio) {
    var n = points.length;
    if (n < 2) { return; }
    var stepX = width / 59;
    var startX = width - stepX * (n - 1);
    var plotH = height - 8 * ratio;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6 * ratio;
    ctx.beginPath();
    var px = startX;
    var py = height - 4 * ratio - (Math.max(0, Math.min(max, pick(points[0]))) / max) * plotH;
    ctx.moveTo(px, py);
    for (var i = 1; i < n; i++) {
      var x = startX + stepX * i;
      var v = Math.max(0, Math.min(max, pick(points[i])));
      var y = height - 4 * ratio - (v / max) * plotH;
      var mx = (px + x) / 2;
      var my = (py + y) / 2;
      ctx.quadraticCurveTo(px, py, mx, my);
      px = x;
      py = y;
    }
    ctx.lineTo(px, py);
    ctx.stroke();
  }

  /* ---------------------------------------------------------------- Uptime Kuma 风格延迟条 */
  var HB_SLOTS = 40;

  function fmtHbTime(ts) {
    var n = Number(ts) || 0;
    if (n <= 0) { return ''; }
    try {
      return new Date(n * 1000).toLocaleTimeString('zh-CN', {
        hour12: false, timeZone: 'Asia/Shanghai'
      });
    } catch (e) { return ''; }
  }

  function hbLevel(item) {
    if (!item || item.ok === false) { return 'down'; }
    var rtt = Number(item.rtt_ms) || 0;
    if (rtt <= 0) { return 'ok'; }
    if (rtt <= 350) { return 'ok'; }
    if (rtt <= 1200) { return 'warn'; }
    return 'down';
  }

  function paintHeartbeats(d) {
    var bars = $('hbBars');
    if (!bars) { return; }
    var list = Array.isArray(d.heartbeat_history) ? d.heartbeat_history.slice(-HB_SLOTS) : [];
    var html = '';
    var pad = Math.max(0, HB_SLOTS - list.length);
    for (var p = 0; p < pad; p++) {
      html += '<span class="hb-bar empty" title="暂无采样"></span>';
    }
    for (var i = 0; i < list.length; i++) {
      var item = list[i];
      var lv = item.level || hbLevel(item);
      var rtt = Number(item.rtt_ms) || 0;
      var tip = (item.ok === false ? '断连/超时' : '正常') + ' · '
        + (rtt > 0 ? rtt + ' ms' : '未测延迟') + ' · ' + (fmtHbTime(item.at) || '--:--:--');
      html += '<span class="hb-bar ' + lv + '" title="' + tip + '"></span>';
    }
    bars.innerHTML = html;

    var rttEl = $('hbRtt');
    if (rttEl) {
      var last = Number(d.last_rtt_ms) || 0;
      rttEl.textContent = last > 0 ? ('RTT ' + last + ' ms') : 'RTT -- ms';
    }
    var uptimeEl = $('hbUptime');
    if (uptimeEl) {
      var pct = Number(d.heartbeat_uptime_pct);
      uptimeEl.textContent = '在线率 ' + (isFinite(pct) ? pct.toFixed(1) : '--') + '%';
    }
    var winEl = $('hbWindow');
    if (winEl) {
      winEl.textContent = '最近 ' + (list.length || 0) + ' / ' + HB_SLOTS + ' 次心跳';
    }
  }

  function draw() {
    if (!ctx) { return; }
    resize();
    var ratio = window.devicePixelRatio || 1;
    var w = canvas.width;
    var h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    // 网格线
    var grid = cssVar('--divider', 'rgba(255,255,255,0.08)');
    ctx.strokeStyle = grid;
    ctx.lineWidth = 1 * ratio;
    for (var g = 1; g <= 2; g++) {
      var gy = (h * g) / 3;
      ctx.beginPath();
      ctx.moveTo(0, gy);
      ctx.lineTo(w, gy);
      ctx.stroke();
    }

    if (history.length < 2) { return; }
    // 只画服务端 CPU 一条曲线；内存只在下方 KPI 以数字展示（Gate 7C）
    var cpuMax = 100;
    for (var i = 0; i < history.length; i++) {
      var c = Number(history[i].cpu_pct) || 0;
      if (c > cpuMax) { cpuMax = c; }
    }
    cpuMax = Math.min(100, cpuMax * 1.1);
    if (cpuMax <= 0) { cpuMax = 100; }

    var accent = cssVar('--accent', '#5B8DEF');
    drawSeries(history, function (p) { return Number(p.cpu_pct) || 0; },
      cpuMax, accent, w, h, ratio);
  }

  function poll() {
    fetch('/api/v1/metrics', {
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok) { return; }
        latest = d;
        paintStats(d);
        paintMonitor(d);
      })
      .catch(function () { /* 网络抖动时静默，下一轮继续 */ });
  }

  function start() {
    if (timer !== null) { return; }
    poll();
    timer = setInterval(poll, 3000);
    startTick();
  }

  function stop() {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
    stopTick();
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) {
      stop();
    } else {
      start();
    }
  });
  window.addEventListener('resize', function () { draw(); });

  // 主题切换后曲线颜色需重新取语义色（topbar.js 单按钮切换后派发事件）
  document.addEventListener('sfa-theme-change', function () {
    setTimeout(function () { draw(); }, 60);
  });

  if (!document.hidden) {
    start();
  }
})();
