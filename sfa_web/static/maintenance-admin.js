/* Gate 13C · 管理员维护横幅：一键「结束维护」胶囊按钮
 *  - 仅在管理员且维护中渲染的 #maintenanceBanner 上生效；
 *  - 点击后 POST /api/v1/admin/maintenance/stop（默认发送恢复通知），成功后刷新页面解除横幅。
 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var banner = $('maintenanceBanner');
  var btn = $('btnEndMaintenance');
  if (!banner || !btn) { return; }

  btn.addEventListener('click', function () {
    if (btn.disabled) { return; }
    btn.disabled = true;
    var prev = btn.textContent;
    btn.textContent = '结束中…';
    fetch('/api/v1/admin/maintenance/stop', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ notify: true })
    })
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (d) {
        if (d && d.ok) {
          window.location.reload();
          return;
        }
        btn.disabled = false;
        btn.textContent = prev;
        banner.classList.add('is-error');
      })
      .catch(function () {
        btn.disabled = false;
        btn.textContent = prev;
      });
  });
})();
