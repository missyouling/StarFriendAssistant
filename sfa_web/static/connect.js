/* 服务状态页：绑定状态实时刷新（/api/v1/link/status）+ 二维码有效期倒计时（如页面含 qrBox）。
 * 外置脚本，遵守 CSP script-src 'self'；不依赖返回体的 ok 字段，只看 online 布尔。
 */
(function () {
  'use strict';

  var box = document.getElementById('qrBox');
  var badge = document.getElementById('stateBadge');
  var seen = document.getElementById('lastSeen');
  if (!badge && !seen && !box) return;

  // Gate 10C：扫码绑定二维码已迁至连接向导；状态页无 qrBox 时仍正常轮询绑定状态
  if (box) {
    var expires = parseInt(box.getAttribute('data-expires'), 10) || 0;
    var clock = document.getElementById('countdown');
    var refresh = document.getElementById('qrRefresh');
    var done = false;
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    var tick = function () {
      var secs = expires - Math.floor(Date.now() / 1000);
      if (secs <= 0) {
        if (clock) clock.textContent = '已过期';
        if (refresh) { refresh.hidden = false; }
        if (!done) {
          done = true;
          clearInterval(timer);
        }
        return;
      }
      if (clock) clock.textContent = pad(Math.floor(secs / 60)) + ':' + pad(secs % 60);
    };
    tick();
    var timer = setInterval(tick, 1000);
  }

  function setText(id, text) {
    var el = document.getElementById(id);
    if (el) el.textContent = text;
  }

  function setState(id, text, ok) {
    var el = document.getElementById(id);
    if (!el) return;
    el.textContent = text;
    el.className = 'v ' + (ok ? 'ok' : 'bad');
  }

  function paint(data) {
    // 返回体由 /api/v1/link/status 提供：{ ok, state, online, bound, device, server_time }
    if (!data || typeof data.online !== 'boolean') return;
    var online = data.online;
    // 未绑定（含仅有占位设备的账号）：明确显示「未绑定 / 等待扫码绑定」
    var bound = data.bound === true || (data.bound === undefined && data.state !== 'unbound');

    if (badge) {
      badge.className = 'badge ' + (online ? 'online' : 'waiting');
    }
    setText('stateBadgeText', online ? '在线' : (bound ? '等待手机上线' : '等待扫码绑定'));
    setText('stateTitle', online ? '隧道在线' : (bound ? '等待手机上线' : '等待扫码绑定'));
    var dot = document.getElementById('stateDot');
    if (dot) dot.className = 'hero-dot ' + (online ? 'on' : 'wait');
    setState('stateBind', bound ? '已绑定' : '未绑定', bound);
    setState('stateLocal', online ? '运行中' : '未启动', online);
    setState('stateServer', online ? '在线' : '离线', online);

    if (seen) {
      if (data.device && data.device.last_seen_at) {
        seen.textContent = new Date(data.device.last_seen_at * 1000).toLocaleString('zh-CN', {
          hour12: false, timeZone: 'Asia/Shanghai'
        });
      } else {
        seen.textContent = '尚无';
      }
    }
  }

  function poll() {
    fetch('/api/v1/link/status', {
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) { if (data) paint(data); })
      .catch(function () { /* 网络抖动时静默，下一轮继续 */ });
  }

  poll();
  setInterval(poll, 3000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { poll(); }
  });
})();
