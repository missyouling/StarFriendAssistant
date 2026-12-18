/* 顶栏通用逻辑：样本入口 + 实时指标轮询（统一读 /api/v1/metrics 单一真相源）。 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  // 「查看已保存样本与框选」在所有页面都可用
  var btn = $('btnSamples');
  if (btn && window.SfaCalibrate) {
    btn.addEventListener('click', function () { window.SfaCalibrate.previews(); });
  }

  var parallel = $('topParallel');
  var action = $('topAction');
  var tunnel = $('topTunnel');
  var online = $('topOnline');
  var business = $('topBusiness');
  if (!parallel || !action) { return; }

  function paint(d) {
    if (online) {
      online.textContent = '在线 ' + (d.online_devices || 0);
    }
    parallel.textContent = '活动 ' + (d.parallel || 0) + ' / ' + (d.parallel_max || 0);
    action.textContent = d.current_action || '空闲';
    if (business) {
      var on = !!(d.business_active || d.farm_enabled);
      business.className = 'badge ' + (on ? 'online' : '');
      business.innerHTML = '<span class="dot"></span>' + (on ? '业务开启' : '业务关闭');
    }
    if (tunnel) {
      tunnel.className = 'badge ' + (d.tunnel_online ? 'online' : 'waiting');
      tunnel.innerHTML = '<span class="dot"></span>' + (d.tunnel_online ? '隧道在线' : '隧道离线');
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

  poll();
  setInterval(poll, 5000);
  // 页面回到前台时立刻刷新一次，避免长时间切走后再等 5 秒
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { poll(); }
  });
})();
