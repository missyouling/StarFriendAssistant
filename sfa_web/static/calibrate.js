/* 校准弹窗：四角点选 / 作物图标采集 / 样本查看。全部调用 main 原生算法。 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }
  function esc(t) {
    return String(t).replace(/[&<>"']/g, function (c) {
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

  /* ---------------------------------------------------------------- 弹窗骨架 */
  function openModal(title, bodyHtml) {
    closeModal();
    var mask = document.createElement('div');
    mask.className = 'modal-mask';
    mask.id = 'calMask';
    mask.innerHTML =
      '<div class="modal" role="dialog" aria-modal="true">' +
        '<div class="modal-head"><h3>' + esc(title) + '</h3>' +
        '<button class="btn ghost sm" id="calClose">关闭</button></div>' +
        '<div id="calBody">' + bodyHtml + '</div>' +
      '</div>';
    document.body.appendChild(mask);
    $('calClose').addEventListener('click', closeModal);
    mask.addEventListener('click', function (e) { if (e.target === mask) { closeModal(); } });
    return $('calBody');
  }

  function closeModal() {
    var m = $('calMask');
    if (m) { m.remove(); }
  }

  function notify(text, isErr) {
    var el = $('live');
    if (el) {
      el.textContent = text;
      el.className = 'live' + (isErr ? ' err' : ' ok');
    }
  }

  /* ---------------------------------------------------------------- 四角校准 */
  var cornersState = { sessionId: '', size: [0, 0], points: [], candidates: [] };
  var CORNER_NAMES = ['最上方', '最右侧', '最下方', '最左侧'];

  function startCorners() {
    notify('正在截取手机花园画面…');
    api('/api/v1/calibrate/corners/begin', { method: 'POST', body: {} }).then(function (r) {
      if (!r.body || !r.body.ok) {
        notify('截图失败：' + ((r.body && r.body.error) || '未知'), true);
        return;
      }
      cornersState.sessionId = r.body.session_id;
      cornersState.size = r.body.size;
      cornersState.points = [];
      cornersState.candidates = [];
      renderCorners(r.body.image, r.body.hint);
      notify('请在弹窗中按「上 → 右 → 下 → 左」点击四个角落地块的土面中心');
    });
  }

  function renderCorners(imageUrl, hint) {
    var body = openModal('手动标记四角地块中心',
      '<p class="hint" style="margin:0 0 10px">' + esc(hint) + '</p>' +
      '<div class="corner-stage"><img id="cornerImg" src="' + imageUrl + '" alt="手机花园截图">' +
      '<svg id="cornerSvg" class="corner-overlay" viewBox="0 0 100 100" preserveAspectRatio="none"></svg></div>' +
      '<div class="row" style="margin-top:12px">' +
        '<span class="badge" id="cornerStep">第 1/4 步：点击最上方地块的中心</span>' +
        '<span class="spacer" style="flex:1"></span>' +
        '<button class="btn ghost sm" id="cornerUndo">撤销上一步</button>' +
        '<button class="btn primary sm" id="cornerFit" disabled>查看编号预览</button>' +
      '</div>' +
      '<div id="cornerPreview"></div>');

    var img = $('cornerImg');
    var svg = $('cornerSvg');

    function redraw() {
      var parts = cornersState.points.map(function (p, i) {
        return '<circle cx="' + p.x + '" cy="' + p.y + '" r="1.6" fill="none" ' +
               'stroke="var(--gold)" stroke-width="0.4" vector-effect="non-scaling-stroke"/>' +
               '<text x="' + p.x + '" y="' + (p.y - 2.4) + '" fill="var(--gold)" ' +
               'font-size="2.6" text-anchor="middle">' + (i + 1) + '</text>';
      });
      svg.innerHTML = parts.join('');
      $('cornerStep').textContent = cornersState.points.length < 4
        ? ('第 ' + (cornersState.points.length + 1) + '/4 步：点击' +
           CORNER_NAMES[cornersState.points.length] + '地块的中心')
        : '已标选四角；点「查看编号预览」核对编号';
      $('cornerFit').disabled = cornersState.points.length !== 4;
      $('cornerUndo').disabled = cornersState.points.length === 0;
    }

    img.addEventListener('click', function (ev) {
      if (cornersState.points.length >= 4) { return; }
      var rect = img.getBoundingClientRect();
      // 用百分比存储，避免图片缩放导致坐标漂移
      var px = (ev.clientX - rect.left) / rect.width * 100;
      var py = (ev.clientY - rect.top) / rect.height * 100;
      cornersState.points.push({ x: px, y: py });
      redraw();
    });

    $('cornerUndo').addEventListener('click', function () {
      cornersState.points.pop();
      redraw();
    });

    $('cornerFit').addEventListener('click', function () {
      // 百分比 → 真机原始像素
      var corners = cornersState.points.map(function (p) {
        return [p.x / 100 * cornersState.size[0], p.y / 100 * cornersState.size[1]];
      });
      notify('正在用 main 原生算法拟合网格…');
      api('/api/v1/calibrate/corners/fit', {
        method: 'POST',
        body: { session_id: cornersState.sessionId, corners: corners }
      }).then(function (r) {
        if (!r.body || !r.body.ok) {
          notify('拟合失败：' + ((r.body && r.body.error) || '未知'), true);
          var box = $('cornerPreview');
          if (box) {
            box.innerHTML = '<div class="msg err" style="margin-top:12px">' +
              esc((r.body && r.body.error) || '四角未形成可验证的网格') + '</div>';
          }
          return;
        }
        cornersState.candidates = r.body.candidates || [];
        var html = '<p class="hint" style="margin:14px 0 8px">共 ' +
          cornersState.candidates.length + ' 组候选，请核对每块地的编号：</p><div class="cand-grid">';
        cornersState.candidates.forEach(function (c) {
          html += '<figure class="cand" data-index="' + c.index + '">' +
            '<img src="' + c.preview + '" alt="候选 ' + (c.index + 1) + '">' +
            '<figcaption>候选 ' + (c.index + 1) + ' · ' + c.plot_count + ' 块地</figcaption>' +
            '</figure>';
        });
        html += '</div><div class="row" style="margin-top:12px">' +
          '<button class="btn primary" id="cornerCommit" disabled>确认并复核</button>' +
          '<span class="hint" id="cornerPick">请先点击选中一组候选</span></div>';
        $('cornerPreview').innerHTML = html;

        var picked = -1;
        Array.prototype.forEach.call(document.querySelectorAll('.cand'), function (fig) {
          fig.addEventListener('click', function () {
            Array.prototype.forEach.call(document.querySelectorAll('.cand'), function (f) {
              f.classList.remove('on');
            });
            fig.classList.add('on');
            picked = parseInt(fig.dataset.index, 10);
            $('cornerCommit').disabled = false;
            $('cornerPick').textContent = '已选中候选 ' + (picked + 1);
          });
        });

        $('cornerCommit').addEventListener('click', function () {
          if (picked < 0) { return; }
          api('/api/v1/calibrate/corners/commit', {
            method: 'POST',
            body: { session_id: cornersState.sessionId, index: picked }
          }).then(function (r2) {
            if (r2.body && r2.body.ok) {
              closeModal();
              notify('地块校准已保存，后续任务将直接使用');
            } else {
              notify('保存失败：' + ((r2.body && r2.body.error) || '未知'), true);
            }
          });
        });
        notify('拟合完成，请核对编号后确认');
      });
    });

    redraw();
  }

  /* ---------------------------------------------------------------- 作物图标采集 */
  var seedState = { sessionId: '', size: [0, 0], point: null };

  function startSeed(cropOverride) {
    var override = typeof cropOverride === 'string' ? cropOverride.trim() : '';
    var crop = '';
    var display = '';
    if (override) {
      // Gate 18A：支持管理员按指定作物名采集（写入 named/crop-<名称>.png 或预设覆盖）
      crop = override;
      display = override;
    } else {
      crop = ($('f-crop') && $('f-crop').value) || '';
      if (!crop) {
        notify('请先选择循环作物，再采集该作物的图标', true);
        return;
      }
      // Gate 11B：自定义作物必须先在名称框输入名称（对齐 origin/main「先命名再采集」顺序）
      display = crop;
      if (crop === '自定义作物') {
        var customName = ($('f-custom') && $('f-custom').value.trim()) || '';
        if (!customName) {
          notify('请先输入自定义作物名称，再采集播种图标', true);
          if ($('f-custom')) { $('f-custom').focus(); }
          return;
        }
        display = customName;
      }
    }
    notify('正在截取手机作物栏画面…');
    api('/api/v1/calibrate/seed/begin', { method: 'POST', body: {} }).then(function (r) {
      if (!r.body || !r.body.ok) {
        notify('截图失败：' + ((r.body && r.body.error) || '未知'), true);
        return;
      }
      seedState.sessionId = r.body.session_id;
      seedState.size = r.body.size;
      seedState.point = null;
      renderSeed(r.body.image, display, r.body.hint);
      notify('请点击作物栏中「' + display + '」图标的中心');
    });
  }

  function renderSeed(imageUrl, crop, hint) {
    var body = openModal('采集播种图标 · ' + crop,
      '<p class="hint" style="margin:0 0 10px">' + esc(hint) + '</p>' +
      '<div class="corner-stage"><img id="seedImg" src="' + imageUrl + '" alt="手机作物栏截图">' +
      '<svg id="seedSvg" class="corner-overlay" viewBox="0 0 100 100" preserveAspectRatio="none"></svg></div>' +
      '<div class="row" style="margin-top:12px">' +
        '<span class="badge" id="seedPick">尚未选点</span>' +
        '<span class="spacer" style="flex:1"></span>' +
        '<button class="btn primary sm" id="seedSave" disabled>保存样本</button>' +
      '</div>');

    var img = $('seedImg');
    img.addEventListener('click', function (ev) {
      var rect = img.getBoundingClientRect();
      var px = (ev.clientX - rect.left) / rect.width * 100;
      var py = (ev.clientY - rect.top) / rect.height * 100;
      seedState.point = { x: px, y: py };
      $('seedSvg').innerHTML =
        '<circle cx="' + px + '" cy="' + py + '" r="1.8" fill="none" stroke="var(--gold)" ' +
        'stroke-width="0.45" vector-effect="non-scaling-stroke"/>';
      $('seedPick').textContent = '已选点，可保存';
      $('seedSave').disabled = false;
    });

    $('seedSave').addEventListener('click', function () {
      if (!seedState.point) { return; }
      var x = seedState.point.x / 100 * seedState.size[0];
      var y = seedState.point.y / 100 * seedState.size[1];
      api('/api/v1/calibrate/seed/save', {
        method: 'POST',
        body: { session_id: seedState.sessionId, x: x, y: y, crop: crop }
      }).then(function (r) {
        if (r.body && r.body.ok) {
          closeModal();
          notify('作物「' + crop + '」图标已保存');
          refreshSeedStatus();
        } else {
          notify('保存失败：' + ((r.body && r.body.error) || '未知'), true);
        }
      });
    });
  }

  function refreshSeedStatus() {
    api('/api/v1/calibrate/seed/status').then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      var saved = (r.body.items || []).filter(function (i) { return i.saved; }).length;
      var el = $('seed-state');
      if (el) {
        el.textContent = saved > 0 ? ('已采集 ' + saved + ' 个样本') : '尚无本机样本';
      }
    });
  }

  /* ---------------------------------------------------------------- 样本查看 */
  function showPreviews() {
    notify('正在读取已保存样本…');
    api('/api/v1/calibrate/previews').then(function (r) {
      if (!r.body || !r.body.ok) {
        notify('读取失败：' + ((r.body && r.body.error) || '未知'), true);
        return;
      }
      var items = r.body.items || [];
      if (!items.length) {
        openModal('已保存样本与框选',
          '<p class="hint">当前设备还没有保存任何样本。可先做「重新检测地块」或「采集播种图标」。</p>');
        return;
      }
      var html = '<div class="sample-grid">';
      items.forEach(function (item) {
        var src = item.pixels
          ? ('data:' + (item.mime || 'image/png') + ';base64,' + item.pixels)
          : '';
        html += '<figure class="sample">' +
          (src ? '<img src="' + src + '" alt="' + esc(item.title) + '">' : '<div class="ph">无预览</div>') +
          '<figcaption><b>' + esc(item.title) + '</b><span>' + esc(item.group) + '</span></figcaption>' +
          '</figure>';
      });
      html += '</div>';
      openModal('已保存样本与框选', html);
      notify('已加载 ' + items.length + ' 个样本');
    });
  }

  window.SfaCalibrate = {
    corners: startCorners,
    seed: startSeed,
    previews: showPreviews,
    refreshSeedStatus: refreshSeedStatus
  };
})();
