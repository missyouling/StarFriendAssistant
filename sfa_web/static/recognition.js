/* 识别与定位管理：11 项模板、页面基准重识别、四角校准入口（Gate 10A：新设备体检已迁至连接向导 A4）。 */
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
      // Gate 11B：隧道未连接时拦截原始 tconn 技术报错，改为简洁友好的提示条
      var friendly = d.friendly_message || '当前手机隧道未连接，请先在『连接向导』完成绑定并启动隧道后再读取设备模板';
      if (d.warning) {
        warn.hidden = false;
        warn.textContent = d.tunnel_offline ? friendly : ('读取设备模板版本时提示：' + d.warning);
      } else {
        warn.hidden = true;
        warn.textContent = '';
      }
    }).catch(function () {
      body.innerHTML = '<tr><td colspan="5" class="empty-cell">网络异常，无法读取模板清单</td></tr>';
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

  /* Gate 12A：「重新检测地块」迁入本页底部「定位校准与样本」；失败自动转入四角手动校准 */
  function redetectGarden() {
    var note = $('cal-note');
    if (note) { note.textContent = '正在重新检测地块…'; }
    api('/api/v1/farm/detect', { method: 'POST', body: {} }).then(function (r) {
      if (r.body && r.body.ok) {
        var g = (r.body.report || {}).garden || {};
        if (g.found) {
          if (note) { note.textContent = '自动检测完成，地块位置已更新。'; }
          return;
        }
        if (note) { note.textContent = '自动检测未确认地块，转入手动标记四角。'; }
      } else {
        var msg = (r.body && (r.body.msg || r.body.error)) || '未知';
        if (note) { note.textContent = '自动检测未成功：' + msg + '，转入手动标记四角。'; }
      }
      if (window.SfaCalibrate) { window.SfaCalibrate.corners(); }
    }).catch(function () {
      if (note) { note.textContent = '网络异常，检测未启动'; }
    });
  }

  /* ---------------------------------------------------------------- Gate 14G：自定义作物与播种图标（合并自自动种植） */
  var farmRevision = 0;
  var crops = [];
  var customLabel = '自定义作物';
  var saveTimer = null;

  function fillCropSelect(list, custom) {
    crops = list || [];
    customLabel = custom || '自定义作物';
    var sel = $('f-crop');
    if (!sel) { return; }
    sel.innerHTML = '<option value="">请选择作物</option>';
    crops.forEach(function (c) {
      var o = document.createElement('option');
      o.value = c.name;
      o.textContent = c.name + '（' + c.minutes + ' 分钟）';
      sel.appendChild(o);
    });
    var co = document.createElement('option');
    co.value = customLabel;
    co.textContent = customLabel;
    sel.appendChild(co);
  }

  function paintSeedState(crop, customName) {
    var el = $('seed-state');
    if (!el) { return; }
    if (!crop) { el.textContent = '请选择作物'; return; }
    el.textContent = crop === customLabel ? (customName || customLabel) : crop;
  }

  function saveFarmFields(fields) {
    api('/api/v1/config/farm', {
      method: 'PUT',
      body: { value: fields, expected_revision: farmRevision, source: 'web' }
    }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      if (d.config) { farmRevision = d.config.revision; }
    }).catch(function () {});
  }

  function loadFarmConfig() {
    return api('/api/v1/config/farm').then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      farmRevision = (d.config && d.config.revision) || 0;
      var v = (d.config && d.config.value) || {};
      if (Array.isArray(d.crops) && d.crops.length) { fillCropSelect(d.crops, '自定义作物'); }
      if ($('f-crop')) { $('f-crop').value = v.crop || ''; }
      if ($('f-custom')) { $('f-custom').value = v.custom_name || ''; }
      paintSeedState(v.crop || '', v.custom_name || '');
    }).catch(function () {});
  }

  function bindSeedTools() {
    var sel = $('f-crop');
    var input = $('f-custom');
    if (sel) {
      sel.addEventListener('change', function () {
        var isCustom = sel.value === customLabel;
        if (isCustom && input) { input.focus(); }
        paintSeedState(sel.value, input ? input.value.trim() : '');
        saveFarmFields({ crop: sel.value });
      });
    }
    if (input) {
      input.addEventListener('input', function () {
        var name = input.value.trim();
        if (sel && name && sel.value !== customLabel) { sel.value = customLabel; }
        paintSeedState(sel ? sel.value : '', name);
        if (saveTimer) { clearTimeout(saveTimer); }
        saveTimer = setTimeout(function () {
          saveFarmFields({ crop: sel ? sel.value : customLabel, custom_name: name });
        }, 400);
      });
      input.addEventListener('blur', function () {
        if (saveTimer) { clearTimeout(saveTimer); }
        saveFarmFields({ crop: sel ? sel.value : customLabel, custom_name: input.value.trim() });
      });
    }
    loadFarmConfig();
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('btn-refresh-icons').addEventListener('click', loadIcons);
    $('btn-redetect-pages').addEventListener('click', redetectPages);
    if ($('btn-redetect')) {
      $('btn-redetect').addEventListener('click', redetectGarden);
    }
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
    bindSeedTools();
  });
})();
