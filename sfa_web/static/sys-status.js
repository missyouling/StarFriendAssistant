/* Gate 14A · 管理员「系统状态」运维看板
 *  - 拉取 /api/v1/admin/system-status（30 秒缓存），30 秒轮询 + 手动刷新；
 *  - 顶部健康总览横幅（正常绿 / 关注黄 / 告警红）+ 异常项汇总胶囊；
 *  - 资源配额进度卡组 + 4 张交互式 Canvas 趋势图（悬停/点击查看数值，三主题自适应）；
 *  - 外置脚本遵守 CSP script-src 'self'；零内联脚本 / 零外部 CDN。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var root = $('sysStatusRoot');
  if (!root) { return; }

  var POLL_MS = 30000;
  var state = {
    hours: '0.167',
    payload: null,
    timer: null,
    hover: { cpu: null, net: null, load: null, ping: null },
    pinned: { cpu: null, net: null, load: null, ping: null },
    charts: {}
  };

  var PING_META = [
    { key: 'ct', label: '电信', colorVar: '--cf-ct', dot: 'dot-ct' },
    { key: 'cu', label: '联通', colorVar: '--cf-cu', dot: 'dot-cu' },
    { key: 'cm', label: '移动', colorVar: '--cf-cm', dot: 'dot-cm' },
    { key: 'bd', label: 'BGP', colorVar: '--cf-bd', dot: 'dot-bd' }
  ];
  var LOAD_META = [
    { index: 0, label: '1分', colorVar: '--cf-load1', dot: 'dot-load1' },
    { index: 1, label: '5分', colorVar: '--cf-load5', dot: 'dot-load5' },
    { index: 2, label: '15分', colorVar: '--cf-load15', dot: 'dot-load15' }
  ];

  function cssVar(name, fallback) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name);
      return v && v.trim() ? v.trim() : fallback;
    } catch (e) { return fallback; }
  }

  function pad2(n) { return n < 10 ? '0' + n : '' + n; }

  function fmtClock(ms) {
    var n = Number(ms) || 0;
    if (n <= 0) { return '--:--:--'; }
    if (n < 1e12) { n = n * 1000; }
    var d = new Date(n);
    try {
      return d.toLocaleTimeString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' });
    } catch (e) {
      return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
    }
  }

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) { return n.toFixed(0) + ' B'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB'; }
    if (n < 1024 * 1024 * 1024) { return (n / 1024 / 1024).toFixed(2) + ' MB'; }
    return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  }

  function fmtRate(bytesPerSec) {
    var n = Math.max(0, Number(bytesPerSec) || 0);
    if (n < 1024) { return n.toFixed(1) + ' B/s'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB/s'; }
    return (n / 1024 / 1024).toFixed(2) + ' MB/s';
  }

  function fmtNum(v, digits) {
    if (v === null || v === undefined || v === '') { return '--'; }
    var n = Number(v);
    if (!isFinite(n)) { return '--'; }
    return n.toFixed(digits === undefined ? 2 : digits);
  }

  function clampPct(v) {
    var n = Number(v);
    if (!isFinite(n)) { return 0; }
    return Math.max(0, Math.min(100, n));
  }

  /* ---------------------------------------------------------------- 横幅与提示 */
  function paintHealth(health, payload) {
    var banner = $('healthBanner');
    var level = (health && health.level) || 'ok';
    if (banner) { banner.setAttribute('data-level', level); }
    var title = $('healthTitle');
    if (title) {
      title.textContent = level === 'danger' ? '服务器存在告警' :
        (level === 'warn' ? '服务器需要关注' : '服务器运行正常');
    }
    var sub = $('healthSub');
    if (sub) { sub.textContent = (health && health.summary) || ''; }
    var issues = $('healthIssues');
    if (issues) {
      var list = (health && health.issues) || [];
      if (!list.length) {
        issues.innerHTML = '<span class="health-pill ok">全部指标正常</span>';
      } else {
        issues.innerHTML = list.map(function (it) {
          return '<span class="health-pill ' + (it.level === 'danger' ? 'danger' : 'warn') +
            '" title="' + String(it.detail || '').replace(/"/g, '&quot;') + '">' +
            String(it.label || '') + '</span>';
        }).join('');
      }
    }
    var updated = $('sysUpdatedAt');
    if (updated && payload && payload.fetched_at) {
      updated.textContent = '更新于 ' + fmtClock(payload.fetched_at * 1000) +
        (payload.cached ? '（缓存）' : '');
    }
    var badge = $('sysSourceBadge');
    if (badge) {
      if (payload && payload.source === 'cf') {
        badge.textContent = 'CF-Server-Monitor';
        badge.className = 'badge ok';
      } else {
        badge.textContent = '本机降级';
        badge.className = 'badge gold';
      }
    }
    var notice = $('sysNotice');
    if (notice) {
      if (payload && payload.source === 'cf') {
        notice.hidden = true;
        notice.textContent = '';
      } else {
        notice.hidden = false;
        notice.textContent = (payload && payload.cf_configured && payload.error)
          ? ('CF-Server-Monitor 暂不可用，已降级为本机基础指标：' + payload.error)
          : '尚未配置 CF-Server-Monitor：当前展示本机 / 容器可采集的基础指标，如需完整磁盘 / 月流量 / 连接数请前往「设置 → 系统设置 → CF-Server-Monitor 监控接入」配置。';
      }
    }
    root.setAttribute('data-source', (payload && payload.source) || 'local');
  }

  /* ---------------------------------------------------------------- 卡片 */
  function paintCards(payload) {
    var res = (payload && payload.resources) || {};
    var storage = (payload && payload.storage) || {};
    var queue = (payload && payload.queue) || {};

    // CPU
    var cpu = Number(res.cpu_pct);
    if ($('sysCpuValue')) { $('sysCpuValue').textContent = isFinite(cpu) ? cpu.toFixed(1) + '%' : '--'; }
    if ($('sysCpuBar')) { $('sysCpuBar').style.width = clampPct(cpu).toFixed(1) + '%'; }
    if ($('sysCpuArch')) { $('sysCpuArch').textContent = res.arch || '--'; }
    if ($('sysCpuCores')) {
      $('sysCpuCores').textContent = res.cpu_cores ? (Number(res.cpu_cores) + ' 核') : '-- 核';
    }
    if ($('sysCpuSub')) {
      $('sysCpuSub').textContent = res.name ? ('节点 ' + res.name) : '本机采样';
    }

    // 内存 & Swap
    var memUsed = Number(res.mem_used) || 0;
    var memTotal = Number(res.mem_total) || 0;
    var memPct = memTotal > 0 ? (memUsed / memTotal * 100) : null;
    if ($('sysMemValue')) { $('sysMemValue').textContent = memTotal > 0 ? fmtBytes(memUsed) : '--'; }
    if ($('sysMemTotal')) { $('sysMemTotal').textContent = memTotal > 0 ? ('/ ' + fmtBytes(memTotal)) : '/ --'; }
    if ($('sysMemBar')) { $('sysMemBar').style.width = clampPct(memPct).toFixed(1) + '%'; }
    if ($('sysMemPctBadge')) { $('sysMemPctBadge').textContent = memPct === null ? '--' : memPct.toFixed(1) + '%'; }
    var swapUsed = Number(res.swap_used) || 0;
    var swapTotal = Number(res.swap_total) || 0;
    var swapPct = swapTotal > 0 ? (swapUsed / swapTotal * 100) : 0;
    if ($('sysSwapBar')) { $('sysSwapBar').style.width = clampPct(swapPct).toFixed(1) + '%'; }
    if ($('sysSwapSub')) {
      $('sysSwapSub').textContent = swapTotal > 0
        ? ('Swap ' + fmtBytes(swapUsed) + ' / ' + fmtBytes(swapTotal) + '（' + swapPct.toFixed(1) + '%）')
        : 'Swap 未启用';
    }

    // 磁盘 & /data
    var diskUsed = Number(res.disk_used) || 0;
    var diskTotal = Number(res.disk_total) || 0;
    var diskPct = diskTotal > 0 ? (diskUsed / diskTotal * 100) : null;
    if ($('sysDiskValue')) { $('sysDiskValue').textContent = diskTotal > 0 ? fmtBytes(diskUsed) : '--'; }
    if ($('sysDiskTotal')) { $('sysDiskTotal').textContent = diskTotal > 0 ? ('/ ' + fmtBytes(diskTotal)) : '/ --'; }
    if ($('sysDiskBar')) { $('sysDiskBar').style.width = clampPct(diskPct).toFixed(1) + '%'; }
    if ($('sysDiskPctBadge')) { $('sysDiskPctBadge').textContent = diskPct === null ? '--' : diskPct.toFixed(1) + '%'; }
    if ($('sysDataTotal')) { $('sysDataTotal').textContent = fmtBytes(storage.data_total_bytes); }
    if ($('sysSqliteSize')) {
      $('sysSqliteSize').textContent = fmtBytes(storage.sqlite_bytes) +
        (storage.sqlite_wal_bytes ? ' + WAL ' + fmtBytes(storage.sqlite_wal_bytes) : '');
    }
    if ($('sysLogsSize')) { $('sysLogsSize').textContent = fmtBytes(storage.logs_bytes); }
    if ($('sysReleasesSize')) {
      $('sysReleasesSize').textContent = fmtBytes(storage.releases_bytes) +
        (storage.release_files ? '（' + Number(storage.release_files) + ' 个文件）' : '');
    }
    if ($('sysChatSize')) { $('sysChatSize').textContent = fmtBytes(storage.chat_media_bytes); }
    if ($('sysUsersSize')) { $('sysUsersSize').textContent = fmtBytes(storage.users_bytes); }

    // 月流量
    var tUsed = res.traffic_used;
    var tLimit = res.traffic_limit;
    var tPct = (tUsed !== null && tUsed !== undefined && tLimit) ? (Number(tUsed) / Number(tLimit) * 100) : null;
    if ($('sysTrafficValue')) { $('sysTrafficValue').textContent = tPct === null ? '--' : fmtBytes(tUsed); }
    if ($('sysTrafficTotal')) { $('sysTrafficTotal').textContent = tPct === null ? '/ 未配置配额' : ('/ ' + fmtBytes(tLimit)); }
    if ($('sysTrafficBar')) { $('sysTrafficBar').style.width = clampPct(tPct).toFixed(1) + '%'; }
    if ($('sysTrafficPctBadge')) { $('sysTrafficPctBadge').textContent = tPct === null ? '--' : tPct.toFixed(1) + '%'; }
    if ($('sysTrafficSub')) {
      $('sysTrafficSub').textContent = tPct === null
        ? 'CF 未上报月流量配额'
        : ('重置日 ' + (res.traffic_reset ? ('每月 ' + Number(res.traffic_reset) + ' 日') : '未提供'));
    }

    // 负载与连接
    var load = Array.isArray(res.load) ? res.load : [null, null, null];
    if ($('sysLoad1')) { $('sysLoad1').textContent = fmtNum(load[0], 2); }
    if ($('sysLoad5')) { $('sysLoad5').textContent = fmtNum(load[1], 2); }
    if ($('sysLoad15')) { $('sysLoad15').textContent = fmtNum(load[2], 2); }
    var cores = Number(res.cpu_cores) || 1;
    if ($('sysLoadRatio')) {
      $('sysLoadRatio').textContent = (load[0] !== null && load[0] !== undefined)
        ? ('比值 ' + (Number(load[0]) / cores).toFixed(2)) : '--';
    }
    if ($('sysProcesses')) { $('sysProcesses').textContent = res.processes === null || res.processes === undefined ? '--' : String(res.processes); }
    if ($('sysTcpConns')) { $('sysTcpConns').textContent = res.tcp_connections === null || res.tcp_connections === undefined ? '--' : String(res.tcp_connections); }
    if ($('sysUdpConns')) { $('sysUdpConns').textContent = res.udp_connections === null || res.udp_connections === undefined ? '--' : String(res.udp_connections); }
    if ($('sysTaskQueue')) {
      $('sysTaskQueue').textContent = '运行 ' + Number(queue.running || 0) + ' / ' + Number(queue.max || 0) +
        ' · 排队 ' + Number(queue.queued || 0);
    }

    // 四网测速与丢包
    if ($('sysNetSpeed')) {
      $('sysNetSpeed').textContent = '↓ ' + fmtRate(res.net_in_speed) + ' ↑ ' + fmtRate(res.net_out_speed);
    }
    if ($('sysNetSub')) {
      $('sysNetSub').textContent = '累计 ↓ ' + fmtBytes(res.net_rx) + ' · ↑ ' + fmtBytes(res.net_tx);
    }
    var ping = res.ping || {};
    var loss = res.loss || {};
    PING_META.forEach(function (meta) {
      var key = meta.key;
      var cap = key.charAt(0).toUpperCase() + key.slice(1);
      var valueEl = $('sysPing' + cap);
      var lossEl = $('sysLoss' + cap);
      var item = ping[key];
      var enabled = true;
      var val = null;
      if (item && typeof item === 'object') {
        enabled = item.enabled !== false;
        val = item.value;
      } else if (typeof item === 'number') {
        val = item;
      }
      if (valueEl) {
        if (!enabled) { valueEl.textContent = '未开启'; }
        else if (val === null || val === undefined) { valueEl.textContent = '超时'; }
        else { valueEl.textContent = Number(val).toFixed(0) + ' ms'; }
      }
      var lossVal = loss[key];
      if (lossEl) {
        lossEl.textContent = (lossVal === null || lossVal === undefined) ? '丢包 --' : ('丢包 ' + Number(lossVal).toFixed(1) + '%');
        lossEl.className = 'mono sys-ping-loss' + (Number(lossVal) >= 10 ? ' bad' : '');
      }
    });
  }

  /* ---------------------------------------------------------------- 图表基础 */
  function prepCanvas(el) {
    if (!el) { return null; }
    var ratio = window.devicePixelRatio || 1;
    var rect = el.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width * ratio));
    var h = Math.max(1, Math.round(rect.height * ratio));
    if (el.width !== w || el.height !== h) {
      el.width = w;
      el.height = h;
    }
    return { el: el, ctx: el.getContext('2d'), w: w, h: h, ratio: ratio, cssW: Math.max(1, rect.width) };
  }

  function chartLayout(p, count) {
    var padL = 34 * p.ratio;
    var padR = 10 * p.ratio;
    var padT = 10 * p.ratio;
    var padB = 20 * p.ratio;
    var plotW = Math.max(1, p.w - padL - padR);
    var plotH = Math.max(1, p.h - padT - padB);
    return {
      padL: padL, padR: padR, padT: padT, padB: padB,
      plotW: plotW, plotH: plotH,
      x: function (i) {
        if (count <= 1) { return padL + plotW / 2; }
        return padL + (plotW * i) / (count - 1);
      },
      y: function (value, maxVal) {
        return padT + plotH - (Math.max(0, Math.min(maxVal, value)) / maxVal) * plotH;
      }
    };
  }

  function niceMax(values) {
    var max = 0;
    for (var i = 0; i < values.length; i++) {
      var v = values[i];
      if (v !== null && v !== undefined && isFinite(v) && Number(v) > max) { max = Number(v); }
    }
    if (max <= 0) { return 1; }
    if (max <= 1) { return 1; }
    if (max <= 5) { return 5; }
    return Math.ceil(max * 1.15);
  }

  function drawGrid(p, layout, maxVal, unit) {
    var c = p.ctx;
    var grid = cssVar('--divider', 'rgba(255,255,255,0.08)');
    var labelColor = cssVar('--label-tertiary', '#7A8699');
    c.save();
    c.font = (10 * p.ratio) + 'px ' + cssVar('--font-mono', 'monospace');
    c.textAlign = 'right';
    c.textBaseline = 'middle';
    for (var g = 0; g <= 3; g++) {
      var value = (maxVal * (3 - g)) / 3;
      var y = layout.padT + (layout.plotH * g) / 3;
      c.strokeStyle = grid;
      c.lineWidth = 1 * p.ratio;
      c.setLineDash([3 * p.ratio, 3 * p.ratio]);
      c.beginPath();
      c.moveTo(layout.padL, y);
      c.lineTo(layout.padL + layout.plotW, y);
      c.stroke();
      c.setLineDash([]);
      c.fillStyle = labelColor;
      var text = maxVal <= 5 ? value.toFixed(1) : value.toFixed(0);
      c.fillText(text + (unit || ''), layout.padL - 4 * p.ratio, y);
    }
    c.restore();
  }

  function drawTimeAxis(p, layout, points) {
    var c = p.ctx;
    if (!points.length) { return; }
    var labelColor = cssVar('--label-tertiary', '#7A8699');
    c.save();
    c.font = (10 * p.ratio) + 'px ' + cssVar('--font-mono', 'monospace');
    c.fillStyle = labelColor;
    c.textBaseline = 'top';
    var ticks = Math.min(4, Math.max(2, points.length - 1));
    var seen = {};
    for (var t = 0; t <= ticks; t++) {
      var idx = Math.round((points.length - 1) * t / ticks);
      var x = layout.x(idx);
      var text = fmtClock(points[idx].ts);
      if (seen[text]) { continue; }
      seen[text] = true;
      var width = c.measureText(text).width;
      var tx = Math.max(layout.padL, Math.min(layout.padL + layout.plotW - width, x - width / 2));
      c.textAlign = 'left';
      c.fillText(text, tx, layout.padT + layout.plotH + 6 * p.ratio);
    }
    c.restore();
  }

  function drawSeries(p, layout, points, getter, color, maxVal, dashed) {
    var c = p.ctx;
    c.save();
    c.strokeStyle = color;
    c.fillStyle = color;
    c.lineWidth = 1.9 * p.ratio;
    c.lineJoin = 'round';
    c.lineCap = 'round';
    if (dashed) { c.setLineDash([4 * p.ratio, 3 * p.ratio]); }
    var started = false;
    var lastDot = null;
    for (var i = 0; i < points.length; i++) {
      var v = getter(points[i], i);
      if (v === null || v === undefined || !isFinite(v)) {
        started = false;
        lastDot = null;
        continue;
      }
      var x = layout.x(i);
      var y = layout.y(v, maxVal);
      if (!started) {
        c.beginPath();
        c.moveTo(x, y);
        started = true;
      } else {
        c.lineTo(x, y);
      }
      c.stroke();
      c.beginPath();
      c.moveTo(x, y);
      lastDot = { x: x, y: y };
    }
    if (lastDot) {
      c.setLineDash([]);
      c.beginPath();
      c.arc(lastDot.x, lastDot.y, 2.4 * p.ratio, 0, Math.PI * 2);
      c.fill();
    }
    c.restore();
  }

  function drawRuler(p, layout, points, idx, seriesList) {
    if (idx === null || idx === undefined || idx < 0 || idx >= points.length) { return; }
    var c = p.ctx;
    var x = layout.x(idx);
    c.save();
    c.strokeStyle = cssVar('--hairline-strong', 'rgba(255,255,255,0.18)');
    c.lineWidth = 1 * p.ratio;
    c.setLineDash([3 * p.ratio, 3 * p.ratio]);
    c.beginPath();
    c.moveTo(x, layout.padT);
    c.lineTo(x, layout.padT + layout.plotH);
    c.stroke();
    c.setLineDash([]);
    for (var s = 0; s < seriesList.length; s++) {
      var item = seriesList[s];
      var v = item.getter(points[idx], idx);
      if (v === null || v === undefined || !isFinite(v)) { continue; }
      var y = layout.y(v, item.maxVal);
      c.fillStyle = cssVar('--surface-solid', '#101828');
      c.beginPath();
      c.arc(x, y, 4.6 * p.ratio, 0, Math.PI * 2);
      c.fill();
      c.strokeStyle = item.color;
      c.lineWidth = 2 * p.ratio;
      c.beginPath();
      c.arc(x, y, 4.2 * p.ratio, 0, Math.PI * 2);
      c.stroke();
    }
    c.restore();
  }

  function drawEmpty(p, text) {
    if (!p) { return; }
    var c = p.ctx;
    c.clearRect(0, 0, p.w, p.h);
    c.save();
    c.fillStyle = cssVar('--label-tertiary', '#7A8699');
    c.font = (11 * p.ratio) + 'px ' + cssVar('--font-sans', 'sans-serif');
    c.textAlign = 'center';
    c.textBaseline = 'middle';
    c.fillText(text, p.w / 2, p.h / 2);
    c.restore();
  }

  function showTip(tipEl, p, layout, idx, count, html) {
    if (!tipEl) { return; }
    if (idx === null || idx === undefined || idx < 0 || idx >= count) {
      tipEl.hidden = true;
      return;
    }
    tipEl.innerHTML = html;
    tipEl.hidden = false;
    var ratio = p.ratio || 1;
    var x = layout.x(idx) / ratio;
    var tipW = tipEl.offsetWidth || 140;
    var left = x + 14;
    if (left + tipW > p.cssW) { left = x - tipW - 14; }
    if (left < 4) { left = 4; }
    tipEl.style.left = left + 'px';
    tipEl.style.top = '10px';
  }

  function points() {
    var payload = state.payload;
    var hist = payload && payload.history;
    return hist && Array.isArray(hist.points) ? hist.points : [];
  }

  function getterFor(kind, index) {
    if (kind === 'cpu') {
      return function (pt) {
        var v = index === 0 ? pt.cpu : pt.mem_pct;
        return (v === null || v === undefined || !isFinite(v)) ? null : Number(v);
      };
    }
    if (kind === 'net') {
      return function (pt) {
        var v = index === 0 ? (pt.net_in_speed !== undefined ? pt.net_in_speed : pt.net_rx_speed)
          : (pt.net_out_speed !== undefined ? pt.net_out_speed : pt.net_tx_speed);
        return (v === null || v === undefined || !isFinite(v)) ? null : Number(v);
      };
    }
    if (kind === 'load') {
      return function (pt) {
        var arr = Array.isArray(pt.load) ? pt.load : [];
        var v = arr[index];
        return (v === null || v === undefined || !isFinite(v)) ? null : Number(v);
      };
    }
    return function () { return null; };
  }

  function drawGeneric(kind, canvas, tipEl, series, emptyText, unit) {
    var p = prepCanvas(canvas);
    if (!p) { return; }
    var pts = points();
    if (!pts.length) {
      drawEmpty(p, emptyText);
      if (tipEl) { tipEl.hidden = true; }
      return;
    }
    p.ctx.clearRect(0, 0, p.w, p.h);
    var values = [];
    pts.forEach(function (pt) {
      series.forEach(function (s) {
        var v = s.getter(pt);
        if (v !== null && v !== undefined && isFinite(v)) { values.push(Number(v)); }
      });
    });
    var maxVal = niceMax(values);
    var layout = chartLayout(p, pts.length);
    drawGrid(p, layout, maxVal, unit || '');
    series.forEach(function (s) {
      drawSeries(p, layout, pts, s.getter, cssVar(s.colorVar, '#5B8DEF'), maxVal, !!s.dashed);
    });
    drawTimeAxis(p, layout, pts);
    var idx = state.hover[kind] !== null ? state.hover[kind] : state.pinned[kind];
    drawRuler(p, layout, pts, idx, series.map(function (s) {
      return { color: cssVar(s.colorVar, '#5B8DEF'), maxVal: maxVal, getter: s.getter };
    }));
    if (idx !== null && idx !== undefined && idx >= 0 && idx < pts.length) {
      var pt = pts[idx];
      var html = '<span class="tip-time">' + fmtClock(pt.ts) + '</span>';
      series.forEach(function (s) {
        var v = s.getter(pt);
        html += '<span class="tip-row"><i class="' + s.dot + '"></i>' + s.label + '<b>' +
          (v === null || v === undefined ? '--' : (kind === 'net' ? fmtRate(v) : fmtNum(v, kind === 'cpu' ? 1 : 2))) +
          (s.suffix || '') + '</b></span>';
      });
      showTip(tipEl, p, layout, idx, pts.length, html);
    } else if (tipEl) {
      tipEl.hidden = true;
    }
  }

  function drawPing() {
    var p = prepCanvas($('sysPingCanvas'));
    if (!p) { return; }
    var pts = points();
    var tipEl = $('sysPingTip');
    if (!pts.length) {
      drawEmpty(p, '暂无四网 Ping 历史数据');
      if (tipEl) { tipEl.hidden = true; }
      return;
    }
    p.ctx.clearRect(0, 0, p.w, p.h);
    var values = [];
    pts.forEach(function (pt) {
      PING_META.forEach(function (meta) {
        var v = (pt.ping || {})[meta.key];
        if (v !== null && v !== undefined && isFinite(v)) { values.push(Number(v)); }
      });
    });
    var maxVal = niceMax(values);
    var layout = chartLayout(p, pts.length);
    drawGrid(p, layout, maxVal, '');
    var series = PING_META.map(function (meta) {
      return {
        label: meta.label, dot: meta.dot, colorVar: meta.colorVar, suffix: ' ms',
        getter: function (pt) {
          var v = (pt.ping || {})[meta.key];
          return (v === null || v === undefined || !isFinite(v)) ? null : Number(v);
        }
      };
    });
    series.forEach(function (s) {
      drawSeries(p, layout, pts, s.getter, cssVar(s.colorVar, '#5B8DEF'), maxVal, false);
    });
    drawTimeAxis(p, layout, pts);
    var idx = state.hover.ping !== null ? state.hover.ping : state.pinned.ping;
    drawRuler(p, layout, pts, idx, series.map(function (s) {
      return { color: cssVar(s.colorVar, '#5B8DEF'), maxVal: maxVal, getter: s.getter };
    }));
    if (idx !== null && idx !== undefined && idx >= 0 && idx < pts.length) {
      var pt = pts[idx];
      var html = '<span class="tip-time">' + fmtClock(pt.ts) + '</span>';
      series.forEach(function (s) {
        var v = s.getter(pt);
        html += '<span class="tip-row"><i class="' + s.dot + '"></i>' + s.label + '<b>' +
          (v === null || v === undefined ? '--' : fmtNum(v, 0) + ' ms') + '</b></span>';
      });
      showTip(tipEl, p, layout, idx, pts.length, html);
    } else if (tipEl) {
      tipEl.hidden = true;
    }
  }

  function drawAll() {
    var cpuSeries = [
      { label: 'CPU', dot: 'dot-cpu', colorVar: '--accent', suffix: '%', getter: getterFor('cpu', 0) },
      { label: '内存', dot: 'dot-mem', colorVar: '--gold', suffix: '%', getter: getterFor('cpu', 1) }
    ];
    drawGeneric('cpu', $('sysCpuMemCanvas'), $('sysCpuMemTip'), cpuSeries, '暂无 CPU / 内存历史数据', '');
    var netSeries = [
      { label: '下行', dot: 'dot-net-in', colorVar: '--cf-ct', getter: getterFor('net', 0) },
      { label: '上行', dot: 'dot-net-out', colorVar: '--cf-cu', getter: getterFor('net', 1) }
    ];
    drawGeneric('net', $('sysNetCanvas'), $('sysNetTip'), netSeries, '暂无网络速率历史数据', '');
    var loadSeries = LOAD_META.map(function (meta) {
      return {
        label: meta.label, dot: meta.dot, colorVar: meta.colorVar,
        getter: getterFor('load', meta.index)
      };
    });
    drawGeneric('load', $('sysLoadCanvas'), $('sysLoadTip'), loadSeries, '暂无负载历史数据', '');
    drawPing();
  }

  /* ---------------------------------------------------------------- 图表交互 */
  function bindChart(canvasId, tipId, kind) {
    var canvas = $(canvasId);
    if (!canvas) { return; }
    function locate(ev) {
      var pts = points();
      if (!pts.length) { return null; }
      var rect = canvas.getBoundingClientRect();
      var x = ev.clientX - rect.left;
      var p = { ratio: window.devicePixelRatio || 1 };
      var layout = chartLayout({
        w: rect.width * p.ratio, h: rect.height * p.ratio, ratio: p.ratio
      }, pts.length);
      var best = 0;
      var bestDist = Infinity;
      for (var i = 0; i < pts.length; i++) {
        var px = layout.x(i) / p.ratio;
        var dist = Math.abs(px - x);
        if (dist < bestDist) { bestDist = dist; best = i; }
      }
      return best;
    }
    canvas.addEventListener('mousemove', function (ev) {
      state.hover[kind] = locate(ev);
      drawAll();
    });
    canvas.addEventListener('mouseleave', function () {
      state.hover[kind] = null;
      drawAll();
    });
    canvas.addEventListener('click', function (ev) {
      var idx = locate(ev);
      state.pinned[kind] = state.pinned[kind] === idx ? null : idx;
      drawAll();
    });
    canvas.addEventListener('touchstart', function (ev) {
      if (!ev.touches || !ev.touches.length) { return; }
      var touch = ev.touches[0];
      state.hover[kind] = locate({ clientX: touch.clientX, clientY: touch.clientY });
      drawAll();
    }, { passive: true });
    if (tipId) { /* tip element 由 drawAll 控制 */ }
  }

  /* ---------------------------------------------------------------- 数据加载 */
  function paint(payload) {
    state.payload = payload;
    root.setAttribute('data-source', payload.source || 'local');
    paintHealth(payload.health || {}, payload);
    paintCards(payload);
    drawAll();
    Array.prototype.forEach.call(document.querySelectorAll('[data-sys-hours]'), function (btn) {
      btn.classList.toggle('on', btn.getAttribute('data-sys-hours') === state.hours);
    });
    var hint = $('sysTrendsHint');
    if (hint) {
      hint.textContent = payload.source === 'cf'
        ? ('时间窗：' + (payload.hours_label || state.hours) + ' · 悬停 / 点击查看数值')
        : '未配置 CF-Server-Monitor 时暂无历史趋势数据';
    }
  }

  function load(refresh) {
    var url = '/api/v1/admin/system-status?hours=' + encodeURIComponent(state.hours) +
      (refresh ? '&refresh=1' : '');
    return fetch(url, { credentials: 'same-origin' })
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (d) {
        if (!d || !d.ok) {
          var sub = $('healthSub');
          if (sub) { sub.textContent = (d && (d.msg || d.detail)) || '读取系统状态失败'; }
          return;
        }
        paint(d);
      }).catch(function () {
        var sub = $('healthSub');
        if (sub) { sub.textContent = '网络异常，未能读取系统状态'; }
      });
  }

  function bind() {
    if ($('btnSysRefresh')) {
      $('btnSysRefresh').addEventListener('click', function () {
        var btn = $('btnSysRefresh');
        if (btn) { btn.disabled = true; }
        load(true).then(function () { if (btn) { btn.disabled = false; } });
      });
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-sys-hours]'), function (btn) {
      btn.addEventListener('click', function () {
        state.hours = btn.getAttribute('data-sys-hours') || '0.167';
        state.pinned = { cpu: null, net: null, load: null, ping: null };
        load(false);
      });
    });
    bindChart('sysCpuMemCanvas', 'sysCpuMemTip', 'cpu');
    bindChart('sysNetCanvas', 'sysNetTip', 'net');
    bindChart('sysLoadCanvas', 'sysLoadTip', 'load');
    bindChart('sysPingCanvas', 'sysPingTip', 'ping');
    document.addEventListener('sfa-theme-change', function () { drawAll(); });
    window.addEventListener('resize', function () { drawAll(); });
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) { load(false); }
    });
  }

  bind();
  load(false);
  state.timer = window.setInterval(function () {
    if (!document.hidden) { load(false); }
  }, POLL_MS);
})();
