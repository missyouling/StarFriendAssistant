/* 运行日志页：实时日志流（东八区时间）+ 一键复制全部日志。
 * Gate 9C：诊断截图卡片已从日志页移除（后端存储/清理逻辑保留），
 * 工具条新增复制按钮，兼容 HTTPS Clipboard API 与降级 execCommand 复制。
 */
(function () {
  'use strict';

  var cursor = 0;
  var lastSeq = 0;          // Gate 20D：已渲染的最大日志 seq，严格去重防止整段重复追加
  var paused = false;
  var buffer = [];
  var lineLimit = 500;      // Gate 21G：日志条数上限（100~5000，默认 500，与后端缓冲 / API 同步）
  var LINE_PRESETS = [200, 500, 1000, 2000];
  var savingLimit = false;
  var polling = false;      // Gate 20D：单飞闸门，避免慢响应并发轮询用同一 cursor 重复回放
  var pendingPoll = false;
  var windowGen = 0;        // Gate 21G：窗口重载代次，作废重载前仍在途的旧响应（防止 cursor 串位）
  var started = false;      // Gate 20D：单实例初始化，防止重复绑定定时器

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
      credentials: 'same-origin',
      body: opt.body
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

  /* Gate 21G：日志条数上限（预设 200/500/1000/2000 或自定义 100~5000） */
  function normalizeLineLimit(value) {
    var n = parseInt(value, 10);
    if (!isFinite(n)) { return 500; }
    if (n < 100) { n = 100; }
    if (n > 5000) { n = 5000; }
    return n;
  }
  function syncLimitControls() {
    var sel = $('logLinesLimit');
    var custom = $('logLinesLimitCustom');
    if (sel) {
      var preset = LINE_PRESETS.indexOf(lineLimit) >= 0;
      if (preset) {
        sel.value = String(lineLimit);
      } else {
        if (!document.querySelector('#logLinesLimit option[value="custom"]')) {
          var opt = document.createElement('option');
          opt.value = 'custom';
          opt.textContent = '自定义';
          sel.appendChild(opt);
        }
        sel.value = 'custom';
      }
    }
    if (custom) {
      custom.hidden = !(sel && sel.value === 'custom');
      if (!custom.hidden) { custom.value = String(lineLimit); }
    }
  }
  function applyLineLimit(value) {
    var next = normalizeLineLimit(value);
    lineLimit = next;
    if (buffer.length > lineLimit) { buffer = buffer.slice(-lineLimit); }
    syncLimitControls();
    if (!paused) { paint(); }
    return lineLimit;
  }
  function reloadLogsWindow() {
    windowGen += 1;
    buffer = [];
    cursor = 0;
    lastSeq = 0;
    pendingPoll = false;
    if (!paused) { paint(); }
    pollLogs();
  }
  function saveLineLimit(value) {
    var next = normalizeLineLimit(value);
    if (savingLimit) { return; }
    if (next === lineLimit) { applyLineLimit(next); return; }
    savingLimit = true;
    api('/api/v1/settings/user', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ log_lines_limit: next })
    }).then(function (d) {
      savingLimit = false;
      if (!d || !d.ok) {
        applyLineLimit(lineLimit);
        toast((d && (d.msg || d.error)) || '条数上限保存失败', 'err');
        return;
      }
      var saved = Number(d.settings && d.settings.log_lines_limit) || next;
      applyLineLimit(saved);
      reloadLogsWindow();
      toast('日志条数上限已设为 ' + lineLimit + ' 条', 'ok');
    }).catch(function () {
      savingLimit = false;
      applyLineLimit(lineLimit);
      toast('网络异常，条数上限未保存', 'err');
    });
  }
  function loadLineLimit() {
    api('/api/v1/settings/user').then(function (d) {
      if (!d || !d.ok || !d.settings) { syncLimitControls(); return; }
      var saved = normalizeLineLimit(d.settings.log_lines_limit);
      if (saved !== lineLimit) { applyLineLimit(saved); }
      syncLimitControls();
      // Gate 21G：按已保存上限重拉整个日志窗口，消除首次默认 500 请求与设置回填的竞态
      reloadLogsWindow();
    }).catch(function () { syncLimitControls(); });
  }

  function pollLogs() {
    if (polling) { pendingPoll = true; return; }
    polling = true;
    var gen = windowGen;
    api('/api/v1/logs?cursor=' + cursor + '&limit=' + lineLimit).then(function (d) {
      if (gen !== windowGen) { return; }   // 已发起窗口重载：丢弃旧代次响应
      if (!d || !d.ok) { return; }
      var serverLimit = Number(d.limit) || 0;
      if (serverLimit > 0 && serverLimit !== lineLimit) {
        lineLimit = normalizeLineLimit(serverLimit);
        syncLimitControls();
      }
      var lines = d.lines || [];
      var fresh = [];
      lines.forEach(function (l) {
        var seq = Number(l && l.seq) || 0;
        if (seq && seq <= lastSeq) { return; }   // 已渲染过的 seq 绝不重复追加
        if (seq > lastSeq) { lastSeq = seq; }
        fresh.push(l);
      });
      if (fresh.length) {
        fresh.forEach(function (l) { buffer.push(l); });
        if (buffer.length > lineLimit) { buffer = buffer.slice(-lineLimit); }
        if (!paused) { paint(); }
      }
      var next = Number(d.cursor) || 0;
      if (next > cursor) { cursor = next; }
      if (next > lastSeq) { lastSeq = next; }
    }).catch(function () {}).then(function () {
      polling = false;
      if (pendingPoll) { pendingPoll = false; pollLogs(); }
    });
  }

  /* Gate 10A：顶部状态条每秒按绝对时间戳 wake_at 刷新倒计时 */
  var lastTaskMessage = '';
  var lastWakeAt = 0;

  /* Gate 11A：阶段中文化（与 monitor.js 同一份映射，界面不露英文枚举） */
  var PHASE_ZH = {
    idle: '空闲', starting: '启动中', preparing: '检查画面', inspecting: '识别地块',
    inspect: '识别地块', harvesting: '收获中', harvest: '收获中', planting: '播种中',
    sow: '播种中', sowing: '播种中', ordering: '清点订单', orders: '清点订单',
    waiting: '等待唤醒', waking: '正在唤醒', recovering: '自愈恢复',
    stopping: '停止中', stopped: '已停止', failed: '执行失败', running: '运行中'
  };

  function phaseLabel(phase, fallback) {
    var text = String(phase || '').trim();
    if (!text) { return fallback || '空闲'; }
    var key = text.toLowerCase();
    if (Object.prototype.hasOwnProperty.call(PHASE_ZH, key)) { return PHASE_ZH[key]; }
    if (/[\u4e00-\u9fff]/.test(text)) { return text; }
    return fallback || '处理中';
  }

  function paintTaskLive() {
    var el = $('log-live');
    if (!el) { return; }
    var text = lastTaskMessage || '当前无执行操作';
    var fmt = window.SfaTaskCountdown && window.SfaTaskCountdown.formatMessage;
    el.textContent = fmt ? fmt(text, lastWakeAt) : text;
  }

  function pollTask() {
    api('/api/v1/task').then(function (d) {
      if (!d || !d.ok) { return; }
      var t = d.task || {};
      var status = $('log-status');
      var labels = { idle: '未运行', starting: '启动中', running: '运行中', stopping: '停止中', stopped: '已停止', failed: '已失败' };
      status.textContent = labels[t.status] || t.status || '未运行';
      status.className = 'badge ' + (t.status === 'running' ? 'online' : (t.status === 'failed' ? 'danger' : 'waiting'));
      $('log-phase').textContent = t.phase_label || phaseLabel(t.phase, '空闲');
      lastTaskMessage = t.message || '';
      lastWakeAt = Number(t.wake_at) || 0;
      paintTaskLive();
    }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 一键复制 */
  function plainText() {
    return buffer.map(function (line) {
      return '[' + (line.time || '') + '] ' + (line.text || '');
    }).join('\n');
  }

  function toast(text, kind) {
    var el = $('log-copy-toast');
    if (!el) { return; }
    el.textContent = text;
    el.className = 'copy-toast' + (kind ? ' ' + kind : '');
    el.hidden = false;
    clearTimeout(toast._timer);
    toast._timer = setTimeout(function () { el.hidden = true; }, 1800);
  }

  function legacyCopy(text) {
    try {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      var ok = document.execCommand('copy');
      document.body.removeChild(area);
      return !!ok;
    } catch (e) {
      return false;
    }
  }

  function copyAll() {
    var text = plainText();
    if (!text) {
      toast('暂无日志', 'warn');
      return;
    }
    function done(ok) {
      toast(ok ? '已复制 ' + buffer.length + ' 行日志' : '复制失败，请手动选中复制', ok ? 'ok' : 'err');
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () {
        done(legacyCopy(text));
      });
    } else {
      done(legacyCopy(text));
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (started) { return; }
    started = true;
    $('btn-log-pause').addEventListener('click', function () {
      paused = !paused;
      // Gate 11B：纯图标按钮，用 aria-pressed + title/aria-label 表达暂停/继续状态
      this.setAttribute('aria-pressed', paused ? 'true' : 'false');
      this.setAttribute('aria-label', paused ? '继续滚动' : '暂停滚动');
      this.setAttribute('title', paused ? '继续滚动' : '暂停滚动');
      if (!paused) { paint(); }
    });
    $('btn-log-clear').addEventListener('click', function () {
      // Gate 14G：真正的清空 —— 调用服务端权威接口清空该用户 500 条全局循环日志，
      // 切页、刷新、Web 与 App 端均真正为空，不再回显旧日志。
      var clearNow = function () {
        api('/api/v1/logs/clear', { method: 'POST', headers: { 'Content-Type': 'application/json' } })
          .then(function (d) {
            if (!d || !d.ok) {
              toast('清空失败，请稍后重试', 'err');
              return;
            }
            buffer = [];
            cursor = Number(d.cursor) || 0;
            lastSeq = cursor;
            paint();
            toast('已清空全部运行日志', 'ok');
          }).catch(function () {
            toast('网络异常，日志未清空', 'err');
          });
      };
      if (window.SfaConfirm) {
        window.SfaConfirm.open({
          title: '清空日志',
          message: '将清空该账号的全部运行日志（Web 与 App 同步清空，不可恢复），确认清空吗？',
          okText: '确认清空',
          danger: true,
          onConfirm: clearNow
        });
      } else {
        clearNow();
      }
    });
    if ($('btn-log-copy')) { $('btn-log-copy').addEventListener('click', copyAll); }
    if ($('logLinesLimit')) {
      $('logLinesLimit').addEventListener('change', function () {
        var value = this.value;
        var custom = $('logLinesLimitCustom');
        if (value === 'custom') {
          if (custom) {
            custom.hidden = false;
            custom.value = String(lineLimit);
            custom.focus();
            if (custom.select) { custom.select(); }
          }
          return;
        }
        if (custom) { custom.hidden = true; }
        saveLineLimit(Number(value));
      });
    }
    if ($('logLinesLimitCustom')) {
      var commitCustom = function () {
        var next = normalizeLineLimit(this.value);
        this.value = String(next);
        saveLineLimit(next);
      };
      $('logLinesLimitCustom').addEventListener('change', commitCustom);
      $('logLinesLimitCustom').addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') { ev.preventDefault(); commitCustom.call(this); }
      });
    }
    syncLimitControls();
    loadLineLimit();
    pollTask();
    pollLogs();
    setInterval(pollTask, 3000);
    setInterval(pollLogs, 1500);
    setInterval(function () {
      if (!document.hidden) { paintTaskLive(); }
    }, 1000);
  });
})();
