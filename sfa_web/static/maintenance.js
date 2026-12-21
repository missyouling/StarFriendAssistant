/* Gate 13C · 独立维护页：温和星轨 Canvas 动效 + 预计恢复倒计时 + 状态刷新
 *  - 无侧栏、无业务模块；与封禁页（红色警示）视觉语义明确区分：Apple 蓝 + 柔星光；
 *  - 颜色从主题变量读取（浅色 #F5F5F7 / 深色 #0B0B0D + #0071E3），随主题实时切换；
 *  - 零内联脚本，遵守 CSP script-src 'self'。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var stage = $('maintStage');
  var canvas = $('maintCanvas');
  if (!stage || !canvas) { return; }

  var countEl = $('maintCountdown');
  var hintEl = $('maintHint');
  var msgEl = $('maintMessage');
  var atEl = $('maintResumeAt');

  var resumeTs = Number(stage.getAttribute('data-resume-ts') || 0);
  var serverNow = Number(stage.getAttribute('data-server-now') || 0);
  var clockOffset = serverNow > 0 ? (serverNow * 1000 - Date.now()) : 0;

  function pad2(n) { return n < 10 ? '0' + n : '' + n; }

  function fmtResume(ts) {
    if (!ts || ts <= 0) { return ''; }
    var d = new Date(ts * 1000);
    if (isNaN(d.getTime())) { return ''; }
    try {
      var parts = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', hour12: false
      }).formatToParts(d);
      var map = {};
      parts.forEach(function (p) { map[p.type] = p.value; });
      return map.year + '-' + map.month + '-' + map.day + ' ' + map.hour + ':' + map.minute;
    } catch (e) {
      return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' +
        pad2(d.getHours()) + ':' + pad2(d.getMinutes());
    }
  }

  function fmtRemaining(seconds) {
    var s = Math.max(0, Math.floor(seconds));
    var days = Math.floor(s / 86400);
    var hours = Math.floor((s % 86400) / 3600);
    var mins = Math.floor((s % 3600) / 60);
    var secs = s % 60;
    if (days > 0) {
      return days + ' 天 ' + pad2(hours) + ' 小时 ' + pad2(mins) + ' 分 ' + pad2(secs) + ' 秒';
    }
    return pad2(hours) + ' 小时 ' + pad2(mins) + ' 分 ' + pad2(secs) + ' 秒';
  }

  function paintCountdown() {
    if (!resumeTs || resumeTs <= 0) {
      if (countEl) { countEl.textContent = '以维护完成时间为准'; }
      if (hintEl) { hintEl.hidden = true; }
      return;
    }
    var nowMs = Date.now() + clockOffset;
    var left = resumeTs - Math.floor(nowMs / 1000);
    if (left <= 0) {
      if (countEl) { countEl.textContent = '即将恢复'; }
      if (hintEl) { hintEl.hidden = false; }
      return;
    }
    if (countEl) { countEl.textContent = fmtRemaining(left); }
    if (hintEl) { hintEl.hidden = true; }
  }

  paintCountdown();
  setInterval(paintCountdown, 1000);

  /* ---------------------------------------------------------------- 温和星轨动效 */
  var ctx = null;
  try { ctx = canvas.getContext('2d'); } catch (e) { ctx = null; }
  var reduceMotion = false;
  try {
    reduceMotion = window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch (e) { reduceMotion = false; }

  function cssVar(name, fallback) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name);
      return v && v.trim() ? v.trim() : fallback;
    } catch (e) { return fallback; }
  }

  function hexToRgb(color) {
    var hex = String(color || '').trim();
    if (hex.charAt(0) === '#') { hex = hex.slice(1); }
    if (hex.length === 3) {
      hex = hex.charAt(0) + hex.charAt(0) + hex.charAt(1) + hex.charAt(1) +
        hex.charAt(2) + hex.charAt(2);
    }
    if (hex.length < 6 || /[^0-9a-fA-F]/.test(hex.slice(0, 6))) { return null; }
    var n = parseInt(hex.slice(0, 6), 16);
    if (isNaN(n)) { return null; }
    return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
  }

  function rgba(color, alpha) {
    var rgb = hexToRgb(color);
    if (rgb) { return 'rgba(' + rgb.r + ',' + rgb.g + ',' + rgb.b + ',' + alpha + ')'; }
    var m = String(color || '').match(/rgba?\(([^)]+)\)/);
    if (!m) { return color; }
    var parts = m[1].split(',').map(function (x) { return parseFloat(x); });
    if (parts.length < 3) { return color; }
    return 'rgba(' + parts[0] + ',' + parts[1] + ',' + parts[2] + ',' + alpha + ')';
  }

  var width = 0;
  var height = 0;
  var ratio = 1;
  var stars = [];
  var orbits = [
    { rx: 0.30, ry: 0.16, tilt: -0.28, speed: 0.00020, phase: 0.4, size: 5.2, alpha: 0.95 },
    { rx: 0.42, ry: 0.22, tilt: 0.34, speed: -0.00015, phase: 2.1, size: 4.0, alpha: 0.80 },
    { rx: 0.55, ry: 0.30, tilt: -0.12, speed: 0.00011, phase: 4.4, size: 3.2, alpha: 0.65 },
    { rx: 0.66, ry: 0.36, tilt: 0.46, speed: -0.00008, phase: 1.2, size: 2.6, alpha: 0.50 }
  ];

  function resize() {
    ratio = Math.min(2, window.devicePixelRatio || 1);
    width = canvas.clientWidth || window.innerWidth;
    height = canvas.clientHeight || window.innerHeight;
    canvas.width = Math.max(1, Math.round(width * ratio));
    canvas.height = Math.max(1, Math.round(height * ratio));
    stars = [];
    var count = Math.max(28, Math.min(90, Math.round((width * height) / 24000)));
    for (var i = 0; i < count; i++) {
      stars.push({
        x: Math.random(),
        y: Math.random(),
        r: 0.6 + Math.random() * 1.5,
        a: 0.25 + Math.random() * 0.55,
        tw: 0.0004 + Math.random() * 0.0016,
        ph: Math.random() * Math.PI * 2
      });
    }
  }

  function draw(t) {
    if (!ctx) { return; }
    var w = width * ratio;
    var h = height * ratio;
    ctx.clearRect(0, 0, w, h);
    var accent = cssVar('--accent-fill', '#0071E3');
    var soft = cssVar('--accent', '#0066CC');
    var ink = cssVar('--label', '#1D1D1F');
    var cx = w * 0.5;
    var cy = h * 0.46;

    // 柔光核心（低对比，温和宁静）
    var halo = ctx.createRadialGradient(cx, cy, 0, cx, cy, Math.min(w, h) * 0.55);
    halo.addColorStop(0, rgba(accent, 0.16));
    halo.addColorStop(0.45, rgba(accent, 0.06));
    halo.addColorStop(1, rgba(accent, 0));
    ctx.fillStyle = halo;
    ctx.fillRect(0, 0, w, h);

    // 背景星点（柔星光）
    for (var i = 0; i < stars.length; i++) {
      var s = stars[i];
      var tw = 0.55 + 0.45 * Math.sin(t * s.tw + s.ph);
      ctx.fillStyle = rgba(soft, s.a * tw * 0.55);
      ctx.beginPath();
      ctx.arc(s.x * w, s.y * h, s.r * ratio, 0, Math.PI * 2);
      ctx.fill();
    }

    // 星轨椭圆（细线）
    var minSide = Math.min(w, h);
    for (var oi = 0; oi < orbits.length; oi++) {
      var orb = orbits[oi];
      var rx = minSide * orb.rx;
      var ry = minSide * orb.ry;
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(orb.tilt);
      ctx.strokeStyle = rgba(soft, 0.16 - oi * 0.02);
      ctx.lineWidth = 1 * ratio;
      ctx.beginPath();
      ctx.ellipse(0, 0, rx, ry, 0, 0, Math.PI * 2);
      ctx.stroke();
      // 沿轨道运行的小星体
      var ang = (orb.phase + t * orb.speed) % (Math.PI * 2);
      var px = Math.cos(ang) * rx;
      var py = Math.sin(ang) * ry;
      ctx.fillStyle = rgba(accent, orb.alpha);
      ctx.beginPath();
      ctx.arc(px, py, orb.size * ratio * 0.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = rgba(accent, orb.alpha * 0.34);
      ctx.lineWidth = 2 * ratio;
      ctx.beginPath();
      ctx.arc(px, py, orb.size * ratio, 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    }

    // 中心呼吸光环（极淡，避免与卡片文字竞争）
    var pulse = 0.5 + 0.5 * Math.sin(t * 0.0011);
    ctx.strokeStyle = rgba(accent, 0.10 + pulse * 0.10);
    ctx.lineWidth = 1.4 * ratio;
    ctx.beginPath();
    ctx.arc(cx, cy, minSide * (0.085 + pulse * 0.012), 0, Math.PI * 2);
    ctx.stroke();
    ctx.fillStyle = rgba(ink, 0.04);
    ctx.beginPath();
    ctx.arc(cx, cy, minSide * 0.062, 0, Math.PI * 2);
    ctx.fill();
  }

  var start = 0;
  function loop(ts) {
    if (!start) { start = ts; }
    try { draw(ts - start + 1200); } catch (e) { /* 绘图异常静默 */ }
    if (!reduceMotion) { window.requestAnimationFrame(loop); }
  }

  resize();
  loop(0);
  window.addEventListener('resize', function () {
    resize();
    if (reduceMotion) { try { draw(1200); } catch (e) { /* ignore */ } }
  });
  document.addEventListener('sfa-theme-change', function () {
    if (reduceMotion) { try { draw(1200); } catch (e) { /* ignore */ } }
  });

  /* ---------------------------------------------------------------- 刷新状态 */
  var refreshBtn = $('btnMaintRefresh');
  if (refreshBtn) {
    refreshBtn.addEventListener('click', function () {
      refreshBtn.disabled = true;
      var prev = refreshBtn.textContent;
      refreshBtn.textContent = '检查中…';
      fetch('/api/v1/maintenance/status', { credentials: 'same-origin' })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          refreshBtn.disabled = false;
          refreshBtn.textContent = prev;
          if (!d || d.enabled === false) {
            window.location.href = '/';
            return;
          }
          if (msgEl && d.message) { msgEl.textContent = d.message; }
          resumeTs = Number(d.resume_ts || 0);
          if (d.server_now) {
            clockOffset = Number(d.server_now) * 1000 - Date.now();
          }
          if (atEl) {
            atEl.textContent = d.resume_text ? d.resume_text : '维护完成后自动恢复';
          }
          paintCountdown();
          if (hintEl && (!resumeTs || resumeTs <= 0)) { hintEl.hidden = true; }
        })
        .catch(function () {
          refreshBtn.disabled = false;
          refreshBtn.textContent = prev;
        });
    });
  }
})();
