/* 服务状态页：统一概览卡 + 实时监测双图（服务端 CPU / 延迟心跳 RTT 平滑渐变面积折线）。
 * Gate 10G：彻底废弃粗大竖条栅栏，双图并排 128px 高清 Canvas（DPR 适配）。
 * 外置脚本，遵守 CSP script-src 'self'；仅页面可见时轮询，切后台/隐藏立即停表。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var panel = $('monitorPanel');
  var canvas = $('monCanvas');
  if (!panel || !canvas) { return; }
  var hbCanvas = $('hbCanvas');

  var ctx = canvas.getContext('2d');
  var hbCtx = hbCanvas ? hbCanvas.getContext('2d') : null;
  var timer = null;
  var tickTimer = null;
  var history = [];
  var latest = null;
  var lastActionText = '';
  var hbHistory = [];
  /* Gate 12E：CF-Server-Monitor 启用时原版双图隐藏；隧道离线仅「本次时长」置空，
     累计时长与 CF 负载/Ping/CPU/网络/负载卡片保持真实数据。 */
  /* Gate 14E：由服务端 data-cf-enabled 预置 CF 状态，避免首屏回退旧版图表 / 本机采样闪烁 */
  var cfEnabled = panel.getAttribute('data-cf-enabled') === '1';
  /* Gate 13A：任务在线时长唯一真相源（后端 task_duration 同源字段），前端仅做 1 秒平滑递增 */
  var taskDuration = { running: false, sessionBase: 0, totalBase: 0, fetchedAt: 0 };

  /* Gate 11A：任务阶段中文化 —— 界面绝不露出 waiting / idle 等英文枚举。 */
  var PHASE_ZH = {
    idle: '空闲', starting: '启动中', preparing: '检查画面', inspecting: '识别地块',
    inspect: '识别地块', harvesting: '收获中', harvest: '收获中', planting: '播种中',
    sow: '播种中', sowing: '播种中', ordering: '清点订单', orders: '清点订单',
    waiting: '等待唤醒', waking: '正在唤醒', recovering: '自愈恢复',
    stopping: '停止中', stopped: '已停止', failed: '执行失败', running: '运行中'
  };

  function phaseLabel(phase, fallback) {
    var text = String(phase || '').trim();
    if (!text) { return fallback || ''; }
    var key = text.toLowerCase();
    if (Object.prototype.hasOwnProperty.call(PHASE_ZH, key)) { return PHASE_ZH[key]; }
    if (/[\u4e00-\u9fff]/.test(text)) { return text; }
    return fallback || '处理中';
  }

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
      online.className = 'v mono ' + (onlineCount > 0 ? 'ok' : 'bad');
    }
    var parallel = $('monParallel');
    // Gate 10B/10G：主数值固定显示 active_tasks / max_parallel_tasks，颜色随三色负载联动
    var activeTasks = Number(d.active_tasks);
    if (!isFinite(activeTasks)) { activeTasks = Number(d.parallel) || 0; }
    var maxParallel = Number(d.max_parallel_tasks) || Number(d.parallel_max) ||
      Number(d.parallel_limit) || 0;
    var queueState = d.queue_state || 'ok';
    var stateClass = queueState === 'congested' ? 'bad' : (queueState === 'busy' ? 'warn' : 'ok');
    if (parallel) {
      parallel.textContent = activeTasks + ' / ' + maxParallel;
      parallel.className = 'v mono ' + stateClass;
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
      biz.className = 'v ' + (on ? 'ok' : 'bad');
    }
    var phase = $('monPhase');
    if (phase) {
      var p = d.phase_label || (d.task && d.task.phase_label) ||
        phaseLabel(d.phase || (d.task && d.task.phase), '');
      phase.textContent = '阶段：' + (p || '空闲');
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
    paintDuration();
    var actionEl = $('taskAction');
    if (!actionEl) { return; }
    var wakeAt = latest ? Number(latest.wake_at) || 0 : 0;
    var fmt = window.SfaTaskCountdown && window.SfaTaskCountdown.formatMessage;
    actionEl.textContent = fmt ? fmt(lastActionText, wakeAt) : lastActionText;
  }

  function startTick() {
    if (tickTimer !== null) { return; }
    // Gate 13A：每秒同时刷新任务倒计时与在线时长平滑递增
    tickTimer = setInterval(paintTaskAction, 1000);
  }

  function stopTick() {
    if (tickTimer !== null) {
      clearInterval(tickTimer);
      tickTimer = null;
    }
  }

  /* Gate 13A：在线时长 1 秒平滑递增（主值=本次任务时长，副文=累计时长；任务未运行显示 --） */
  function paintDuration() {
    var running = !!(taskDuration && taskDuration.running);
    var sessionEl = $('monSessionValue');
    var totalEl = $('monTotal');
    var headEl = $('monSession');
    var delta = 0;
    if (running && taskDuration.fetchedAt > 0) {
      delta = Math.max(0, Math.floor(Date.now() / 1000 - taskDuration.fetchedAt));
    }
    if (running) {
      var sessionSec = Math.max(0, Number(taskDuration.sessionBase || 0) + delta);
      var totalSec = Math.max(0, Number(taskDuration.totalBase || 0) + delta);
      if (sessionEl) { sessionEl.textContent = fmtHms(sessionSec); }
      if (totalEl) { totalEl.textContent = fmtHms(totalSec); }
      if (headEl) { headEl.textContent = '本次时长 ' + fmtHms(sessionSec); }
    } else {
      if (sessionEl) { sessionEl.textContent = '--'; }
      if (totalEl) { totalEl.textContent = fmtHms(taskDuration.totalBase || 0); }
      if (headEl) { headEl.textContent = '本次时长 --'; }
    }
  }

  /* Gate 13A：CF 未启用时 CPU 卡回退本机采样（节点网络/负载保持 --） */
  function paintLocalCpu(cpuPct) {
    if (cfEnabled) { return; }
    var cpuVal = $('cfCpuValue');
    var cpuSub = $('cfCpuSub');
    var cpuBar = $('cfCpuBar');
    var cpu = Number(cpuPct);
    if (cpuVal) { cpuVal.textContent = isFinite(cpu) ? cpu.toFixed(1) + '%' : '--'; }
    if (cpuSub) {
      cpuSub.textContent = isFinite(cpu) ? ('本机采样' + (latest ? ' · ' + fmtBytes(latest.server_mem_used_mb * 1024 * 1024) : '')) : '--';
    }
    if (cpuBar) { cpuBar.style.width = (isFinite(cpu) ? Math.max(0, Math.min(100, cpu)) : 0).toFixed(1) + '%'; }
  }

  /* Gate 11B：未连接隧道前的空态 —— 所有实时监测值显示「--」，画布清空不画曲线。
     仅当 tunnel_online 为真（隧道成功建立）后才展示实时数据与曲线。 */
  function clearCanvas(el, c) {
    if (!el || !c) { return; }
    var ratio = window.devicePixelRatio || 1;
    var rect = el.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width * ratio));
    var h = Math.max(1, Math.round(rect.height * ratio));
    if (el.width !== w || el.height !== h) {
      el.width = w;
      el.height = h;
    }
    c.clearRect(0, 0, w, h);
  }

  function paintOffline() {
    history = [];
    hbHistory = [];
    var cpuLegend = $('monCpuLegend');
    if (cpuLegend) { cpuLegend.textContent = '--%'; }
    var rttEl = $('hbRtt');
    if (rttEl) {
      rttEl.textContent = 'RTT -- ms';
      rttEl.className = 'plot-pill mono ok';
    }
    var uptimeEl = $('hbUptime');
    if (uptimeEl) { uptimeEl.textContent = '在线率 --%'; }
    var session = $('monSession');
    if (session) { session.textContent = '本次时长 --'; }
    var sessionValue = $('monSessionValue');
    if (sessionValue) { sessionValue.textContent = '--'; }
    var total = $('monTotal');
    if (total) {
      // Gate 13A：累计时长取任务时长唯一真相源（离线仍保留真实累计值）
      var totalSec = Number(taskDuration.totalBase || 0);
      total.textContent = totalSec > 0 ? fmtHms(totalSec) : (latest && cfEnabled
        ? fmtHms(latest.total_online_seconds) : '--');
    }
    var sessionDown = $('monSessionDown');
    if (sessionDown) { sessionDown.textContent = '--'; }
    var down = $('monDown');
    if (down) {
      down.textContent = latest && Number(latest.total_down_bytes) > 0
        ? fmtBytes(latest.total_down_bytes) : '--';
    }
    paintLocalCpu(latest ? latest.server_cpu_pct : NaN);
    var winEl = $('hbWindow');
    if (winEl && !cfEnabled) {
      winEl.textContent = '隧道未连接，连接后将展示实时监测数据';
    }
    if (!cfEnabled) {
      if (!legacyHidden()) {
        clearCanvas(canvas, ctx);
        if (hbCanvas && hbCtx) { clearCanvas(hbCanvas, hbCtx); }
      }
    }
  }

  function paintMonitor(d) {
    var online = d.tunnel_online === true;
    if (panel) { panel.setAttribute('data-online', online ? '1' : '0'); }
    // Gate 13A：任务在线时长取后端同源字段（任务未运行 → 本次时长 --）；
    // 兼容旧字段 session_online_seconds 仅作回退，不再作为展示真相源。
    var running = !!(d.task && d.task.running) || Number(d.task_session_started_at) > 0;
    var legacySession = Number(d.session_online_seconds) || 0;
    taskDuration = {
      running: running,
      sessionBase: Math.max(0, Number(d.task_session_seconds) || legacySession),
      totalBase: Math.max(0, Number(d.task_total_seconds) || 0),
      fetchedAt: Math.floor(Date.now() / 1000)
    };
    paintDuration();
    if (!online) {
      if (cfEnabled) {
        // Gate 12E：CF 模式离线只置空「本次时长」，累计时长取任务时长真相源
        var sv = $('monSessionValue');
        if (sv) { sv.textContent = '--'; }
        var ss = $('monSession');
        if (ss) { ss.textContent = '本次时长 --'; }
        var tt = $('monTotal');
        if (tt) { tt.textContent = fmtHms(taskDuration.totalBase); }
        var sd0 = $('monSessionDown');
        if (sd0) { sd0.textContent = '--'; }
        var dn0 = $('monDown');
        if (dn0) { dn0.textContent = fmtBytes(d.total_down_bytes); }
        return;
      }
      paintOffline();
      return;
    }
    var cpu = Number(d.server_cpu_pct) || 0;
    var cpuLegend = $('monCpuLegend');
    if (cpuLegend) { cpuLegend.textContent = fmtRatePct(cpu); }
    paintLocalCpu(cpu);
    paintHeartbeats(d);

    var sessionDown = $('monSessionDown');
    if (sessionDown) {
      // Gate 10A：后端始终返回 session_down_bytes（0 也显示 0 B），不再空白显示「—」
      var sbytes = Number(d.session_down_bytes);
      sessionDown.textContent = '↓ ' + fmtBytes(isFinite(sbytes) && sbytes > 0 ? sbytes : 0);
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

  function prepCanvas(el, c) {
    var ratio = window.devicePixelRatio || 1;
    var rect = el.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width * ratio));
    var h = Math.max(1, Math.round(rect.height * ratio));
    if (el.width !== w || el.height !== h) {
      el.width = w;
      el.height = h;
    }
    return { w: w, h: h, ratio: ratio, c: c };
  }

  function hexToRgb(color) {
    var hex = String(color || '').trim();
    if (hex.charAt(0) === '#') { hex = hex.slice(1); }
    if (hex.length === 3) {
      hex = hex.charAt(0) + hex.charAt(0) + hex.charAt(1) + hex.charAt(1) +
        hex.charAt(2) + hex.charAt(2);
    }
    if (hex.length < 6) { return null; }
    var n = parseInt(hex.slice(0, 6), 16);
    if (isNaN(n)) { return null; }
    return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
  }

  function rgba(color, alpha) {
    var rgb = hexToRgb(color);
    if (!rgb) { return color; }
    return 'rgba(' + rgb.r + ',' + rgb.g + ',' + rgb.b + ',' + alpha + ')';
  }

  /* 平滑面积折线：中点贝塞尔平滑，线下方渐变填充到基线。
   * series 数组元素：{ value:number|null, color?:string }；value 为 null 表示断点留空。 */
  function drawAreaChart(el, c, series, opts) {
    if (!el || !c) { return; }
    var prepared = prepCanvas(el, c);
    var w = prepared.w;
    var h = prepared.h;
    var ratio = prepared.ratio;
    c.clearRect(0, 0, w, h);

    // Gate 14F：网格线读取最新主题 Token
    var grid = cssVar('--chart-grid', cssVar('--divider', 'rgba(255,255,255,0.08)'));
    c.strokeStyle = grid;
    c.lineWidth = 1 * ratio;
    for (var g = 1; g <= 3; g++) {
      var gy = (h * g) / 4;
      c.beginPath();
      c.moveTo(0, gy);
      c.lineTo(w, gy);
      c.stroke();
    }

    var n = series.length;
    if (n < 2) { return; }
    var maxVal = opts.max || 100;
    for (var i = 0; i < n; i++) {
      var v0 = series[i].value;
      if (v0 !== null && v0 > maxVal) { maxVal = v0; }
    }
    maxVal = maxVal * 1.12;
    if (maxVal <= 0) { maxVal = 1; }
    var padTop = 6 * ratio;
    var padBottom = 4 * ratio;
    var plotH = h - padTop - padBottom;
    var stepX = w / (n - 1);

    var pts = [];
    for (var k = 0; k < n; k++) {
      var v = series[k].value;
      var val = v === null ? null : Math.max(0, Math.min(maxVal, v));
      pts.push({
        x: k * stepX,
        y: val === null ? null : padTop + plotH - (val / maxVal) * plotH,
        color: series[k].color || opts.color,
      });
    }

    // 拆分成连续段（离线/断点留空）
    var segments = [];
    var current = [];
    for (var s = 0; s < n; s++) {
      if (pts[s].y === null) {
        if (current.length > 0) { segments.push(current); current = []; }
      } else {
        current.push(pts[s]);
      }
    }
    if (current.length > 0) { segments.push(current); }

    for (var si = 0; si < segments.length; si++) {
      var seg = segments[si];
      if (seg.length === 0) { continue; }
      var baseColor = opts.color;
      var grad = c.createLinearGradient(0, padTop, 0, h);
      grad.addColorStop(0, rgba(baseColor, 0.30));
      grad.addColorStop(0.6, rgba(baseColor, 0.10));
      grad.addColorStop(1, rgba(baseColor, 0.0));

      if (seg.length === 1) {
        c.fillStyle = seg[0].color;
        c.beginPath();
        c.arc(seg[0].x, seg[0].y, 2 * ratio, 0, Math.PI * 2);
        c.fill();
        continue;
      }

      // 面积填充路径（平滑曲线 + 基线闭合）
      c.beginPath();
      c.moveTo(seg[0].x, seg[0].y);
      for (var j = 1; j < seg.length; j++) {
        var p0 = seg[j - 1];
        var p1 = seg[j];
        var midX = (p0.x + p1.x) / 2;
        c.bezierCurveTo(midX, p0.y, midX, p1.y, p1.x, p1.y);
      }
      c.lineTo(seg[seg.length - 1].x, h - padBottom);
      c.lineTo(seg[0].x, h - padBottom);
      c.closePath();
      c.fillStyle = grad;
      c.fill();

      // 分段描边（高延迟点自动过渡橙/红）
      c.lineWidth = 1.8 * ratio;
      c.lineJoin = 'round';
      c.lineCap = 'round';
      for (var q = 1; q < seg.length; q++) {
        var a = seg[q - 1];
        var b = seg[q];
        var mx = (a.x + b.x) / 2;
        c.strokeStyle = b.color;
        c.beginPath();
        c.moveTo(a.x, a.y);
        c.bezierCurveTo(mx, a.y, mx, b.y, b.x, b.y);
        c.stroke();
      }

      // 末端高亮点
      var last = seg[seg.length - 1];
      c.fillStyle = last.color;
      c.beginPath();
      c.arc(last.x, last.y, 2.4 * ratio, 0, Math.PI * 2);
      c.fill();
    }
  }

  /* ---------------------------------------------------------------- 延迟心跳 RTT 曲线 */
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
    if (rtt <= 350) { return 'ok'; }
    if (rtt <= 1200) { return 'warn'; }
    return 'down';
  }

  function paintHeartbeats(d) {
    var list = Array.isArray(d.heartbeat_history) ? d.heartbeat_history.slice(-40) : [];
    hbHistory = list;

    var rttEl = $('hbRtt');
    var last = Number(d.last_rtt_ms) || 0;
    if (rttEl) {
      rttEl.textContent = last > 0 ? ('RTT ' + last + ' ms') : 'RTT -- ms';
      rttEl.className = 'plot-pill mono ' +
        (last > 1200 ? 'danger' : (last > 350 ? 'warn' : 'ok'));
    }
    var uptimeEl = $('hbUptime');
    if (uptimeEl) {
      var pct = Number(d.heartbeat_uptime_pct);
      uptimeEl.textContent = '在线率 ' + (isFinite(pct) ? pct.toFixed(1) : '--') + '%';
    }
    var winEl = $('hbWindow');
    if (winEl && !cfEnabled) {
      var lastTime = list.length > 0 ? fmtHbTime(list[list.length - 1].at) : '';
      winEl.textContent = '最近 ' + (list.length || 0) + ' 次心跳' +
        (lastTime ? ' · 最新 ' + lastTime : '') +
        '（CPU 约 2.5 秒一点 / 心跳为真实往返耗时）';
    }
    drawHeartbeat();
  }

  /* Gate 14E：图表容器处于隐藏或骨架屏占位阶段时，不绘制旧版 Canvas（杜绝首屏旧图闪现） */
  function legacyHidden() {
    var sk = $('monitorSkeleton');
    if (sk && !sk.hidden) { return true; }
    var legacy = $('legacyMonitorPlots');
    return !!(legacy && legacy.hidden);
  }

  function drawHeartbeat() {
    if (!hbCanvas || !hbCtx || legacyHidden()) { return; }
    var okColor = cssVar('--ok', '#3DD68C');
    var warnColor = cssVar('--gold', '#F5B942');
    var dangerColor = cssVar('--danger', '#F2555A');
    var series = [];
    for (var i = 0; i < hbHistory.length; i++) {
      var item = hbHistory[i];
      if (!item || item.ok === false) {
        series.push({ value: null, color: dangerColor });
        continue;
      }
      var rtt = Number(item.rtt_ms) || 0;
      var lv = item.level || hbLevel(item);
      var color = lv === 'down' ? dangerColor : (lv === 'warn' ? warnColor : okColor);
      series.push({ value: rtt, color: color });
    }
    drawAreaChart(hbCanvas, hbCtx, series, { max: 400, color: okColor });
  }

  function draw() {
    if (!ctx || legacyHidden()) { return; }
    var accent = cssVar('--accent', '#5B8DEF');
    var series = [];
    for (var i = 0; i < history.length; i++) {
      var v = Number(history[i].cpu_pct);
      series.push({ value: isFinite(v) ? v : 0, color: accent });
    }
    drawAreaChart(canvas, ctx, series, { max: 100, color: accent });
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
  function isOnline() {
    if (cfEnabled) { return true; }
    return !panel || panel.getAttribute('data-online') !== '0';
  }

  /* Gate 12E：CF 监控启用/关闭状态切换（由 cf-monitor.js 派发） */
  document.addEventListener('sfa-cf-monitor-state', function (ev) {
    var next = !!(ev && ev.detail && ev.detail.enabled);
    if (next === cfEnabled) { return; }
    cfEnabled = next;
    if (cfEnabled) {
      if (latest) { paintMonitor(latest); }
    } else {
      // 关闭 CF：CPU 卡回退本机采样，节点网络/负载占位 --
      ['cfNetValue', 'cfNetSub', 'cfLoadValue'].forEach(function (id) {
        var el = $(id);
        if (el) { el.textContent = '--'; }
      });
      var loadSubOff = $('cfLoadSub');
      if (loadSubOff) { loadSubOff.textContent = '1 / 5 / 15 分钟'; }
      paintLocalCpu(latest ? latest.server_cpu_pct : NaN);
      if (latest && latest.tunnel_online !== true) { paintOffline(); }
    }
    if (!latest && !cfEnabled) {
      var winNow = $('hbWindow');
      if (winNow) { winNow.textContent = '隧道未连接，连接后将展示实时监测数据'; }
    }
  });

  window.addEventListener('resize', function () {
    if (!isOnline()) { paintOffline(); return; }
    draw(); drawHeartbeat();
  });

  // 主题切换后曲线颜色需重新取语义色（topbar.js 单按钮切换后派发事件）
  document.addEventListener('sfa-theme-change', function () {
    setTimeout(function () {
      if (!isOnline()) { paintOffline(); return; }
      draw(); drawHeartbeat();
    }, 60);
  });

  if (!document.hidden) {
    start();
  }
  // 首屏未在线时立即渲染空态，不等第一次轮询
  if (panel && panel.getAttribute('data-online') === '0') { paintOffline(); }
})();
