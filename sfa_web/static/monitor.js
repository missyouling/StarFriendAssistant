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
  var history = [];
  var latest = null;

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
    if (online) { online.textContent = String(d.online_devices || 0); }
    var parallel = $('monParallel');
    if (parallel) {
      parallel.textContent = (d.parallel || 0) + ' / ' + (d.parallel_max || 0);
    }
    var on = !!(d.business_active || d.farm_enabled);
    var dot = $('monBusinessDot');
    if (dot) { dot.className = 'status-dot' + (on ? ' on' : ''); }
    var biz = $('monBusiness');
    if (biz) { biz.textContent = on ? '开启' : '关闭'; }
    var phase = $('monPhase');
    if (phase) {
      var p = d.phase || (d.task && d.task.phase) || '';
      phase.textContent = '阶段：' + (p || '--');
    }
  }

  function paintMonitor(d) {
    var cpu = Number(d.server_cpu_pct) || 0;
    var memUsed = Number(d.server_mem_used_mb) || 0;
    var memPct = Number(d.server_mem_pct) || 0;
    var cpuEl = $('monCpu');
    if (cpuEl) { cpuEl.textContent = cpu.toFixed(1) + ' %'; }
    var memEl = $('monMem');
    if (memEl) { memEl.textContent = memUsed.toFixed(1) + ' MB'; }
    var cpuLegend = $('monCpuLegend');
    if (cpuLegend) { cpuLegend.textContent = fmtRatePct(cpu); }
    var memLegend = $('monMemLegend');
    if (memLegend) { memLegend.textContent = fmtRatePct(memPct); }

    var session = $('monSession');
    if (session) {
      session.textContent = '本次在线 ' + fmtHms(d.session_online_seconds);
    }
    var total = $('monTotal');
    if (total) { total.textContent = fmtHms(d.total_online_seconds); }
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
    var cpuMax = 100;
    var memMax = 100;
    for (var i = 0; i < history.length; i++) {
      var c = Number(history[i].cpu_pct) || 0;
      var m = Number(history[i].mem_pct) || 0;
      if (c > cpuMax) { cpuMax = c; }
      if (m > memMax) { memMax = m; }
    }
    cpuMax = Math.min(100, cpuMax * 1.1);
    memMax = Math.min(100, memMax * 1.1);
    if (cpuMax <= 0) { cpuMax = 100; }
    if (memMax <= 0) { memMax = 100; }

    var accent = cssVar('--accent', '#5B8DEF');
    var gold = cssVar('--gold', '#F5B942');
    drawSeries(history, function (p) { return Number(p.cpu_pct) || 0; },
      cpuMax, accent, w, h, ratio);
    drawSeries(history, function (p) { return Number(p.mem_pct) || 0; },
      memMax, gold, w, h, ratio);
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
  }

  function stop() {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) {
      stop();
    } else {
      start();
    }
  });
  window.addEventListener('resize', function () { draw(); });

  // 主题切换后曲线颜色需重新取语义色
  document.querySelectorAll('[data-theme-set]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      setTimeout(function () { draw(); }, 60);
    });
  });

  if (!document.hidden) {
    start();
  }
})();
