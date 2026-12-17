/* 运行日志页：实时日志流（东八区时间）+ 诊断图预览。 */
(function () {
  'use strict';

  var cursor = 0;
  var paused = false;
  var buffer = [];

  function $(id) { return document.getElementById(id); }

  function esc(t) {
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function api(path, opt) {
    opt = opt || {};
    return fetch(path, {
      method: opt.method || 'GET',
      headers: Object.assign({ 'Accept': 'application/json' }, opt.headers || {}),
      credentials: 'same-origin'
    }).then(function (r) { return r.json(); });
  }

  function paint() {
    var host = $('logs');
    host.innerHTML = buffer.map(function (line) {
      var cls = /异常|失败|error|Error/.test(line.text) ? 'err'
        : (/警告|warn/.test(line.text) ? 'warn' : '');
      return '<span class="time">[' + esc(line.time || '') + ']</span> ' +
        '<span class="' + cls + '">' + esc(line.text) + '</span>';
    }).join('\n');
    host.scrollTop = host.scrollHeight;
  }

  function pollLogs() {
    api('/api/v1/logs?cursor=' + cursor).then(function (d) {
      if (!d || !d.ok) { return; }
      var lines = d.lines || [];
      if (!lines.length) { return; }
      lines.forEach(function (l) { buffer.push(l); });
      if (buffer.length > 500) { buffer = buffer.slice(-500); }
      cursor = d.cursor || cursor;
      if (!paused) { paint(); }
    }).catch(function () {});
  }

  function pollTask() {
    api('/api/v1/task').then(function (d) {
      if (!d || !d.ok) { return; }
      var t = d.task || {};
      var status = $('log-status');
      var labels = { idle: '未运行', starting: '启动中', running: '运行中', stopping: '停止中', stopped: '已停止', failed: '已失败' };
      status.textContent = labels[t.status] || t.status || '未运行';
      status.className = 'badge ' + (t.status === 'running' ? 'online' : (t.status === 'failed' ? 'danger' : 'waiting'));
      $('log-phase').textContent = t.phase || 'idle';
      $('log-live').textContent = t.message || '当前无执行操作';
    }).catch(function () {});
  }

  function loadDiagnostics() {
    var host = $('diag-thumbs');
    api('/api/v1/diagnostics').then(function (d) {
      if (!d || !d.ok) {
        host.innerHTML = '<span class="empty-cell">读取失败</span>';
        return;
      }
      var items = d.items || [];
      if (!items.length) {
        host.innerHTML = '<span class="empty-cell">暂无诊断截图。任务出现异常时会自动保存到这里。</span>';
        return;
      }
      host.innerHTML = items.map(function (it) {
        return '<a href="' + esc(it.url) + '" target="_blank" rel="noopener" title="' + esc(it.name) + '">' +
          '<img src="' + esc(it.url) + '" alt="' + esc(it.name) + '" loading="lazy"></a>';
      }).join('');
    }).catch(function () {
      host.innerHTML = '<span class="empty-cell">网络异常</span>';
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('btn-log-pause').addEventListener('click', function () {
      paused = !paused;
      this.textContent = paused ? '恢复滚动' : '暂停滚动';
      if (!paused) { paint(); }
    });
    $('btn-log-clear').addEventListener('click', function () {
      buffer = [];
      paint();
    });
    $('btn-diag-refresh').addEventListener('click', loadDiagnostics);
    pollTask();
    pollLogs();
    loadDiagnostics();
    setInterval(pollTask, 3000);
    setInterval(pollLogs, 1500);
  });
})();
