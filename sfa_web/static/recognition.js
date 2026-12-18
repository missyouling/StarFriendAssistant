/* 识别与定位管理：11 项模板、新设备体检、页面基准重识别、四角校准入口。 */
(function () {
  'use strict';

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
      headers: Object.assign({ 'Content-Type': 'application/json' }, opt.headers || {}),
      body: opt.body ? JSON.stringify(opt.body) : undefined,
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().then(function (b) { return { status: r.status, body: b }; });
    });
  }

  /* ---------------------------------------------------------------- 11 项模板 */
  function loadIcons() {
    var body = $('icons-table').querySelector('tbody');
    api('/api/v1/recognition/icons').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        body.innerHTML = '<tr><td colspan="5" class="empty-cell">读取失败：' + esc(d.msg || '未知错误') + '</td></tr>';
        return;
      }
      var items = d.items || [];
      body.innerHTML = items.map(function (it) {
        var region = (it.region || []).join(', ');
        return '<tr>' +
          '<td class="mono">' + esc(it.name) + '</td>' +
          '<td>' + esc(it.label) + '</td>' +
          '<td class="num mono">' + Number(it.threshold).toFixed(2) + '</td>' +
          '<td class="mono small">[' + esc(region) + ']</td>' +
          '<td class="num mono">' + (it.versions > 0
            ? '<span class="badge ok">' + it.versions + '</span>'
            : '<span class="badge">0</span>') + '</td>' +
          '</tr>';
      }).join('');
      var badge = $('icons-device');
      badge.textContent = d.device_connected ? '设备已连接' : '未连接设备（仅显示内置清单）';
      badge.className = 'badge ' + (d.device_connected ? 'online' : 'waiting');
      var warn = $('icons-warning');
      if (d.warning) {
        warn.hidden = false;
        warn.textContent = '读取设备模板版本时提示：' + d.warning;
      } else {
        warn.hidden = true;
      }
    }).catch(function () {
      body.innerHTML = '<tr><td colspan="5" class="empty-cell">网络异常，无法读取模板清单</td></tr>';
    });
  }

  /* ---------------------------------------------------------------- 新设备体检 */
  function runPreflight() {
    var badge = $('preflight-badge');
    var logs = $('preflight-logs');
    badge.textContent = '体检中…';
    badge.className = 'badge waiting';
    logs.textContent = '正在执行只读体检，请稍候…';
    api('/api/v1/recognition/preflight', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      var lines = (d.logs || []).slice();
      if (d.ok) {
        badge.textContent = '通过';
        badge.className = 'badge ok';
        lines.push('体检通过：' + JSON.stringify(d));
      } else {
        badge.textContent = '未通过';
        badge.className = 'badge danger';
        lines.push((d.msg || '体检失败') + (d.target ? '（环节：' + d.target + '）' : ''));
      }
      logs.textContent = lines.join('\n') || '无输出';
    }).catch(function () {
      badge.textContent = '异常';
      badge.className = 'badge danger';
      logs.textContent = '网络异常，体检请求未完成';
    });
  }

  /* ---------------------------------------------------------------- 页面基准 */
  var PAGE_LABELS = {
    'own-garden': '自己的花园', 'star-home': '星空主页', 'star-search': '星空寻友',
    'friend-garden': '好友花园', 'garden-orders': '花园订单', 'seedbar': '作物栏',
    'friend-list': '好友列表', 'douyin-comments': '抖音评论区（已废弃）'
  };

  function loadPages() {
    var host = $('pages-list');
    api('/api/v1/recognition/pages').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        host.innerHTML = '<li class="empty-cell">读取失败：' + esc(d.msg || '未知错误') + '</li>';
        return;
      }
      var items = d.items || [];
      host.innerHTML = items.map(function (it) {
        var label = PAGE_LABELS[it.key] || it.key;
        return '<li data-key="' + esc(it.key) + '">' +
          '<span class="mono small">' + esc(it.key) + '</span>' +
          '<span>' + esc(label) + '</span>' +
          '<span class="score mono" data-score="' + esc(it.key) + '">—</span>' +
          '</li>';
      }).join('') || '<li class="empty-cell">缺少页面基准图（assets/page_redetect）</li>';
    }).catch(function () {
      host.innerHTML = '<li class="empty-cell">网络异常，无法读取页面基准</li>';
    });
  }

  function redetectPages() {
    var badge = $('redetect-best');
    badge.textContent = '识别中…';
    badge.className = 'badge waiting';
    api('/api/v1/recognition/pages/redetect', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        badge.textContent = '失败';
        badge.className = 'badge danger';
        $('redetect-note').textContent = '识别失败：' + (d.msg || '未知错误');
        return;
      }
      (d.pages || []).forEach(function (p) {
        var el = document.querySelector('[data-score="' + p.key + '"]');
        if (el) { el.textContent = Number(p.score).toFixed(3); }
      });
      badge.textContent = d.best ? ('最佳：' + (PAGE_LABELS[d.best] || d.best)) : '未识别';
      badge.className = 'badge ' + (d.best ? 'ok' : 'waiting');
    }).catch(function () {
      badge.textContent = '异常';
      badge.className = 'badge danger';
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('btn-refresh-icons').addEventListener('click', loadIcons);
    $('btn-preflight').addEventListener('click', runPreflight);
    $('btn-redetect-pages').addEventListener('click', redetectPages);
    $('btn-corners').addEventListener('click', function () {
      if (window.SfaCalibrate) { window.SfaCalibrate.corners(); }
    });
    $('btn-seed-capture').addEventListener('click', function () {
      if (window.SfaCalibrate) { window.SfaCalibrate.seed(); }
    });
    $('btn-seedbar-clear').addEventListener('click', function () {
      var note = $('cal-note');
      note.textContent = '正在清除作物栏自动定位缓存…';
      api('/api/v1/recognition/seedbar/clear', { method: 'POST', body: {} }).then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          note.textContent = '清除失败：' + (d.msg || '未知错误');
          return;
        }
        note.textContent = d.msg || (d.removed ? '已清除作物栏自动定位缓存' : '没有可清除的作物栏自动定位缓存');
      }).catch(function () {
        note.textContent = '网络异常，清除作物栏缓存请求未完成';
      });
    });
    $('btn-samples').addEventListener('click', function () {
      if (window.SfaCalibrate) { window.SfaCalibrate.previews(); }
    });
    loadIcons();
    loadPages();
  });
})();
