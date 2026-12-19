/* Gate 10A：顶部状态条实时倒计时（全站统一）。
 * 后端 /api/v1/metrics 与 /api/v1/task 返回绝对唤醒时间戳 wake_at（epoch 秒），
 * 前端每秒按 wake_at - Date.now()/1000 重算剩余时间，把状态文案里的
 * 「约 120 秒后…」替换成「约 01:02:47 后…」，无需手动刷新页面。
 * 外置脚本，遵守 CSP script-src 'self'。
 */
(function () {
  'use strict';

  function pad(n) { return n < 10 ? '0' + n : '' + n; }

  function hms(total) {
    var sec = Math.max(0, Math.floor(Number(total) || 0));
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec % 60;
    return pad(h) + ':' + pad(m) + ':' + pad(s);
  }

  /** 剩余秒数（按绝对时间戳，秒级）；wake_at 无效返回 null。 */
  function remaining(wakeAt) {
    var target = Number(wakeAt);
    if (!isFinite(target) || target <= 0) { return null; }
    return Math.max(0, target - Math.floor(Date.now() / 1000));
  }

  /** 把「约 N 秒后」替换为「约 HH:MM:SS 后」；到点后显示「即将开始」。 */
  function formatMessage(text, wakeAt) {
    var raw = String(text == null ? '' : text);
    if (!raw) { return raw; }
    var left = remaining(wakeAt);
    if (left === null) { return raw; }
    if (left <= 0) { return raw.replace(/约\s*\d+\s*秒后/, '即将开始'); }
    var hhmmss = hms(left);
    if (/约\s*\d+\s*秒后/.test(raw)) {
      return raw.replace(/约\s*\d+\s*秒后/, '约 ' + hhmmss + ' 后');
    }
    if (/约\s*\d{2}:\d{2}:\d{2}\s*后/.test(raw)) {
      return raw.replace(/约\s*\d{2}:\d{2}:\d{2}\s*后/, '约 ' + hhmmss + ' 后');
    }
    return raw;
  }

  window.SfaTaskCountdown = {
    hms: hms,
    remaining: remaining,
    formatMessage: formatMessage
  };
})();
