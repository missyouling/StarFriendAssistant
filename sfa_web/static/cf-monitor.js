/* Gate 12E · CF-Server-Monitor 监控接入（服务状态页实时监测）
 * - 拉取 /api/monitor/cf（30 秒缓存），未启用时无感回退原版「服务端 CPU + 延迟心跳 RTT」；
 * - 启用后展示「负载（1/5/15 分）」与「Ping（电信/联通/移动/BGP）」双交互图 + CPU/网络/负载 3 卡；
 * - 悬停 / 点击 / 触摸查看精确数值（竖向标尺 + 圆点高亮 + 主题自适应 Tooltip）；
 * - 外置脚本，遵守 CSP script-src 'self'；零内联脚本、零外部 CDN。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var panel = $('monitorPanel');
  var cfPlots = $('cfMonitorPlots');
  var legacyPlots = $('legacyMonitorPlots');
  var skeleton = $('monitorSkeleton');
  if (!panel || !cfPlots) { return; }

  var loadCanvas = $('cfLoadCanvas');
  var pingCanvas = $('cfPingCanvas');
  var loadTip = $('cfLoadTip');
  var pingTip = $('cfPingTip');
  var pills = $('cfRangePills');

  var state = {
    enabled: false,
    loaded: false,
    hours: '0.167',
    payload: null,
    pinned: { load: null, ping: null },
    hover: { load: null, ping: null },
    timer: null
  };

  var HOURS_LABEL = { '0.167': '10分钟', '0.5': '30分钟', '1': '1小时', '6': '6小时', '24': '24小时' };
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
    var n = Number(v);
    if (!isFinite(n)) { return '--'; }
    return n.toFixed(digits === undefined ? 2 : digits);
  }

  function fmtGb(value) {
    var n = Number(value);
    if (!isFinite(n)) { return '--'; }
    return n >= 100 ? n.toFixed(1) : n.toFixed(2);
  }

  /* Gate 20G：双节点（源站算力 + 中转网络）角标 / 注脚 / 在线状态 / 中转月流量条 */
  function paintRelay(payload) {
    var relay = (payload && payload.relay) || null;
    var snap = (payload && payload.snapshot) || {};
    var fromRelay = !!(payload && payload.ping_source === 'relay');
    var loadTag = $('cfLoadSource');
    if (loadTag) { loadTag.hidden = false; }
    var pingTag = $('cfPingSource');
    if (pingTag) { pingTag.hidden = !fromRelay; }
    var note = $('cfPingNote');
    if (note) { note.hidden = !fromRelay; }
    var extra = $('cfRelayExtra');
    if (extra) { extra.hidden = !relay; }
    if (!relay) { return; }
    var originPill = $('cfNodeOrigin');
    var originName = $('cfOriginName');
    var originState = $('cfOriginState');
    if (originPill) { originPill.classList.remove('is-offline'); }
    if (originName) { originName.textContent = snap.name || '源站'; }
    if (originState) { originState.textContent = '在线'; }
    var relayPill = $('cfNodeRelay');
    if (relayPill) {
      relayPill.hidden = false;
      relayPill.classList.toggle('is-offline', relay.online !== true);
    }
    var relayName = $('cfRelayName');
    if (relayName) { relayName.textContent = relay.name || '中转'; }
    var relayState = $('cfRelayState');
    if (relayState) { relayState.textContent = relay.online === true ? '在线' : '离线'; }
    var source = String(relay.traffic_source || 'monitor');
    var guard = String(relay.guard_state || 'disabled');
    var sourceTag = $('cfTrafficSource');
    if (sourceTag) {
      sourceTag.hidden = false;
      sourceTag.textContent = source === 'aliyun_cdt' ? '阿里云 CDT 官方' : 'Monitor 估算';
      sourceTag.classList.toggle('is-relay', source === 'aliyun_cdt');
      sourceTag.title = source === 'aliyun_cdt'
        ? '阿里云 CDT 官方流量'
        : 'CF-Server-Monitor 估算（未配置阿里云 CDT 凭据时回退）';
    }
    var guardPill = $('cfGuardState');
    if (guardPill) {
      var guardLabels = { dry_run: '演练模式', relay_active: '守护中', fallback_origin: '已切回源站', disabled: '' };
      var guardLabel = guardLabels[guard] || '';
      guardPill.hidden = !guardLabel;
      guardPill.textContent = guardLabel;
      guardPill.className = 'cf-guard-pill'
        + (guard === 'fallback_origin' ? ' is-warn' : (guard === 'dry_run' ? ' is-dry' : ''));
      guardPill.title = relay.ecs_status ? ('东京 ECS：' + relay.ecs_status) : '';
    }
    var bar = $('cfTrafficBar');
    if (!bar) { return; }
    var limit = Number(relay.traffic_limit_gb);
    var threshold = Number(relay.threshold_gb);
    if (!isFinite(limit) || limit <= 0 || (source !== 'aliyun_cdt' && relay.online !== true)) {
      bar.hidden = true;
      bar.classList.remove('is-warn');
      var hiddenMarker = $('cfTrafficThreshold');
      if (hiddenMarker) { hiddenMarker.hidden = true; }
      return;
    }
    var used = Number(relay.traffic_used_gb);
    if (!isFinite(used) || used < 0) { used = 0; }
    var pct = Number(relay.traffic_pct);
    if (!isFinite(pct)) { pct = (used / limit) * 100; }
    pct = Math.max(0, Math.min(100, pct));
    bar.hidden = false;
    bar.classList.toggle('is-warn', pct > 80);
    var val = $('cfTrafficValue');
    if (val) {
      val.textContent = (isFinite(threshold) && threshold > 0)
        ? ('已用 ' + fmtGb(used) + ' GB / ' + fmtGb(threshold) + ' GB 阈值（'
           + fmtGb(limit) + ' GB 额度） · ' + pct.toFixed(1) + '%')
        : (fmtGb(used) + ' GB / ' + fmtGb(limit) + ' GB · ' + pct.toFixed(1) + '%');
    }
    var fill = $('cfTrafficFill');
    if (fill) { fill.style.width = pct.toFixed(1) + '%'; }
    var marker = $('cfTrafficThreshold');
    if (marker) {
      if (isFinite(threshold) && threshold > 0 && threshold < limit) {
        marker.hidden = false;
        marker.style.left = Math.max(0, Math.min(100, (threshold / limit) * 100)).toFixed(1) + '%';
        marker.title = '熔断阈值 ' + fmtGb(threshold) + ' GB';
      } else {
        marker.hidden = true;
      }
    }
    var sub = $('cfTrafficSub');
    if (sub) {
      var day = Number(relay.reset_day) || 1;
      var calcLabel = { dl: '按下行计费', ul: '按上行计费', total: '按双向合计' }[relay.traffic_calc_type] || '';
      var parts = ['每月 ' + day + ' 日重置'];
      if (calcLabel) { parts.push(calcLabel); }
      if (relay.ecs_status) { parts.push('ECS ' + relay.ecs_status); }
      sub.textContent = parts.join(' · ');
    }
  }

  function setCfActive(active) {
    state.enabled = !!active;
    state.loaded = true;
    if (panel) { panel.setAttribute('data-cf', active ? '1' : '0'); }
    // Gate 14E：首次数据返回并决定视图后隐藏骨架屏
    if (skeleton) { skeleton.hidden = true; }
    cfPlots.hidden = !active;
    if (legacyPlots) { legacyPlots.hidden = !!active; }
    if (pills) { pills.hidden = !active; }
    // Gate 13A：5 张小卡固定为「在线时长 / 隧道流量 / CPU / 节点网络 / 负载」，
    // 不再隐藏/显示切换；CF 未启用时 CPU 卡回退本机采样、节点网络与负载保持 --。
    // 通知原版 monitor.js 同步会话/累计时长口径与 CPU 卡回退
    try {
      document.dispatchEvent(new CustomEvent('sfa-cf-monitor-state', { detail: { enabled: state.enabled } }));
    } catch (e) { /* 忽略 */ }
  }

  /* ---------------------------------------------------------------- 3 张指标卡 */
  function paintCards(payload) {
    var snap = (payload && payload.snapshot) || null;
    if (!snap) { return; }
    var cpuVal = $('cfCpuValue');
    var cpuSub = $('cfCpuSub');
    var cpuBar = $('cfCpuBar');
    var cpu = Number(snap.cpu_pct);
    if (cpuVal) { cpuVal.textContent = isFinite(cpu) ? cpu.toFixed(1) + '%' : '--'; }
    if (cpuSub) {
      var parts = [];
      if (snap.arch) { parts.push(String(snap.arch)); }
      if (snap.cpu_cores !== null && snap.cpu_cores !== undefined && isFinite(Number(snap.cpu_cores))) {
        parts.push(String(Math.round(Number(snap.cpu_cores))) + ' 核');
      }
      cpuSub.textContent = parts.length ? parts.join(' · ') : '--';
    }
    if (cpuBar) {
      var pct = isFinite(cpu) ? Math.max(0, Math.min(100, cpu)) : 0;
      cpuBar.style.width = pct.toFixed(1) + '%';
    }
    var netVal = $('cfNetValue');
    var netSub = $('cfNetSub');
    if (netVal) {
      netVal.textContent = '↓ ' + fmtRate(snap.net_in_speed) + ' ↑ ' + fmtRate(snap.net_out_speed);
    }
    if (netSub) {
      netSub.textContent = '↓ ' + fmtBytes(snap.net_rx) + ' · ↑ ' + fmtBytes(snap.net_tx);
    }
    var loadVal = $('cfLoadValue');
    var loadSub = $('cfLoadSub');
    var load = Array.isArray(snap.load) ? snap.load : [];
    if (loadVal) {
      loadVal.textContent = fmtNum(load[0], 2) + ' / ' + fmtNum(load[1], 2) + ' / ' + fmtNum(load[2], 2);
    }
    if (loadSub) { loadSub.textContent = '1 / 5 / 15 分钟'; }
    paintRelay(payload);
  }

  /* ---------------------------------------------------------------- 图表通用绘制 */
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
      if (v !== null && isFinite(v) && v > max) { max = v; }
    }
    if (max <= 0) { return 1; }
    if (max <= 1) { return 1; }
    if (max <= 5) { return 5; }
    return Math.ceil(max * 1.15);
  }

  function drawGrid(p, layout, maxVal, unit) {
    var c = p.ctx;
    // Gate 14F：网格 / 坐标轴文字读取最新浅深主题 Token（清晰锐利）
    var grid = cssVar('--chart-grid', cssVar('--divider', 'rgba(255,255,255,0.08)'));
    var labelColor = cssVar('--chart-axis', '#6E6E73');
    c.save();
    c.font = (10 * p.ratio) + 'px ' + cssVar('--font-sans', 'sans-serif');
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
    var labelColor = cssVar('--chart-axis', '#6E6E73');
    c.save();
    c.font = (10 * p.ratio) + 'px ' + cssVar('--font-sans', 'sans-serif');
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

  /* 折线：null 断线不连；0 为有效值正常绘制 */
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
    c.fillStyle = cssVar('--chart-axis', '#6E6E73');
    c.font = (11 * p.ratio) + 'px ' + cssVar('--font-sans', 'sans-serif');
    c.textAlign = 'center';
    c.textBaseline = 'middle';
    c.fillText(text, p.w / 2, p.h / 2);
    c.restore();
  }

  /* ---------------------------------------------------------------- 负载图 */
  function loadPoints() {
    var payload = state.payload;
    var hist = payload && payload.history;
    return hist && Array.isArray(hist.points) ? hist.points : [];
  }

  function drawLoad() {
    var p = prepCanvas(loadCanvas);
    if (!p) { return; }
    var points = loadPoints();
    if (!points.length) {
      drawEmpty(p, '暂无负载历史数据');
      return;
    }
    p.ctx.clearRect(0, 0, p.w, p.h);
    var values = [];
    points.forEach(function (pt) {
      var arr = Array.isArray(pt.load) ? pt.load : [];
      for (var k = 0; k < 3; k++) {
        var v = arr[k];
        if (v !== null && v !== undefined && isFinite(v)) { values.push(Number(v)); }
      }
    });
    var maxVal = niceMax(values);
    var layout = chartLayout(p, points.length);
    drawGrid(p, layout, maxVal, '');
    LOAD_META.forEach(function (meta) {
      var color = cssVar(meta.colorVar, '#5B8DEF');
      drawSeries(p, layout, points, function (pt) {
        var arr = Array.isArray(pt.load) ? pt.load : [];
        var v = arr[meta.index];
        return (v === null || v === undefined || !isFinite(v)) ? null : Number(v);
      }, color, maxVal, false);
    });
    drawTimeAxis(p, layout, points);
    var idx = state.hover.load !== null ? state.hover.load : state.pinned.load;
    drawRuler(p, layout, points, idx, LOAD_META.map(function (meta) {
      return {
        color: cssVar(meta.colorVar, '#5B8DEF'),
        maxVal: maxVal,
        getter: function (pt) {
          var arr = Array.isArray(pt.load) ? pt.load : [];
          var v = arr[meta.index];
          return (v === null || v === undefined || !isFinite(v)) ? null : Number(v);
        }
      };
    }));
    paintLoadTip(p, layout, points, idx);
  }

  function paintLoadTip(p, layout, points, idx) {
    if (!loadTip) { return; }
    if (idx === null || idx === undefined || idx < 0 || idx >= points.length) {
      loadTip.hidden = true;
      return;
    }
    var pt = points[idx];
    var arr = Array.isArray(pt.load) ? pt.load : [];
    var html = '<span class="tip-time">' + fmtClock(pt.ts) + '</span>';
    LOAD_META.forEach(function (meta) {
      var v = arr[meta.index];
      html += '<span class="tip-row"><i class="' + meta.dot + '"></i>' + meta.label +
        '<b>' + fmtNum(v, 2) + '</b></span>';
    });
    showTip(loadTip, p, layout, idx, points.length, html);
  }

  /* ---------------------------------------------------------------- Ping 图 */
  function pingEnabledMap() {
    var payload = state.payload;
    var hist = payload && payload.history;
    var legend = hist && Array.isArray(hist.ping_legend) ? hist.ping_legend : [];
    var map = {};
    PING_META.forEach(function (meta) { map[meta.key] = false; });
    legend.forEach(function (item) {
      if (item && map.hasOwnProperty(item.key)) { map[item.key] = !!item.enabled; }
    });
    // 若历史里没有 legend（旧数据），按任一点是否非 false 推断
    if (!legend.length) {
      var points = loadPoints();
      PING_META.forEach(function (meta) {
        for (var i = 0; i < points.length; i++) {
          var ping = points[i].ping || {};
          if (Object.prototype.hasOwnProperty.call(ping, meta.key) && ping[meta.key] !== false) {
            map[meta.key] = true;
            break;
          }
        }
      });
    }
    return map;
  }

  function paintPingLegend(map) {
    var host = $('cfPingLegend');
    if (!host) { return; }
    Array.prototype.forEach.call(host.querySelectorAll('[data-ping-key]'), function (el) {
      var key = el.getAttribute('data-ping-key');
      el.hidden = !map[key];
    });
  }

  function drawPing() {
    var p = prepCanvas(pingCanvas);
    if (!p) { return; }
    var map = pingEnabledMap();
    paintPingLegend(map);
    var points = loadPoints();
    var active = PING_META.filter(function (meta) { return map[meta.key]; });
    if (!points.length || !active.length) {
      drawEmpty(p, active.length ? '暂无 Ping 历史数据' : '未开启 Ping 探针');
      if (pingTip) { pingTip.hidden = true; }
      return;
    }
    p.ctx.clearRect(0, 0, p.w, p.h);
    var values = [];
    points.forEach(function (pt) {
      var ping = pt.ping || {};
      active.forEach(function (meta) {
        var v = ping[meta.key];
        if (v !== null && v !== undefined && v !== false && isFinite(v)) { values.push(Number(v)); }
      });
    });
    var maxVal = niceMax(values);
    var layout = chartLayout(p, points.length);
    drawGrid(p, layout, maxVal, 'ms');
    active.forEach(function (meta) {
      drawSeries(p, layout, points, function (pt) {
        var ping = pt.ping || {};
        var v = ping[meta.key];
        if (v === null || v === undefined || v === false || !isFinite(v)) { return null; }
        return Number(v);
      }, cssVar(meta.colorVar, '#FB7185'), maxVal, false);
    });
    drawTimeAxis(p, layout, points);
    var idx = state.hover.ping !== null ? state.hover.ping : state.pinned.ping;
    drawRuler(p, layout, points, idx, active.map(function (meta) {
      return {
        color: cssVar(meta.colorVar, '#FB7185'),
        maxVal: maxVal,
        getter: function (pt) {
          var ping = pt.ping || {};
          var v = ping[meta.key];
          if (v === null || v === undefined || v === false || !isFinite(v)) { return null; }
          return Number(v);
        }
      };
    }));
    paintPingTip(p, layout, points, idx, active);
  }

  function paintPingTip(p, layout, points, idx, active) {
    if (!pingTip) { return; }
    if (idx === null || idx === undefined || idx < 0 || idx >= points.length) {
      pingTip.hidden = true;
      return;
    }
    var pt = points[idx];
    var ping = pt.ping || {};
    var html = '<span class="tip-time">' + fmtClock(pt.ts) + '</span>';
    active.forEach(function (meta) {
      var v = ping[meta.key];
      var text;
      var cls = 'tip-row';
      if (v === null || v === undefined) {
        text = '超时';
        cls += ' muted';
      } else if (v === false) {
        text = '未开启';
        cls += ' muted';
      } else if (!isFinite(v)) {
        text = '--';
        cls += ' muted';
      } else {
        text = fmtNum(v, 0) + ' ms';
      }
      html += '<span class="' + cls + '"><i class="' + meta.dot + '"></i>' + meta.label +
        '<b>' + text + '</b></span>';
    });
    showTip(pingTip, p, layout, idx, points.length, html);
  }

  function showTip(tipEl, p, layout, idx, count, html) {
    tipEl.innerHTML = html;
    tipEl.hidden = false;
    var x = layout.x(idx) / p.ratio;
    var tipW = tipEl.offsetWidth || 120;
    var wrapW = p.cssW || p.w / p.ratio;
    var left = x + 12;
    if (left + tipW > wrapW - 4) { left = x - tipW - 12; }
    if (left < 4) { left = 4; }
    tipEl.style.left = Math.round(left) + 'px';
    tipEl.style.top = '6px';
  }

  /* ---------------------------------------------------------------- 交互（悬停 / 点击 / 触摸） */
  function nearestIndex(el, ev) {
    var points = loadPoints();
    if (!points.length) { return null; }
    var rect = el.getBoundingClientRect();
    var clientX = (ev.touches && ev.touches[0]) ? ev.touches[0].clientX : ev.clientX;
    if (clientX === undefined) { return null; }
    var x = clientX - rect.left;
    var p = prepCanvas(el);
    if (!p) { return null; }
    var layout = chartLayout(p, points.length);
    var plotLeft = layout.padL / p.ratio;
    var plotW = layout.plotW / p.ratio;
    if (plotW <= 0) { return null; }
    var ratio = Math.max(0, Math.min(1, (x - plotLeft) / plotW));
    return Math.round(ratio * (points.length - 1));
  }

  function bindChart(el, kind, redraw) {
    if (!el) { return; }
    el.addEventListener('mousemove', function (ev) {
      var idx = nearestIndex(el, ev);
      if (idx === null) { return; }
      state.hover[kind] = idx;
      redraw();
    });
    el.addEventListener('mouseleave', function () {
      state.hover[kind] = null;
      redraw();
    });
    function togglePin(ev) {
      var idx = nearestIndex(el, ev);
      if (idx === null) { return; }
      if (state.pinned[kind] === idx) {
        state.pinned[kind] = null;
      } else {
        state.pinned[kind] = idx;
      }
      redraw();
    }
    el.addEventListener('click', togglePin);
    el.addEventListener('touchstart', function (ev) {
      var idx = nearestIndex(el, ev);
      if (idx === null) { return; }
      state.hover[kind] = idx;
      if (state.pinned[kind] === idx) {
        state.pinned[kind] = null;
      } else {
        state.pinned[kind] = idx;
      }
      redraw();
    }, { passive: true });
  }

  document.addEventListener('click', function (ev) {
    if (!state.enabled) { return; }
    var target = ev.target;
    if (target === loadCanvas || target === pingCanvas) { return; }
    if (target && target.closest && (target.closest('.chart-wrap'))) { return; }
    if (state.pinned.load !== null || state.pinned.ping !== null) {
      state.pinned.load = null;
      state.pinned.ping = null;
      drawLoad();
      drawPing();
    }
  });

  function redrawAll() {
    drawLoad();
    drawPing();
  }

  /* ---------------------------------------------------------------- 数据拉取 */
  function setActivePill(hours) {
    if (!pills) { return; }
    Array.prototype.forEach.call(pills.querySelectorAll('[data-cf-hours]'), function (btn) {
      var on = btn.getAttribute('data-cf-hours') === hours;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  /* Gate 12F：CF 启用时把 5 卡下方旧心跳提示切换为数据源说明（stale 附带「缓存兜底」） */
  function paintFooter(payload) {
    var el = $('hbWindow');
    if (!el) { return; }
    var snap = (payload && payload.snapshot) || {};
    var updatedMs = Number(snap.updated_ms || 0) || Number(payload && payload.fetched_at ? payload.fetched_at * 1000 : 0);
    var clock = fmtClock(updatedMs);
    el.textContent = '数据来源：CF-Server-Monitor · 更新于 ' + clock + '（30 秒缓存）'
      + (payload && payload.stale === true ? ' · 缓存兜底' : '');
  }

  function applyPayload(payload) {
    // Gate 14E：仅当接口明确返回「未配置 / 未启用」或「CF 数据不可用（无快照）」时降级到旧版图表
    if (!payload || payload.enabled !== true || !payload.snapshot) {
      var staleOff = $('cfStaleHint');
      if (staleOff) { staleOff.hidden = true; }
      var footOff = $('hbWindow');
      if (footOff && state.enabled) { footOff.textContent = '最近 0 次心跳'; }
      setCfActive(false);
      return;
    }
    state.payload = payload;
    state.hours = payload.hours || state.hours || '0.167';
    setCfActive(true);
    setActivePill(state.hours);
    paintFooter(payload);
    // 上游偶发超时时后端降级返回旧缓存（stale: true）→ 顶部轻提示，不误导为实时值
    var staleHint = $('cfStaleHint');
    if (staleHint) { staleHint.hidden = payload.stale !== true; }
    state.pinned.load = null;
    state.pinned.ping = null;
    state.hover.load = null;
    state.hover.ping = null;
    paintCards(payload);
    redrawAll();
  }

  function fetchMonitor(hours, keepSelection) {
    var url = '/api/monitor/cf';
    if (hours) { url += '?hours=' + encodeURIComponent(hours); }
    return fetch(url, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) {
          if (!state.loaded) { setCfActive(false); }
          return;
        }
        if (d.enabled !== true || !d.snapshot) {
          setCfActive(false);
          return;
        }
        if (keepSelection && state.hours && d.hours === state.hours) {
          state.payload = d;
          var staleHint2 = $('cfStaleHint');
          if (staleHint2) { staleHint2.hidden = d.stale !== true; }
          paintFooter(d);
          paintCards(d);
          redrawAll();
        } else {
          applyPayload(d);
        }
      })
      .catch(function () {
        // 网络异常且首屏尚未决定视图：降级到旧版图表，避免骨架屏长时间停留
        if (!state.loaded) { setCfActive(false); }
      });
  }

  function bindPills() {
    if (!pills) { return; }
    pills.addEventListener('click', function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest('[data-cf-hours]') : null;
      if (!btn) { return; }
      var hours = btn.getAttribute('data-cf-hours');
      if (!hours) { return; }
      state.hours = hours;
      setActivePill(hours);
      fetchMonitor(hours, false);
    });
  }

  function startPolling() {
    if (state.timer !== null) { return; }
    state.timer = setInterval(function () {
      if (document.hidden) { return; }
      if (!state.enabled) {
        fetchMonitor('', false);
      } else {
        fetchMonitor(state.hours, true);
      }
    }, 30000);
  }

  window.addEventListener('resize', function () {
    if (!state.enabled) { return; }
    redrawAll();
  });
  document.addEventListener('sfa-theme-change', function () {
    if (!state.enabled) { return; }
    setTimeout(redrawAll, 60);
  });
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && state.enabled) {
      fetchMonitor(state.hours, true);
      redrawAll();
    }
  });

  bindChart(loadCanvas, 'load', drawLoad);
  bindChart(pingCanvas, 'ping', drawPing);
  bindPills();
  // Gate 14E：首屏仅显示骨架屏；所有图表容器初始隐藏，绝不在首次数据返回前展示旧版图表
  cfPlots.hidden = true;
  if (legacyPlots) { legacyPlots.hidden = true; }
  if (skeleton) { skeleton.hidden = false; }
  fetchMonitor('', false);
  startPolling();
})();
