(function () {
  var badge = document.getElementById('taskBadge');
  var message = document.getElementById('taskMessage');
  var capacity = document.getElementById('taskCapacity');
  var msg = document.getElementById('taskMsg');
  var startBtn = document.getElementById('startBtn');
  var stopBtn = document.getElementById('stopBtn');
  var pane = document.getElementById('logs');
  var cursor = 0;
  var labels = {
    idle: '未运行', starting: '启动中', running: '运行中',
    stopping: '停止中', stopped: '已停止', failed: '已失败'
  };

  function say(text, good) {
    if (!msg) return;
    msg.textContent = text;
    msg.className = 'msg show' + (good ? ' ok' : '');
    setTimeout(function () { msg.className = 'msg'; }, 4000);
  }

  function paintBadge(status) {
    if (!badge) return;
    badge.textContent = labels[status] || status;
    badge.className = 'badge ' + (status === 'running' ? 'online' : 'waiting');
  }

  function paintTask(data) {
    if (!data || !data.task) return;
    paintBadge(data.task.status);
    if (message) message.textContent = data.task.message || '—';
    if (capacity && data.capacity) {
      capacity.textContent = data.capacity.running + ' / ' + data.capacity.max;
    }
    if (startBtn) startBtn.disabled = !!data.task.running;
    if (stopBtn) stopBtn.disabled = !data.task.running;
  }

  function pollTask() {
    fetch('/api/v1/task', { headers: { 'Accept': 'application/json' } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(paintTask)
      .catch(function () {});
  }

  function pollLogs() {
    fetch('/api/v1/logs?cursor=' + cursor, { headers: { 'Accept': 'application/json' } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) {
        if (!data || !data.lines || !data.lines.length) return;
        cursor = data.cursor;
        var text = data.lines.map(function (line) {
          var at = line.time || new Date(line.at * 1000).toLocaleTimeString('zh-CN',
            { hour12: false, timeZone: 'Asia/Shanghai' });
          return '[' + at + '] ' + line.text;
        }).join('\n');
        pane.textContent = pane.textContent === '（暂无日志）' ? text : pane.textContent + '\n' + text;
        pane.scrollTop = pane.scrollHeight;
      })
      .catch(function () {});
  }

  function act(path) {
    return fetch(path, { method: 'POST', headers: { 'Accept': 'application/json' } })
      .then(function (res) { return res.json(); })
      .then(function (data) {
        if (data.ok) {
          say(path.indexOf('stop') > 0 ? '已发送停止请求' : '任务已启动', true);
          pollTask();
          pollLogs();
        } else {
          say(data.msg || '操作失败', false);
        }
      })
      .catch(function () { say('网络异常，请稍后再试', false); });
  }

  if (startBtn) startBtn.addEventListener('click', function () { act('/api/v1/task/start'); });
  if (stopBtn) stopBtn.addEventListener('click', function () { act('/api/v1/task/stop'); });

  pollTask();
  pollLogs();
  setInterval(pollTask, 3000);
  setInterval(pollLogs, 2000);
})();