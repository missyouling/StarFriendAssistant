/* Gate 9A 顶栏：纯图标按钮（主题切换 / 设置 / 退出），单按钮双主题切换。
 * 主题切换同步保存到 /api/v1/settings/user（EventBus 广播给其他端），
 * 外置脚本遵守 CSP script-src 'self'；首屏主题由服务端 data-theme 注入。 */
(function () {
  'use strict';

  var KEY = 'sfa-theme';
  var NAMES = { orbital: '星穹温室', daylight: '鸿蒙晴昼' };
  var root = document.documentElement;
  var btn = document.querySelector('[data-theme-toggle]');

  function clientId() {
    if (window.SFA_CLIENT_ID) { return window.SFA_CLIENT_ID; }
    var id;
    try {
      var buf = new Uint8Array(8);
      if (window.crypto && window.crypto.getRandomValues) {
        window.crypto.getRandomValues(buf);
      }
      id = 'web-';
      for (var i = 0; i < buf.length; i++) {
        id += ('0' + buf[i].toString(16)).slice(-2);
      }
    } catch (e) {
      id = 'web-' + Date.now().toString(36) + '-' + Math.floor(Math.random() * 1e9).toString(36);
    }
    window.SFA_CLIENT_ID = id;
    return id;
  }

  function current() {
    var value = root.getAttribute('data-theme');
    return value === 'daylight' ? 'daylight' : 'orbital';
  }

  function other(theme) {
    return theme === 'daylight' ? 'orbital' : 'daylight';
  }

  function paint(theme) {
    var next = other(theme);
    if (btn) {
      btn.setAttribute('title', '切换到' + NAMES[next]);
      btn.setAttribute('aria-label',
        '当前主题 ' + NAMES[theme] + '，点击切换到' + NAMES[next]);
      btn.setAttribute('aria-pressed', String(theme === 'daylight'));
    }
  }

  function persist(theme) {
    try {
      fetch('/api/v1/settings/user', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ theme: theme, client_id: clientId(), source: 'web' })
      }).catch(function () { /* 离线时仅本地生效，下次保存再同步 */ });
    } catch (e) { /* 忽略网络错误 */ }
  }

  function apply(theme, sync) {
    var normalized = theme === 'daylight' ? 'daylight' : 'orbital';
    root.setAttribute('data-theme', normalized);
    try { localStorage.setItem(KEY, normalized); } catch (e) { /* 隐私模式忽略 */ }
    paint(normalized);
    try {
      document.dispatchEvent(new CustomEvent('sfa-theme-change', { detail: { theme: normalized } }));
    } catch (e) { /* 旧浏览器忽略 */ }
    if (sync) { persist(normalized); }
  }

  paint(current());
  if (btn) {
    btn.addEventListener('click', function () { apply(other(current()), true); });
  }

  /* 跨端主题同步：监听 EventBus 的 user_settings_updated（忽略本端自己发出的回声） */
  try {
    if (window.EventSource && document.getElementById('settingsLink')) {
      var source = new EventSource('/api/v1/events/stream');
      source.onmessage = function (ev) {
        try {
          var data = JSON.parse(ev.data);
          if (!data || data.type !== 'user_settings_updated') { return; }
          if (data.origin_client_id && data.origin_client_id === clientId()) { return; }
          var settings = data.settings || {};
          if (settings.theme && settings.theme !== current()) {
            apply(settings.theme, false);
          }
          try {
            document.dispatchEvent(new CustomEvent('sfa-user-settings', { detail: data }));
          } catch (e) { /* 旧浏览器忽略 */ }
        } catch (e) { /* 心跳/非法帧忽略 */ }
      };
    }
  } catch (e) { /* 无 EventSource 时仅本地生效 */ }

  window.SfaTheme = {
    current: current,
    apply: function (theme) { apply(theme, false); },
    persist: persist,
    clientId: clientId
  };
})();
