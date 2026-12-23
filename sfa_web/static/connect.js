/* 服务状态页：绑定状态实时刷新（/api/v1/link/status）+ 二维码有效期倒计时（如页面含 qrBox）。
 * 外置脚本，遵守 CSP script-src 'self'；不依赖返回体的 ok 字段，只看 online 布尔。
 */
(function () {
  'use strict';

  var box = document.getElementById('qrBox');
  var badge = document.getElementById('stateBadge');
  var seen = document.getElementById('lastSeen');

  /* Gate 16B：设备信息「专属邀请码」胶囊 —— 点击一键复制并弹轻量 Toast（支持降级兜底） */
  function statusToast(text) {
    var node = document.getElementById('sfaToast');
    if (!node) {
      node = document.createElement('div');
      node.id = 'sfaToast';
      node.className = 'sfa-toast';
      node.setAttribute('role', 'status');
      document.body.appendChild(node);
    }
    node.textContent = text || '';
    node.hidden = false;
    node.classList.add('show');
    clearTimeout(node._t);
    node._t = setTimeout(function () {
      node.classList.remove('show');
      node.hidden = true;
    }, 2400);
  }

  function legacyCopy(text) {
    try {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', 'readonly');
      area.style.position = 'fixed';
      area.style.left = '-9999px';
      document.body.appendChild(area);
      area.select();
      var ok = document.execCommand('copy');
      document.body.removeChild(area);
      return !!ok;
    } catch (e) {
      return false;
    }
  }

  var inviteBtn = document.getElementById('deviceInviteBtn');
  if (inviteBtn) {
    inviteBtn.addEventListener('click', function () {
      if (inviteBtn.disabled || inviteBtn.getAttribute('data-used') === '1') { return; }
      var code = inviteBtn.getAttribute('data-code') || '';
      if (!code) { return; }
      var done = function (ok) {
        statusToast(ok ? '已复制专属邀请码' : '复制失败，请手动复制：' + code);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(code).then(function () { done(true); })
          .catch(function () { done(legacyCopy(code)); });
        return;
      }
      done(legacyCopy(code));
    });
  }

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
