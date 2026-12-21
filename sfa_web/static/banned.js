/* Gate 14A · 封禁态动态空白星空页：柔和星云粒子动效 + 精确解封倒计时
 *  - 独立 Canvas 星空（无业务侧栏、无任何模块入口），遵守 CSP script-src 'self'；
 *  - 服务端渲染的时间戳由脚本按北京时间格式化，倒计时按服务端时钟校准；
 *  - 永久封禁固定显示「永久封禁」；到期后自动刷新页面解除封禁。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var card = $('bannedCard');
  if (!card) { return; }

  var permanent = card.getAttribute('data-permanent') === '1';
  var until = Number(card.getAttribute('data-until') || 0);
  var bannedAt = Number(card.getAttribute('data-banned-at') || 0);
  var serverNow = Number(card.getAttribute('data-server-now') || 0);
  var clockOffset = serverNow > 0 ? (serverNow * 1000 - Date.now()) : 0;

  function pad2(n) { return n < 10 ? '0' + n : '' + n; }

  function fmtDate(ms) {
    if (!ms || ms <= 0) { return '—'; }
    var d = new Date(ms);
    if (isNaN(d.getTime())) { return '—'; }
    // 统一按北京时间展示，避免容器 UTC 与浏览器时区不一致
    try {
      var parts = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
      }).formatToParts(d);
      var map = {};
      parts.forEach(function (p) { map[p.type] = p.value; });
      return map.year + '-' + map.month + '-' + map.day + ' ' +
        map.hour + ':' + map.minute + ':' + map.second;
    } catch (e) {
      return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' +
        pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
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

  var atEl = $('bannedAt');
  var untilEl = $('bannedUntil');
  var countEl = $('bannedCountdown');
  if (atEl) { atEl.textContent = fmtDate(bannedAt * 1000); }
  if (untilEl) {
    untilEl.textContent = permanent ? '永久封禁' : fmtDate(until * 1000);
  }

  function tick() {
    if (!countEl) { return; }
    if (permanent) {
      countEl.textContent = '永久封禁';
      return;
    }
    var nowMs = Date.now() + clockOffset;
    var left = until * 1000 - nowMs;
    if (left <= 0) {
      countEl.textContent = '已到期，正在解除封禁…';
      window.setTimeout(function () { window.location.reload(); }, 1200);
      return;
    }
    countEl.textContent = fmtRemaining(left / 1000);
  }
  tick();
  if (!permanent) {
    window.setInterval(tick, 1000);
  }

  /* ---------------------------------------------------------------- 动态星空 */
  var canvas = $('bannedCosmos');
  if (!canvas) { return; }
  var ctx = canvas.getContext('2d', { alpha: true });
  if (!ctx) { return; }

  var reduceMotion = false;
  try {
    reduceMotion = window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch (e) { reduceMotion = false; }

  var W = 0, H = 0, DPR = 1;
  var running = false;
  var rafId = 0;
  var lastTs = 0;
  var elapsed = 0;

  function rand(a, b) { return a + Math.random() * (b - a); }

  function makeSprite(rgb) {
    var size = 48;
    var c = document.createElement('canvas');
    c.width = size;
    c.height = size;
    var g = c.getContext('2d');
    var grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0.0, 'rgba(' + rgb + ',1)');
    grad.addColorStop(0.28, 'rgba(' + rgb + ',0.68)');
    grad.addColorStop(0.62, 'rgba(' + rgb + ',0.18)');
    grad.addColorStop(1.0, 'rgba(' + rgb + ',0)');
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    return c;
  }
  var SPRITE_BLUE = makeSprite('150, 200, 255');
  var SPRITE_GOLD = makeSprite('255, 226, 168');
  var SPRITE_WHITE = makeSprite('240, 248, 255');

  var dust = [];
  for (var i = 0; i < 130; i++) {
    var depth = Math.pow(Math.random(), 1.4);
    var tint = Math.random();
    dust.push({
      x: Math.random(), y: Math.random(), z: depth,
      r: 0.5 + depth * 1.6,
      alpha: 0.14 + depth * 0.55,
      ax: rand(0.008, 0.036) * (0.5 + depth),
      ay: rand(0.010, 0.042) * (0.5 + depth),
      wx: rand(0.03, 0.10), wy: rand(0.04, 0.12),
      px: rand(0, Math.PI * 2), py: rand(0, Math.PI * 2),
      tw: rand(0.35, 1.15), twp: rand(0, Math.PI * 2),
      sprite: tint > 0.8 ? SPRITE_GOLD : (tint > 0.38 ? SPRITE_BLUE : SPRITE_WHITE)
    });
  }
  var stars = [];
  for (var k = 0; k < 90; k++) {
    stars.push({
      x: Math.random(), y: Math.random(),
      r: rand(0.45, 1.2), alpha: rand(0.22, 0.72),
      tw: rand(0.4, 1.5), twp: rand(0, Math.PI * 2),
      gold: Math.random() > 0.84
    });
  }

  function resize() {
    DPR = Math.min(window.devicePixelRatio || 1, 2);
    W = window.innerWidth || 1280;
    H = window.innerHeight || 720;
    canvas.width = Math.max(1, Math.round(W * DPR));
    canvas.height = Math.max(1, Math.round(H * DPR));
    canvas.style.width = W + 'px';
    canvas.style.height = H + 'px';
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
  }

  function drawStars(t) {
    for (var i = 0; i < stars.length; i++) {
      var s = stars[i];
      var tw = 0.5 + 0.5 * Math.sin(t * s.tw + s.twp);
      ctx.globalAlpha = s.alpha * (0.4 + 0.6 * tw);
      ctx.fillStyle = s.gold ? '#FFE4A8' : '#E6F2FF';
      ctx.beginPath();
      ctx.arc(s.x * W, s.y * H, s.r * (0.85 + 0.3 * tw), 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  function drawDust(t) {
    for (var i = 0; i < dust.length; i++) {
      var p = dust[i];
      var x = (p.x + Math.sin(t * p.wx + p.px) * p.ax) * W;
      var y = (p.y + Math.cos(t * p.wy + p.py) * p.ay) * H;
      y += Math.sin(t * 0.08 + p.px * 0.5) * (3 + p.z * 8);
      var twinkle = 0.72 + 0.28 * Math.sin(t * p.tw + p.twp);
      var a = p.alpha * twinkle;
      if (a <= 0.01) { continue; }
      var size = p.r * 6.2;
      ctx.globalAlpha = a;
      ctx.drawImage(p.sprite, x - size / 2, y - size / 2, size, size);
    }
    ctx.globalAlpha = 1;
  }

  function renderFrame(t) {
    ctx.clearRect(0, 0, W, H);
    drawStars(t);
    drawDust(t);
  }

  function loop(ts) {
    if (!running) { return; }
    if (!lastTs) { lastTs = ts; }
    var dt = Math.min(0.05, (ts - lastTs) / 1000);
    lastTs = ts;
    elapsed += dt;
    renderFrame(elapsed);
    rafId = window.requestAnimationFrame(loop);
  }

  function start() {
    if (running || reduceMotion) { return; }
    running = true;
    lastTs = 0;
    rafId = window.requestAnimationFrame(loop);
  }

  function stop() {
    running = false;
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  resize();
  if (reduceMotion) {
    renderFrame(0);
  } else {
    renderFrame(0);
    start();
    window.addEventListener('resize', function () {
      resize();
      if (!running) { renderFrame(elapsed); }
    });
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) { stop(); } else { start(); }
    });
  }
})();
