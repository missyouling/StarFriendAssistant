/* Gate 9A 顶栏：纯图标按钮（主题切换 / 设置 / 退出），单按钮双主题切换。
 * Gate 11B：三态循环主题 —— 鸿蒙晴昼（太阳）→ 星穹温室（月亮）→ 自动切换（日夜自适应）→ 循环。
 *   自动模式按本地时间换算：06:00~18:59 浅色（daylight），19:00~05:59 深色（orbital），
 *   每分钟检测一次，跨过日夜分界点自动切换。
 * 主题偏好同步保存到 /api/v1/settings/user（EventBus 广播给其他端），
 * 外置脚本遵守 CSP script-src 'self'；首屏主题由服务端 data-theme 注入。 */
(function () {
  'use strict';

  var KEY = 'sfa-theme';
  var NAMES = { orbital: '星穹温室', daylight: '鸿蒙晴昼', auto: '自动切换' };
  var CYCLE = ['daylight', 'orbital', 'auto'];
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

  function normalizePref(value) {
    return (value === 'daylight' || value === 'auto') ? value : 'orbital';
  }

  /* 偏好原值：优先 data-theme-pref，旧页面回退 data-theme */
  function pref() {
    var raw = root.getAttribute('data-theme-pref');
    if (raw) { return normalizePref(raw); }
    return root.getAttribute('data-theme') === 'daylight' ? 'daylight' : 'orbital';
  }

  /* 实际渲染主题：auto 模式按本地时间换算（06:00~18:59 浅色，19:00~05:59 深色） */
  function effectiveTheme(value) {
    if (value === 'auto') {
      var hour = new Date().getHours();
      return (hour >= 6 && hour < 19) ? 'daylight' : 'orbital';
    }
    return value === 'daylight' ? 'daylight' : 'orbital';
  }

  function nextPref(value) {
    var idx = CYCLE.indexOf(value);
    return CYCLE[(idx + 1) % CYCLE.length];
  }

  function paint(value) {
    var next = nextPref(value);
    var actual = effectiveTheme(value);
    if (btn) {
      btn.setAttribute('title', '当前：' + NAMES[value] + '（点击切换到' + NAMES[next] + '）');
      btn.setAttribute('aria-label',
        '当前主题 ' + NAMES[value] + '，点击切换到' + NAMES[next]);
      btn.setAttribute('aria-pressed', String(actual === 'daylight'));
      btn.setAttribute('data-theme-pref-state', value);
    }
  }

  function persist(value) {
    try {
      fetch('/api/v1/settings/user', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ theme: value, client_id: clientId(), source: 'web' })
      }).catch(function () { /* 离线时仅本地生效，下次保存再同步 */ });
    } catch (e) { /* 忽略网络错误 */ }
  }

  function apply(value, sync) {
    var normalized = normalizePref(value);
    var actual = effectiveTheme(normalized);
    root.setAttribute('data-theme-pref', normalized);
    root.setAttribute('data-theme', actual);
    try { localStorage.setItem(KEY, normalized); } catch (e) { /* 隐私模式忽略 */ }
    paint(normalized);
    try {
      document.dispatchEvent(new CustomEvent('sfa-theme-change', {
        detail: { theme: actual, pref: normalized }
      }));
    } catch (e) { /* 旧浏览器忽略 */ }
    if (sync) { persist(normalized); }
  }

  paint(pref());
  if (btn) {
    btn.addEventListener('click', function () { apply(nextPref(pref()), true); });
  }

  /* Gate 11B：自动模式定时检测（每分钟一次，跨过 06:00 / 19:00 分界点时自动切换） */
  function autoTick() {
    if (pref() !== 'auto') { return; }
    var actual = effectiveTheme('auto');
    if (root.getAttribute('data-theme') !== actual) {
      root.setAttribute('data-theme', actual);
      paint('auto');
      try {
        document.dispatchEvent(new CustomEvent('sfa-theme-change', {
          detail: { theme: actual, pref: 'auto' }
        }));
      } catch (e) { /* 旧浏览器忽略 */ }
    }
  }
  setInterval(autoTick, 60000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { autoTick(); }
  });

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
          if (settings.theme && settings.theme !== pref()) {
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
    current: pref,
    actual: function () { return root.getAttribute('data-theme') === 'daylight' ? 'daylight' : 'orbital'; },
    apply: function (theme) { apply(theme, false); },
    persist: persist,
    clientId: clientId,
    next: nextPref
  };
})();
