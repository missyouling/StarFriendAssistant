(function () {
  var box = document.getElementById('qrBox');
  var badge = document.getElementById('stateBadge');
  var seen = document.getElementById('lastSeen');
  if (!box) return;

  var expires = parseInt(box.getAttribute('data-expires'), 10) || 0;
  var clock = document.getElementById('countdown');
  var reloaded = false;

  function pad(n) { return n < 10 ? '0' + n : '' + n; }

  function tick() {
    var secs = expires - Math.floor(Date.now() / 1000);
    if (secs <= 0) {
      if (clock) clock.textContent = '00:00';
      if (!reloaded) {
        reloaded = true;
        setTimeout(function () { window.location.reload(); }, 800);
      }
      return;
    }
    if (clock) clock.textContent = pad(Math.floor(secs / 60)) + ':' + pad(secs % 60);
  }

  tick();
  setInterval(tick, 1000);

  function paint(data) {
    if (!data.ok || !data.device) return;
    if (badge) {
      badge.textContent = data.online ? '在线' : '等待手机上线';
      badge.className = 'badge ' + (data.online ? 'online' : 'waiting');
    }
    if (seen) {
      seen.textContent = data.device.last_seen_at ? new Date(data.device.last_seen_at * 1000).toLocaleString() : '尚无';
    }
  }

  function poll() {
    fetch('/app/status', { headers: { 'Accept': 'application/json' } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) { if (data) paint(data); })
      .catch(function () { /* 网络抖动时静默，下一轮继续 */ });
  }

  setInterval(poll, 3000);
})();