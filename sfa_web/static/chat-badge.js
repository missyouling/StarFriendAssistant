/* Gate 14B · 侧边栏「聊天交流」未读红点：全站共享
 *  - 首屏读取 /api/v1/chat/unread；
 *  - 复用 /ws/chat 实时推送（unread 事件），断线 5 秒后自动重连；
 *  - 外置脚本，遵守 CSP script-src 'self'；零内联脚本。
 */
(function () {
  'use strict';

  var badge = document.getElementById('railChatUnread');
  var link = document.getElementById('railChatLink');
  if (!badge || !link) { return; }

  function paint(total) {
    var n = Number(total) || 0;
    if (n <= 0) {
      badge.hidden = true;
      badge.textContent = '0';
      link.removeAttribute('data-unread');
      return;
    }
    badge.hidden = false;
    badge.textContent = n > 99 ? '99+' : String(n);
    link.setAttribute('data-unread', String(n));
  }

  function fetchUnread() {
    fetch('/api/v1/chat/unread', { credentials: 'same-origin' })
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (d) { if (d && d.ok) { paint(d.total); } })
      .catch(function () { /* 忽略网络错误 */ });
  }

  var ws = null;
  var retryTimer = null;
  var stopped = false;

  function connect() {
    if (stopped || ws) { return; }
    var proto = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
    try {
      ws = new WebSocket(proto + window.location.host + '/ws/chat');
    } catch (e) {
      ws = null;
      scheduleReconnect();
      return;
    }
    ws.onopen = function () {
      try { ws.send(JSON.stringify({ type: 'ping' })); } catch (e) { /* ignore */ }
    };
    ws.onmessage = function (ev) {
      var data = null;
      try { data = JSON.parse(ev.data); } catch (e) { data = null; }
      if (!data) { return; }
      if (data.type === 'unread' || data.type === 'hello' || data.type === 'read') {
        // Gate 14H：hello 帧历史上只带 total_unread，曾把红点误清成 0（一闪而逝）；两者都兼容
        // Gate 15A：read 帧携带同账号跨端已读后的最新未读总数，红点立即清零
        var total = data.total;
        if (total === undefined || total === null) { total = data.total_unread; }
        if (total !== undefined && total !== null) { paint(total); }
      } else if (data.type === 'message') {
        fetchUnread();
      } else if (data.type === 'kicked') {
        stopped = true;
        paint(0);
      }
    };
    ws.onclose = function () {
      ws = null;
      if (!stopped) { scheduleReconnect(); }
    };
    ws.onerror = function () {
      if (ws) { try { ws.close(); } catch (e) { /* ignore */ } }
    };
  }

  function scheduleReconnect() {
    if (stopped || retryTimer) { return; }
    retryTimer = window.setTimeout(function () {
      retryTimer = null;
      connect();
    }, 5000);
  }

  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) {
      fetchUnread();
      if (!ws && !stopped) { connect(); }
    }
  });

  fetchUnread();
  connect();
})();
