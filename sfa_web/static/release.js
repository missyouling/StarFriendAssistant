/* 连接页「客户端版本与远程升级」卡片：读 /api/v1/metrics 的版本与升级状态，
 * 点击按钮经确认后调用 POST /api/v1/app/upgrade/push。
 * 外置脚本，遵守 CSP script-src 'self'；仅页面可见时 3 秒轮询。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }
  var panel = $('clientReleasePanel');
  if (!panel) { return; }

  var timer = null;
  var busy = false;

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) { return n.toFixed(0) + ' B'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB'; }
    return (n / 1024 / 1024).toFixed(2) + ' MB';
  }

  function fmtTime(ts) {
    var n = Number(ts) || 0;
    if (n <= 0) { return '尚无'; }
    try {
      return new Date(n * 1000).toLocaleString('zh-CN', {
        hour12: false, timeZone: 'Asia/Shanghai'
      });
    } catch (e) {
      return String(n);
    }
  }

  var STATUS_TEXT = {
    idle: '空闲',
    pushing: '正在传输安装包',
    verifying: '正在校验 SHA256',
    installing: '手机正在安装并重启',
    done: '安装完成，新版本已重连',
    failed: '升级失败'
  };

  function paint(d) {
    var latest = d.latest_release || {};
    var badge = $('relBadge');
    var latestEl = $('relLatest');
    var deviceEl = $('relDevice');
    var statusEl = $('relStatus');
    var timeEl = $('relTime');
    var hint = $('relHint');
    var btn = $('btnPushUpgrade');

    if (latest.available) {
      if (latestEl) {
        latestEl.textContent = 'v' + (latest.version_name || '?')
          + '（' + (latest.version_code || 0) + '）· ' + fmtBytes(latest.size_bytes);
      }
      if (timeEl) { timeEl.textContent = fmtTime(latest.updated_at); }
      if (badge) {
        badge.textContent = d.has_update ? '有新版本' : '已是最新';
        badge.className = 'badge ' + (d.has_update ? 'waiting' : 'online');
      }
    } else {
      if (latestEl) { latestEl.textContent = '版本库暂无安装包'; }
      if (timeEl) { timeEl.textContent = '尚无'; }
      if (badge) {
        badge.textContent = '无可用包';
        badge.className = 'badge';
      }
    }

    var code = Number(d.app_version_code) || 0;
    var name = d.app_version_name || '';
    if (deviceEl) {
      deviceEl.textContent = code > 0
        ? ('v' + (name || '?') + '（' + code + '）')
        : '旧版客户端（未上报版本）';
    }

    var up = d.upgrade || {};
    if (statusEl) {
      statusEl.textContent = (STATUS_TEXT[up.status] || up.status || '空闲')
        + (up.message ? ' · ' + up.message : '');
    }
    if (hint) {
      if (!d.tunnel_online) {
        hint.textContent = '隧道不在线，无法推送';
      } else if (!latest.available) {
        hint.textContent = '请先上传已签名安装包';
      } else if (up.status === 'pushing' || up.status === 'verifying' || up.status === 'installing') {
        hint.textContent = '升级进行中…';
      } else if (d.has_update) {
        hint.textContent = '可推送新版本到手机';
      } else {
        hint.textContent = '手机已是版本库最新版本';
      }
    }
    if (btn) {
      btn.disabled = busy || !d.tunnel_online || !latest.available
        || up.status === 'pushing' || up.status === 'verifying' || up.status === 'installing';
    }
  }

  function poll() {
    fetch('/api/v1/metrics', {
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d && d.ok) { paint(d); } })
      .catch(function () {});
  }

  function pushUpgrade() {
    var ok = window.confirm(
      '确认推送最新客户端到手机？\n\n安装期间手机端鸿蒙星空会被重启，隧道会短暂断开约 10～30 秒后自动重连。');
    if (!ok) { return; }
    busy = true;
    var btn = $('btnPushUpgrade');
    if (btn) { btn.disabled = true; }
    fetch('/api/v1/app/upgrade/push', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      credentials: 'same-origin',
      body: '{}'
    })
      .then(function (r) { return r.json().then(function (b) { return { status: r.status, body: b }; }); })
      .then(function (res) {
        var hint = $('relHint');
        if (res.body && res.body.ok) {
          if (hint) { hint.textContent = '已开始推送，请等待手机重连'; }
        } else {
          var msg = (res.body && (res.body.msg || res.body.error)) || '推送失败';
          if (hint) { hint.textContent = msg; }
          window.alert(msg);
        }
        busy = false;
        poll();
      })
      .catch(function () {
        busy = false;
        if ($('relHint')) { $('relHint').textContent = '网络异常，请稍后重试'; }
        poll();
      });
  }

  function start() {
    if (timer !== null) { return; }
    poll();
    timer = setInterval(poll, 3000);
  }

  function stop() {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  }

  var btn = $('btnPushUpgrade');
  if (btn) { btn.addEventListener('click', pushUpgrade); }
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { stop(); } else { start(); }
  });
  if (!document.hidden) { start(); }
})();
