/* Gate 10F · 深空认证门面 60fps 粒子与星轨叠层（透明 Canvas 覆盖 2K 背景）
 *
 * 设计要点：
 *  - 3D 星尘：每颗粒子沿「连续正弦/余弦」轨迹漂移（无起止点、无模运算回绕接缝），
 *    景深 z 决定尺寸 / 透明度 / 视差幅度，叠加呼吸闪烁；任意时刻画面连续，100% 无缝。
 *  - 行星光环流粒：沿背景巨型行星光环的倾斜椭圆弧线缓慢流动。
 *  - 深空星海闪烁 + 偶发流星：右上深空呼吸星点；每 5~9 秒一道斜向流星。
 *  - 性能：按 devicePixelRatio 缩放（上限 2）、预渲染光晕精灵避免每帧创建渐变、
 *    visibilitychange 后台暂停、prefers-reduced-motion 降级为静止单帧。
 *  - 鼠标微幅 3D 视差（±10px 阻尼插值）写到 .auth-bg picture 的 CSS 变量。
 *  - 外置脚本，遵守 CSP script-src 'self'，零内联、零外部依赖。
 */
(function () {
  'use strict';

  var canvas = document.getElementById('authCosmos');
  var bgPicture = document.getElementById('authBgPicture');
  if (!canvas) { return; }

  var ctx = canvas.getContext('2d', { alpha: true });
  if (!ctx) { return; }

  var reduceMotion = false;
  try {
    reduceMotion = window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  } catch (e) { reduceMotion = false; }

  /* 背景图原始尺寸（2K）：用于把「行星光环」锚定到 object-fit: cover 后的屏幕坐标 */
  var IMG_W = 2720;
  var IMG_H = 1530;
  var BG_POS_X = 0.38;   /* 与 auth.css 的 object-position: 38% center 保持一致 */
  var BG_POS_Y = 0.50;

  /* 巨型行星光环在 2K 原图中的锚点（由主视觉图量取） */
  var RING = {
    cx: 786, cy: 425, rx: 1000, ry: 210, rot: 8 * Math.PI / 180
  };

  var W = 0, H = 0, DPR = 1;
  var rafId = 0;
  var running = false;
  var lastTs = 0;
  var elapsed = 0;        /* 累计秒（暂停期间不增长，恢复后无跳变） */
  var started = false;

  /* 预渲染光晕精灵（蓝白 / 淡金） */
  function makeSprite(rgb) {
    var size = 48;
    var c = document.createElement('canvas');
    c.width = size;
    c.height = size;
    var g = c.getContext('2d');
    var grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0.0, 'rgba(' + rgb + ',1)');
    grad.addColorStop(0.28, 'rgba(' + rgb + ',0.72)');
    grad.addColorStop(0.62, 'rgba(' + rgb + ',0.20)');
    grad.addColorStop(1.0, 'rgba(' + rgb + ',0)');
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    return c;
  }
  var SPRITE_BLUE = makeSprite('190, 224, 255');
  var SPRITE_GOLD = makeSprite('255, 228, 168');
  var SPRITE_WHITE = makeSprite('245, 250, 255');

  function rand(a, b) { return a + Math.random() * (b - a); }

  /* ---------------------------------------------------------------- 粒子数据 */
  var DUST_COUNT = 160;
  var dust = [];
  for (var i = 0; i < DUST_COUNT; i++) {
    var depth = Math.pow(Math.random(), 1.35);        /* 0 远 ~ 1 近 */
    var tint = Math.random();
    dust.push({
      x: Math.random(),
      y: Math.random(),
      z: depth,
      r: 0.55 + depth * 1.75,                         /* 光晕半径 px */
      alpha: 0.16 + depth * 0.62,
      /* 连续正弦漂移参数：角速度极小，任意时刻无缝 */
      ax: rand(0.008, 0.042) * (0.5 + depth),
      ay: rand(0.010, 0.050) * (0.5 + depth),
      wx: rand(0.035, 0.115),
      wy: rand(0.045, 0.135),
      px: rand(0, Math.PI * 2),
      py: rand(0, Math.PI * 2),
      tw: rand(0.35, 1.25),
      twp: rand(0, Math.PI * 2),
      sprite: tint > 0.78 ? SPRITE_GOLD : (tint > 0.36 ? SPRITE_BLUE : SPRITE_WHITE),
      /* 屏幕视差系数（深度越大位移越多） */
      par: 0.25 + depth * 1.15
    });
  }

  /* 行星光环流粒：沿倾斜椭圆缓慢流动 */
  var RING_COUNT = 64;
  var ring = [];
  for (var j = 0; j < RING_COUNT; j++) {
    ring.push({
      theta: rand(0, Math.PI * 2),
      speed: rand(0.018, 0.052),                      /* 弧度/秒：缓慢流动 */
      radial: rand(0.92, 1.09),                       /* 在光环带宽内 */
      r: rand(0.5, 1.35),
      alpha: rand(0.18, 0.62),
      tw: rand(0.6, 1.8),
      twp: rand(0, Math.PI * 2),
      sprite: Math.random() > 0.7 ? SPRITE_GOLD : SPRITE_BLUE
    });
  }

  /* 深空星海（右上区域呼吸星点） */
  var STAR_COUNT = 110;
  var stars = [];
  for (var k = 0; k < STAR_COUNT; k++) {
    var upperRight = k < 78;
    stars.push({
      x: upperRight ? rand(0.52, 1.0) : Math.random(),
      y: upperRight ? rand(0.02, 0.58) : Math.random(),
      r: rand(0.45, 1.25),
      alpha: rand(0.25, 0.78),
      tw: rand(0.45, 1.7),
      twp: rand(0, Math.PI * 2),
      gold: Math.random() > 0.82
    });
  }

  /* 偶发流星：每 5~9 秒一道，持续约 0.9 秒 */
  var meteor = null;
  var nextMeteorAt = rand(2.2, 5.0);

  /* ---------------------------------------------------------------- 尺寸与映射 */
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

  /* 背景图 object-fit: cover + object-position 38% 50% 的原图 → 屏幕映射 */
  function bgMap() {
    var scale = Math.max(W / IMG_W, H / IMG_H);
    var drawW = IMG_W * scale;
    var drawH = IMG_H * scale;
    var ox = -(drawW - W) * BG_POS_X;
    var oy = -(drawH - H) * BG_POS_Y;
    return { scale: scale, ox: ox, oy: oy };
  }

  /* ---------------------------------------------------------------- 绘制 */
  function drawDust(t) {
    for (var i = 0; i < dust.length; i++) {
      var p = dust[i];
      var x = (p.x + Math.sin(t * p.wx + p.px) * p.ax) * W;
      var y = (p.y + Math.cos(t * p.wy + p.py) * p.ay) * H;
      /* 柔和上升气流：在正弦漂移上叠加极缓慢的垂直呼吸，仍为连续函数 */
      y += Math.sin(t * 0.09 + p.px * 0.5) * (3 + p.z * 9);
      var twinkle = 0.72 + 0.28 * Math.sin(t * p.tw + p.twp);
      var a = p.alpha * twinkle;
      if (a <= 0.01) { continue; }
      var size = p.r * 6.4;
      ctx.globalAlpha = a;
      ctx.drawImage(p.sprite, x - size / 2, y - size / 2, size, size);
    }
    ctx.globalAlpha = 1;
  }

  function drawRing(t) {
    var m = bgMap();
    var cx = m.ox + RING.cx * m.scale;
    var cy = m.oy + RING.cy * m.scale;
    var rx = RING.rx * m.scale;
    var ry = RING.ry * m.scale;
    var cosR = Math.cos(RING.rot);
    var sinR = Math.sin(RING.rot);

    for (var i = 0; i < ring.length; i++) {
      var p = ring[i];
      var th = p.theta + t * p.speed;
      var ex = Math.cos(th) * rx * p.radial;
      var ey = Math.sin(th) * ry * p.radial;
      var x = cx + ex * cosR - ey * sinR;
      var y = cy + ex * sinR + ey * cosR;
      if (x < -40 || x > W + 40 || y < -40 || y > H + 40) { continue; }
      var a = p.alpha * (0.62 + 0.38 * Math.sin(t * p.tw + p.twp));
      if (a <= 0.02) { continue; }
      var size = p.r * 7.0;
      ctx.globalAlpha = a;
      ctx.drawImage(p.sprite, x - size / 2, y - size / 2, size, size);
    }
    ctx.globalAlpha = 1;
  }

  function drawStars(t) {
    for (var i = 0; i < stars.length; i++) {
      var s = stars[i];
      var tw = 0.5 + 0.5 * Math.sin(t * s.tw + s.twp);
      var a = s.alpha * (0.42 + 0.58 * tw);
      ctx.globalAlpha = a;
      ctx.fillStyle = s.gold ? '#FFE4A8' : '#E6F2FF';
      ctx.beginPath();
      ctx.arc(s.x * W, s.y * H, s.r * (0.85 + 0.3 * tw), 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  function drawMeteor(t, dt) {
    if (!meteor && t >= nextMeteorAt) {
      /* 从右上/上方向左下斜划 */
      var startX = rand(W * 0.58, W * 1.02);
      var startY = rand(-20, H * 0.30);
      var angle = rand(Math.PI * 0.62, Math.PI * 0.78); /* 左下方向 */
      meteor = {
        x: startX,
        y: startY,
        vx: Math.cos(angle) * rand(620, 920),
        vy: Math.sin(angle) * rand(620, 920),
        life: 0,
        maxLife: rand(0.72, 1.02),
        len: rand(110, 190),
        alpha: rand(0.55, 0.9)
      };
    }
    if (!meteor) { return; }
    meteor.life += dt;
    meteor.x += meteor.vx * dt;
    meteor.y += meteor.vy * dt;
    var p = meteor.life / meteor.maxLife;
    if (p >= 1) {
      meteor = null;
      nextMeteorAt = t + rand(5.0, 9.0);
      return;
    }
    /* 头尾渐隐：入场 0.18 淡入，出场 0.4 淡出 */
    var fade = p < 0.18 ? p / 0.18 : (p > 0.62 ? Math.max(0, (1 - p) / 0.38) : 1);
    var speed = Math.sqrt(meteor.vx * meteor.vx + meteor.vy * meteor.vy) || 1;
    var ux = meteor.vx / speed;
    var uy = meteor.vy / speed;
    var tailX = meteor.x - ux * meteor.len;
    var tailY = meteor.y - uy * meteor.len;
    var grad = ctx.createLinearGradient(meteor.x, meteor.y, tailX, tailY);
    grad.addColorStop(0, 'rgba(232, 244, 255,' + (meteor.alpha * fade).toFixed(3) + ')');
    grad.addColorStop(0.35, 'rgba(160, 205, 255,' + (meteor.alpha * fade * 0.45).toFixed(3) + ')');
    grad.addColorStop(1, 'rgba(120, 170, 255, 0)');
    ctx.strokeStyle = grad;
    ctx.lineWidth = 1.4;
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.moveTo(meteor.x, meteor.y);
    ctx.lineTo(tailX, tailY);
    ctx.stroke();
    /* 流星头部小亮点 */
    ctx.globalAlpha = meteor.alpha * fade;
    ctx.fillStyle = '#F2FAFF';
    ctx.beginPath();
    ctx.arc(meteor.x, meteor.y, 1.7, 0, Math.PI * 2);
    ctx.fill();
    ctx.globalAlpha = 1;
  }

  function renderFrame(t, dt) {
    ctx.clearRect(0, 0, W, H);
    drawStars(t);
    drawRing(t);
    drawDust(t);
    drawMeteor(t, dt);
  }

  /* ---------------------------------------------------------------- 循环与暂停 */
  function loop(ts) {
    if (!running) { return; }
    if (!lastTs) { lastTs = ts; }
    var dt = Math.min(0.05, (ts - lastTs) / 1000);   /* 限幅防切后台回来大跳 */
    lastTs = ts;
    elapsed += dt;
    renderFrame(elapsed, dt);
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

  /* ---------------------------------------------------------------- 鼠标 3D 视差 */
  var parX = 0, parY = 0, targetX = 0, targetY = 0;
  var parRaf = 0;

  function applyParallax() {
    parX += (targetX - parX) * 0.07;
    parY += (targetY - parY) * 0.07;
    if (bgPicture) {
      bgPicture.style.setProperty('--px', parX.toFixed(2) + 'px');
      bgPicture.style.setProperty('--py', parY.toFixed(2) + 'px');
    }
    if (Math.abs(targetX - parX) > 0.05 || Math.abs(targetY - parY) > 0.05) {
      parRaf = window.requestAnimationFrame(applyParallax);
    } else {
      parRaf = 0;
    }
  }

  function onPointerMove(ev) {
    if (reduceMotion) { return; }
    var nx = (ev.clientX / W) - 0.5;
    var ny = (ev.clientY / H) - 0.5;
    targetX = Math.max(-10, Math.min(10, nx * 20));
    targetY = Math.max(-10, Math.min(10, ny * 20));
    if (!parRaf) {
      parRaf = window.requestAnimationFrame(applyParallax);
    }
  }

  /* ---------------------------------------------------------------- 启动 */
  function boot() {
    if (started) { return; }
    started = true;
    resize();

    if (reduceMotion) {
      /* 降级：只画一帧静止星图，不启动循环、不响应视差 */
      renderFrame(0, 0);
      return;
    }

    renderFrame(0, 0);
    start();
    window.addEventListener('resize', function () {
      resize();
      if (!running) { renderFrame(elapsed, 0); }
    });
    window.addEventListener('pointermove', onPointerMove, { passive: true });
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        stop();
      } else {
        start();
      }
    });
  }

  boot();
})();
