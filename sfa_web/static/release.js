/* 连接页「客户端版本与远程升级」卡片：读 /api/v1/metrics 的版本与升级状态，
 * 点击按钮经页内确认弹窗后调用 POST /api/v1/app/upgrade/push。
 * 外置脚本，遵守 CSP script-src 'self'；仅页面可见时轮询。
 *
 * 2026-12-18 热修：
 *   - 弃用浏览器原生阻塞式确认框 / 提示框（部分内置浏览器与 WebView 会静默拦截，
 *     表现为「点击后无反应」），改为页内弹窗 + 内联提示，任何失败都有可见反馈；
 *   - 点击后立刻置按钮「推送中…」禁用态，并按后端阶段实时刷新进度文字
 *     （传包中 → 校验中 → 安装重启中 → 已完成）；
 *   - 修正文案笔误：被重启的客户端名称改为「星空助手」。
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
    verifying: '正在校验安装包',
    installing: '手机正在安装并重启',
    done: '安装完成，新版本已重连',
    failed: '升级失败'
  };

  /* 进度步骤文案：传包中 → 校验中 → 安装重启中 → 已完成 */
  var STAGE_TEXT = {
    pushing: '传包中…',
    verifying: '校验中…',
    installing: '安装重启中…',
    done: '已完成',
    failed: '失败'
  };

  function setHint(text, kind) {
    var hint = $('relHint');
    if (!hint) { return; }
    hint.textContent = text || '';
    hint.className = 'hint' + (kind ? ' ' + kind : '');
  }

  /* Gate 11B：通道 B（frp助手）无需无线推送升级；未绑定时也不残留升级完成文案 */
  function isFrpChannel(d) {
    var channel = d && d.tunnel_channel;
    if (!channel) {
      channel = panel.getAttribute('data-channel') || '';
    }
    if (!channel && window.SfaChannel) { channel = window.SfaChannel; }
    return channel === 'frp';
  }

  function isBound(d) {
    if (d && typeof d.tunnel_bound === 'boolean') { return d.tunnel_bound; }
    return panel.getAttribute('data-bound') === '1';
  }

  function paintNotApplicable() {
    var badge = $('relBadge');
    var latestEl = $('relLatest');
    var deviceEl = $('relDevice');
    var statusEl = $('relStatus');
    var timeEl = $('relTime');
    var btn = $('btnPushUpgrade');
    var notice = $('relNotice');
    if (badge) {
      badge.textContent = '不适用';
      badge.className = 'badge';
    }
    if (latestEl) { latestEl.textContent = 'frp助手不使用无线推送升级'; }
    if (deviceEl) { deviceEl.textContent = '不适用'; }
    if (statusEl) { statusEl.textContent = '不适用'; }
    if (timeEl) { timeEl.textContent = '尚无'; }
    if (notice) { notice.hidden = true; }
    if (btn) {
      btn.disabled = true;
      btn.textContent = '推送最新客户端到手机';
    }
    setHint('frp助手无需无线推送升级', '');
  }

  function paintUnbound() {
    var badge = $('relBadge');
    var btn = $('btnPushUpgrade');
    var statusEl = $('relStatus');
    if (badge) {
      badge.textContent = '未绑定';
      badge.className = 'badge';
    }
    if (statusEl) { statusEl.textContent = '空闲'; }
    if (btn) {
      btn.disabled = true;
      btn.textContent = '推送最新客户端到手机';
    }
    // 未绑定时绝不显示残留的「升级完成，手机已重连」
    setHint('绑定设备并启动隧道后可推送升级', '');
  }

  function paint(d) {
    if (isFrpChannel(d)) {
      paintNotApplicable();
      return;
    }
    if (!isBound(d)) {
      paintUnbound();
      return;
    }
    var latest = d.latest_release || {};
    var badge = $('relBadge');
    var latestEl = $('relLatest');
    var deviceEl = $('relDevice');
    var statusEl = $('relStatus');
    var timeEl = $('relTime');
    var btn = $('btnPushUpgrade');
    var notice = $('relNotice');
    if (notice) { notice.hidden = false; }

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
    var running = up.status === 'pushing' || up.status === 'verifying' || up.status === 'installing';
    if (statusEl) {
      var stage = STAGE_TEXT[up.status];
      var label = STATUS_TEXT[up.status] || up.status || '空闲';
      statusEl.textContent = (stage ? label + '（' + stage + '）' : label)
        + (up.message ? ' · ' + up.message : '');
    }

    if (busy) {
      // 请求进行中或已触发升级：按钮文案与进度实时刷新，不被旧状态覆盖
      if (btn) {
        btn.disabled = true;
        btn.textContent = '推送中…';
      }
      if (running) {
        setHint(STAGE_TEXT[up.status] || '推送中…', '');
      }
      return;
    }

    if (btn) {
      btn.disabled = !d.tunnel_online || !latest.available || running;
      btn.textContent = running ? (STAGE_TEXT[up.status] || '推送中…') : '推送最新客户端到手机';
    }
    if (up.status === 'failed') {
      setHint('升级失败：' + (up.message || '未知原因'), 'err');
    } else if (up.status === 'done') {
      setHint('升级完成，手机已重连', 'ok');
    } else if (!d.tunnel_online) {
      setHint('隧道不在线，无法推送', 'err');
    } else if (!latest.available) {
      setHint('请先上传已签名安装包', '');
    } else if (running) {
      setHint(STAGE_TEXT[up.status] || '升级进行中…', '');
    } else if (d.has_update) {
      setHint('可推送新版本到手机', '');
    } else {
      setHint('手机已是版本库最新版本', '');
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

  /* ---------------------------------------------------------------- 页内确认弹窗 */
  function closeConfirm() {
    var mask = $('relConfirmMask');
    if (mask) { mask.remove(); }
  }

  function openConfirm(onConfirm) {
    // Gate 11A：优先复用全站统一页内确认弹窗（危险红确认按钮）
    if (window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '推送最新客户端到手机',
        message: '安装期间手机端星空助手会被重启，隧道会短暂断开约 10～30 秒后自动重连。请勿在种植执行中升级。确认推送吗？',
        okText: '确认推送',
        danger: true,
        onConfirm: onConfirm
      });
      return;
    }
    closeConfirm();
    var mask = document.createElement('div');
    mask.className = 'modal-mask';
    mask.id = 'relConfirmMask';
    mask.innerHTML =
      '<div class="modal" role="dialog" aria-modal="true">' +
        '<div class="modal-head"><h3>确认推送最新客户端到手机？</h3></div>' +
        '<p class="hint" style="margin:0 0 12px;line-height:1.7">' +
          '安装期间手机端星空助手会被重启，隧道会短暂断开约 10～30 秒后自动重连。' +
          '请勿在种植执行中升级。</p>' +
        '<div class="row" style="justify-content:flex-end">' +
          '<button class="btn ghost sm" type="button" id="relConfirmCancel">取消</button>' +
          '<button class="btn primary-solid sm" type="button" id="relConfirmOk">确认推送</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(mask);
    var cancel = $('relConfirmCancel');
    var okBtn = $('relConfirmOk');
    if (cancel) { cancel.addEventListener('click', closeConfirm); }
    if (okBtn) {
      okBtn.addEventListener('click', function () {
        closeConfirm();
        onConfirm();
      });
    }
    mask.addEventListener('click', function (e) { if (e.target === mask) { closeConfirm(); } });
  }

  /* ---------------------------------------------------------------- 触发推送 */
  function doPush() {
    busy = true;
    var btn = $('btnPushUpgrade');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '推送中…';
    }
    setHint('已提交推送，正在连接手机…', '');
    fetch('/api/v1/app/upgrade/push', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      credentials: 'same-origin',
      body: '{}'
    })
      .then(function (r) {
        return r.json().catch(function () { return null; }).then(function (b) {
          return { status: r.status, body: b };
        });
      })
      .then(function (res) {
        busy = false;
        if (res.body && res.body.ok) {
          var up = res.body.upgrade || {};
          setHint('已开始推送（' + (STAGE_TEXT[up.status] || '传包中…') + '），请等待手机重连', '');
        } else {
          var msg = (res.body && (res.body.msg || res.body.error || res.body.detail)) || '推送失败';
          setHint('推送失败：' + msg, 'err');
        }
        poll();
      })
      .catch(function () {
        busy = false;
        setHint('网络异常，请稍后重试', 'err');
        poll();
      });
  }

  function pushUpgrade() {
    if (busy) { return; }
    var btn = $('btnPushUpgrade');
    if (btn && btn.disabled) { return; }
    openConfirm(doPush);
  }

  function start() {
    if (timer !== null) { return; }
    poll();
    // 升级进行中或请求中缩短轮询间隔，让进度文字及时刷新
    timer = setInterval(poll, busy ? 1000 : 3000);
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
