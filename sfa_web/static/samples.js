/* Gate 18A：设置页「样本与识别」Tab —— 样本字典 / 自进化策略 / 管理员急救工具箱。 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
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
      return r.json().catch(function () { return {}; })
        .then(function (b) { return { status: r.status, body: b }; });
    });
  }
  function fmtTime(ts) {
    if (!ts) { return '—'; }
    try {
      return new Date(Number(ts) * 1000).toLocaleString('zh-CN', { hour12: false });
    } catch (e) { return '—'; }
  }
  function readFileDataUrl(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () { resolve(String(reader.result || '')); };
      reader.onerror = function () { reject(new Error('读取图片失败')); };
      reader.readAsDataURL(file);
    });
  }

  var state = {
    loaded: false,
    samples: [],
    meta: { policy: {}, vlm: {}, crops: [], categories: [], scopes: [], statuses: [] },
    kpi: { total: 0, crop_seed: 0, ui: 0, candidates: 0 },
    filters: { category: '', scope: '', status: '', q: '' },
    detailId: null,
    detailSample: null,
    uploadImage: ''
  };

  /* ---------------------------------------------------------------- 数据加载 */
  function ensureLoaded() {
    if (!state.loaded) { return load(); }
    return Promise.resolve();
  }

  function load() {
    var summary = $('sampleListSummary');
    if (summary) { summary.textContent = '正在读取样本字典…'; }
    return api('/api/v1/admin/samples').then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if (summary) { summary.textContent = '读取失败：' + (d.msg || d.detail || ('HTTP ' + r.status)); }
        return;
      }
      state.loaded = true;
      state.samples = d.samples || [];
      state.kpi = d.kpi || state.kpi;
      state.meta = d.meta || state.meta;
      renderKpi();
      renderCategoryOptions();
      renderCards();
      paintPolicy();
    }).catch(function () {
      if (summary) { summary.textContent = '网络异常，样本字典读取失败'; }
    });
  }

  function renderKpi() {
    function set(id, value) { if ($(id)) { $(id).textContent = String(value == null ? 0 : value); } }
    set('sampleKpiTotal', state.kpi.total);
    set('sampleKpiSeed', state.kpi.crop_seed);
    set('sampleKpiUi', state.kpi.ui);
    set('sampleKpiCandidate', state.kpi.candidates);
    set('sampleKpiCandidateChip', state.kpi.candidates);
  }

  function renderCategoryOptions() {
    var cats = state.meta.categories || [];
    ['sampleDetailCategory', 'sampleUploadCategory'].forEach(function (id) {
      var sel = $(id);
      if (!sel) { return; }
      var current = sel.value;
      sel.innerHTML = cats.map(function (item) {
        return '<option value="' + esc(item.value) + '">' + esc(item.label) + '</option>';
      }).join('');
      if (current) { sel.value = current; }
    });
  }

  /* ---------------------------------------------------------------- 筛选与列表 */
  function currentCategoryList() {
    return String(state.filters.category || '').split(',').filter(Boolean);
  }

  function filteredSamples() {
    var cats = currentCategoryList();
    var scope = state.filters.scope;
    var status = state.filters.status;
    var q = String(state.filters.q || '').trim().toLowerCase();
    return state.samples.filter(function (item) {
      if (cats.length && cats.indexOf(item.category) < 0) { return false; }
      if (scope && item.scope !== scope) { return false; }
      if (status && item.status !== status) { return false; }
      if (q) {
        var hay = [item.name, item.note, item.category_label, item.source_label,
          JSON.stringify(item.params || {})].join(' ').toLowerCase();
        if (hay.indexOf(q) < 0) { return false; }
      }
      return true;
    });
  }

  function badgeClass(item) {
    if (item.status === 'active') { return 'badge ok'; }
    if (item.status === 'candidate') { return 'badge gold'; }
    if (item.status === 'rejected') { return 'badge danger'; }
    return 'badge';
  }

  function roiText(item) {
    var roi = item.roi || [];
    return roi.length ? ('[' + roi.map(function (v) { return Number(v).toFixed(3).replace(/0+$/, '').replace(/\.$/, ''); }).join(', ') + ']') : '—';
  }

  /* Gate 18C：非图片样本（.json 模型文件 / category=model）用纯矢量 SVG 徽章渲染，避免裂图 */
  function isModelSample(item) {
    if (!item) { return false; }
    if (String(item.category || '') === 'model') { return true; }
    var path = String(item.file_path || '');
    if (/\.json(\?|$)/i.test(path)) { return true; }
    var params = item.params || {};
    return /\.json$/i.test(String(params.file || params.path || ''));
  }

  function modelBadgeHtml(item, big) {
    var params = (item && item.params) || {};
    var bits = [];
    if (params.features) { bits.push('特征 ' + params.features + ' 维'); }
    if (params.threshold != null) { bits.push('阈值 ' + Number(params.threshold).toFixed(2)); }
    if (params.soil_threshold != null) { bits.push('露土阈值 ' + Number(params.soil_threshold).toFixed(2)); }
    if (!bits.length) { bits.push('JSON 权重文件'); }
    var glyph = big ? 34 : 20;
    return '<span class="model-badge-glyph" aria-hidden="true">' +
      '<svg viewBox="0 0 24 24" width="' + glyph + '" height="' + glyph + '" fill="none" stroke="currentColor"' +
      ' stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M12 2.6 20 7v10l-8 4.4L4 17V7l8-4.4Z"/><path d="M4 7l8 4.4L20 7"/><path d="M12 11.4v10"/>' +
      '</svg></span>' +
      '<span class="model-badge-text"><b>MODEL</b><small>JSON · ' + esc(bits.join(' · ')) + '</small></span>';
  }

  function renderCards() {
    var host = $('sampleCards');
    var summary = $('sampleListSummary');
    if (!host) { return; }
    var items = filteredSamples();
    if (summary) {
      summary.textContent = '共 ' + state.samples.length + ' 个样本，当前筛选显示 ' + items.length + ' 个';
    }
    if (!items.length) {
      host.innerHTML = '<div class="sample-empty hint">没有匹配的样本；可调整筛选条件或上传新样本。</div>';
      return;
    }
    host.innerHTML = items.map(function (item) {
      var thumb = isModelSample(item)
        ? ('<span class="sample-model-badge sm">' + modelBadgeHtml(item, false) + '</span>')
        : item.image_url
          ? ('<img src="' + esc(item.image_url) + '" alt="' + esc(item.name) + '" loading="lazy">')
          : '<span class="hint">无图</span>';
      var meta = [];
      var params = item.params || {};
      // Gate 19B：作物种子展示样本字典里的成熟时间（params_json.minutes）
      if (item.category === 'crop_seed' && params.minutes != null && params.minutes !== '') {
        meta.push('成熟 ' + params.minutes + ' 分钟');
      }
      if (item.width && item.height) { meta.push(item.width + '×' + item.height); }
      if (item.ref_width && item.ref_height) { meta.push('基准 ' + item.ref_width + '×' + item.ref_height); }
      meta.push('ROI ' + roiText(item));
      meta.push('阈值 ' + (item.threshold == null ? '默认' : Number(item.threshold).toFixed(2)));
      if (item.scope === 'user' && item.owner_user_id) { meta.push('用户 #' + item.owner_user_id); }
      if (item.device_fingerprint) { meta.push('设备 ' + item.device_fingerprint.slice(0, 8)); }
      var actions = '';
      if (item.status === 'candidate' && item.scope !== 'builtin') {
        actions = '<span class="sample-actions">' +
          '<button class="btn primary sm sample-act" type="button" data-sample-act="promote" data-sample-id="' +
            item.id + '">转正为全局</button>' +
          '<button class="btn ghost sm sample-act" type="button" data-sample-act="device" data-sample-id="' +
            item.id + '">仅设备生效</button>' +
          '<button class="btn ghost sm danger sample-act" type="button" data-sample-act="reject" data-sample-id="' +
            item.id + '">驳回</button>' +
        '</span>';
      }
      return '<div class="sample-card' + (item.status === 'candidate' ? ' sample-card-candidate' : '') +
          '" role="button" tabindex="0" data-sample-id="' + item.id + '">' +
        '<span class="sample-thumb">' + thumb + '</span>' +
        '<span class="sample-info">' +
          '<span class="sample-title"><b>' + esc(item.name) + '</b>' +
            '<span class="badge">' + esc(item.category_label) + '</span>' +
            '<span class="badge">' + esc(item.scope_label) + '</span>' +
            '<span class="' + badgeClass(item) + '">' + esc(item.status_label) + '</span>' +
            '<span class="badge">' + esc(item.source_label) + '</span>' +
          '</span>' +
          '<span class="sample-meta mono">' + esc(meta.join(' · ')) + '</span>' +
          '<span class="sample-stats">命中 ' + item.hit_count + ' · 失配 ' + item.miss_count +
            ' · 最近命中 ' + esc(fmtTime(item.last_hit_at)) +
            ' · 最近失配 ' + esc(fmtTime(item.last_miss_at)) + '</span>' +
        '</span>' +
        actions +
      '</div>';
    }).join('');
  }

  /* Gate 19B：只有「作物种子」样本需要「成熟时间（分钟）」，存 params_json.minutes */
  function toggleMinutesFields() {
    var detailCat = $('sampleDetailCategory') ? $('sampleDetailCategory').value : '';
    if ($('sampleDetailMinutesField')) {
      $('sampleDetailMinutesField').hidden = String(detailCat || '') !== 'crop_seed';
    }
    var uploadCat = $('sampleUploadCategory') ? $('sampleUploadCategory').value : 'crop_seed';
    if ($('sampleUploadMinutesField')) {
      $('sampleUploadMinutesField').hidden = String(uploadCat || '') !== 'crop_seed';
    }
  }

  function readMinutes(inputId) {
    var raw = ($(inputId) && $(inputId).value || '').trim();
    var value = parseInt(raw, 10);
    if (!raw || isNaN(value) || value < 1 || value > 1440) { return 0; }
    return value;
  }

  /* ---------------------------------------------------------------- 详情弹窗 */
  function openDetail(sampleId, flashText) {
    return api('/api/v1/admin/samples/' + sampleId).then(function (r) {
      var d = r.body || {};
      if (!d.ok || !d.sample) { return; }
      state.detailId = Number(d.sample.id);
      state.detailSample = d.sample;
      fillDetail(d.sample);
      if (flashText) { setHint('sampleDetailHint', flashText, 'ok'); }
      if ($('sampleDetailModal')) { $('sampleDetailModal').hidden = false; }
    });
  }

  function fillDetail(sample) {
    if ($('sampleDetailTitle')) { $('sampleDetailTitle').textContent = '样本详情 · ' + sample.name; }
    var modelSample = isModelSample(sample);
    if ($('sampleDetailImg')) {
      $('sampleDetailImg').hidden = modelSample;
      if (!modelSample) {
        $('sampleDetailImg').src = sample.image_url || '';
        $('sampleDetailImg').alt = sample.name || '样本预览';
      }
    }
    if ($('sampleDetailModel')) {
      $('sampleDetailModel').hidden = !modelSample;
      $('sampleDetailModel').innerHTML = modelSample ? modelBadgeHtml(sample, true) : '';
    }
    if ($('sampleDetailMeta')) {
      $('sampleDetailMeta').textContent =
        (sample.width + '×' + sample.height) +
        ' · 基准 ' + (sample.ref_width || '—') + '×' + (sample.ref_height || '—') +
        ' · 来源 ' + sample.source_label +
        ' · 命中 ' + sample.hit_count + ' / 失配 ' + sample.miss_count +
        ' · 最近命中 ' + fmtTime(sample.last_hit_at);
    }
    if ($('sampleDetailBadges')) {
      $('sampleDetailBadges').innerHTML =
        '<span class="badge">' + esc(sample.category_label) + '</span>' +
        '<span class="badge">' + esc(sample.scope_label) + '</span>' +
        '<span class="' + badgeClass(sample) + '">' + esc(sample.status_label) + '</span>' +
        (sample.owner_user_id ? '<span class="badge">用户 #' + sample.owner_user_id + '</span>' : '') +
        (sample.promoted_from ? '<span class="badge">转正自 #' + sample.promoted_from + '</span>' : '');
    }
    // Gate 18C：内置样本同样允许管理员完整编辑（名称 / 分类 / 状态 / 阈值 / 成熟时间 / ROI / 备注 / 替换图片）
    if ($('sampleDetailName')) {
      $('sampleDetailName').value = sample.name || '';
      $('sampleDetailName').disabled = false;
    }
    if ($('sampleDetailCategory')) {
      $('sampleDetailCategory').value = sample.category || 'crop_seed';
      $('sampleDetailCategory').disabled = false;
    }
    if ($('sampleDetailStatus')) { $('sampleDetailStatus').value = sample.status || 'active'; }
    if ($('sampleDetailThreshold')) {
      $('sampleDetailThreshold').value = sample.threshold == null ? '' : String(sample.threshold);
    }
    var detailParams = sample.params || {};
    if ($('sampleDetailMinutes')) {
      $('sampleDetailMinutes').value = (detailParams.minutes != null && detailParams.minutes !== '')
        ? String(detailParams.minutes) : '60';
    }
    toggleMinutesFields();
    if ($('sampleDetailRoi')) { $('sampleDetailRoi').value = (sample.roi && sample.roi.length) ? JSON.stringify(sample.roi) : ''; }
    if ($('sampleDetailNote')) { $('sampleDetailNote').value = sample.note || ''; }
    // Gate 18C：按状态只展示真实可执行的操作（不再堆砌灰色禁用按钮）
    var isBuiltin = sample.scope === 'builtin';
    var isUser = sample.scope === 'user';
    var isCandidate = sample.status === 'candidate' && !isBuiltin;
    var promote = $('btnSamplePromote');
    if (promote) { promote.hidden = !isUser; promote.disabled = false; }
    var deviceOnly = $('btnSampleDeviceOnly');
    if (deviceOnly) { deviceOnly.hidden = !isCandidate; deviceOnly.disabled = false; }
    var reject = $('btnSampleReject');
    if (reject) { reject.hidden = !isCandidate; reject.disabled = false; }
    var del = $('btnSampleDelete');
    if (del) {
      del.hidden = isCandidate;
      del.disabled = false;
      del.textContent = isBuiltin ? '删除/隐藏样本' : '删除样本';
    }
    setHint('sampleDetailHint', '');
    setHint('sampleReplaceHint', '');
  }

  function setHint(id, text, tone) {
    var el = $(id);
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint' + (tone ? (' ' + tone) : '');
  }

  function saveDetail() {
    if (!state.detailId) { return; }
    var thresholdRaw = ($('sampleDetailThreshold') && $('sampleDetailThreshold').value || '').trim();
    var payload = {
      name: ($('sampleDetailName') && $('sampleDetailName').value || '').trim(),
      category: $('sampleDetailCategory') ? $('sampleDetailCategory').value : undefined,
      status: $('sampleDetailStatus') ? $('sampleDetailStatus').value : undefined,
      threshold: thresholdRaw === '' ? null : Number(thresholdRaw),
      roi_json: ($('sampleDetailRoi') && $('sampleDetailRoi').value || '').trim(),
      note: ($('sampleDetailNote') && $('sampleDetailNote').value || '').trim()
    };
    var sample = state.detailSample;
    var detailCategory = String(payload.category || (sample && sample.category) || '');
    if (detailCategory === 'crop_seed') {
      var detailMinutes = readMinutes('sampleDetailMinutes');
      if (!detailMinutes) {
        setHint('sampleDetailHint', '成熟时间请输入 1～1440 之间的整数（分钟）', 'err');
        return;
      }
      var merged = Object.assign({}, (sample && sample.params) || {});
      merged.minutes = detailMinutes;
      payload.params = merged;
    }
    var btn = $('btnSampleDetailSave');
    if (btn) { btn.disabled = true; }
    api('/api/v1/admin/samples/' + state.detailId, { method: 'PATCH', body: payload }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        setHint('sampleDetailHint', '保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      state.detailSample = d.sample;
      // Gate 19C：保存成功 → 自动关闭详情弹窗并刷新样本列表与统计（失败时保留弹窗展示错误）
      if ($('sampleDetailModal')) { $('sampleDetailModal').hidden = true; }
      state.detailId = null;
      var savedName = (d.sample && d.sample.name) || payload.name || '样本';
      load().then(function () {
        var summary = $('sampleListSummary');
        if (summary) {
          summary.textContent = '已保存修改：' + savedName + '；' + summary.textContent;
        }
      });
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      setHint('sampleDetailHint', '网络异常，保存未完成', 'err');
    });
  }

  function replaceDetailImage(file) {
    if (!file || !state.detailId) { return; }
    readFileDataUrl(file).then(function (dataUrl) {
      setHint('sampleReplaceHint', '正在上传替换…');
      return api('/api/v1/admin/samples/' + state.detailId + '/image', {
        method: 'POST', body: { image_base64: dataUrl }
      });
    }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setHint('sampleReplaceHint', '替换失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      var sample = d.sample;
      if (sample && sample.id !== state.detailId) {
        setHint('sampleReplaceHint', '已创建样本 #' + sample.id, 'ok');
        load();
        openDetail(sample.id);
        return;
      }
      setHint('sampleReplaceHint', '图片已替换', 'ok');
      state.detailSample = sample;
      if (sample) { fillDetail(sample); }
      load();
    }).catch(function () {
      setHint('sampleReplaceHint', '读取或上传图片失败', 'err');
    });
  }

  function promoteDetail() {
    if (!state.detailId) { return; }
    api('/api/v1/admin/samples/' + state.detailId + '/promote', { method: 'POST', body: {} })
      .then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          setHint('sampleDetailHint', '转正失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
          return;
        }
        load();
        openDetail(d.sample.id, '已转正为全局共享样本 #' + d.sample.id);
      }).catch(function () {
        setHint('sampleDetailHint', '网络异常，转正未完成', 'err');
      });
  }

  /* Gate 18B：候选审核动作 —— promote 转正全局 / device 仅设备生效 / reject 驳回清理 */
  function reviewSample(sampleId, action, hintId) {
    return api('/api/v1/admin/samples/' + sampleId + '/review', {
      method: 'POST', body: { action: action }
    }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        var msg = d.msg || d.detail || ('HTTP ' + r.status);
        if (hintId) { setHint(hintId, '审核失败：' + msg, 'err'); }
        return false;
      }
      load();
      var words = { promote: '已转正为全局共享样本', device: '已保留为设备/用户私有生效', reject: '已驳回并清理' };
      if (hintId) { setHint(hintId, words[action] || '已处理', 'ok'); }
      if (action === 'reject' && $('sampleDetailModal')) { $('sampleDetailModal').hidden = true; }
      if (action === 'promote' && d.sample && d.sample.id) { openDetail(d.sample.id, words.promote); }
      if (action === 'device' && d.sample && d.sample.id) { openDetail(d.sample.id, words.device); }
      return true;
    }).catch(function () {
      if (hintId) { setHint(hintId, '网络异常，审核未完成', 'err'); }
      return false;
    });
  }

  /* Gate 18C-Hotfix2：统一 Apple 风格站内危险确认弹窗（走全局 SfaConfirm，零浏览器原生对话框） */
  function askDanger(opts, onOk) {
    if (window.SfaConfirm && typeof window.SfaConfirm.open === 'function') {
      window.SfaConfirm.open({
        title: opts.title || '确认操作',
        message: opts.message || '',
        okText: opts.okText || '确认',
        cancelText: opts.cancelText || '取消',
        danger: true,
        onConfirm: onOk
      });
      return;
    }
    onOk();
  }

  function deleteDetail() {
    if (!state.detailId) { return; }
    var isBuiltin = state.detailSample && state.detailSample.scope === 'builtin';
    var message = isBuiltin
      ? '内置样本：将从字典隐藏该记录并记入抑制列表（不删除安装包内的原始资源），可在「管理员设备校准与急救工具箱」中恢复默认内置样本。此操作不可撤销。'
      : '确定删除该样本？此操作不可撤销。';
    askDanger({ title: isBuiltin ? '隐藏内置样本' : '删除样本', message: message,
      okText: isBuiltin ? '隐藏样本' : '确认删除' }, function () {
      doDeleteDetail();
    });
  }

  function doDeleteDetail() {
    if (!state.detailId) { return; }
    api('/api/v1/admin/samples/' + state.detailId, { method: 'DELETE' })
      .then(function (r) {
        var d = r.body || {};
        if (!d.ok) {
          setHint('sampleDetailHint', '删除失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
          return;
        }
        if ($('sampleDetailModal')) { $('sampleDetailModal').hidden = true; }
        state.detailId = null;
        load();
      }).catch(function () {
        setHint('sampleDetailHint', '网络异常，删除未完成', 'err');
      });
  }

  /* ---------------------------------------------------------------- 上传弹窗 */
  function openUpload() {
    state.uploadImage = '';
    // Gate 18C：自动带入当前所在分类 Tab（具体分类优先；底板与模型分组取 board；全部/待审候选默认 crop_seed）
    var filterCat = String(state.filters.category || '');
    var preCat = filterCat ? (filterCat.split(',')[0] || 'crop_seed') : 'crop_seed';
    if (preCat) {
      var catSel = $('sampleUploadCategory');
      if (catSel) {
        var has = Array.prototype.some.call(catSel.options, function (opt) { return opt.value === preCat; });
        catSel.value = has ? preCat : 'crop_seed';
      }
    }
    if ($('sampleUploadName')) { $('sampleUploadName').value = ''; }
    if ($('sampleUploadThreshold')) { $('sampleUploadThreshold').value = ''; }
    if ($('sampleUploadNote')) { $('sampleUploadNote').value = ''; }
    if ($('sampleUploadRoi')) { $('sampleUploadRoi').value = ''; }
    if ($('sampleUploadScope')) { $('sampleUploadScope').value = 'global'; }
    if ($('sampleUploadOwnerField')) { $('sampleUploadOwnerField').hidden = true; }
    if ($('sampleUploadMinutes')) { $('sampleUploadMinutes').value = '60'; }
    toggleMinutesFields();
    if ($('sampleUploadFile')) { $('sampleUploadFile').value = ''; }
    if ($('sampleUploadPreview')) {
      $('sampleUploadPreview').innerHTML = '<span class="hint">尚未选择图片</span>';
    }
    setHint('sampleUploadHint', '');
    if ($('sampleUploadModal')) { $('sampleUploadModal').hidden = false; }
  }

  function submitUpload() {
    var name = ($('sampleUploadName') && $('sampleUploadName').value || '').trim();
    if (!name) { setHint('sampleUploadHint', '请填写样本名称', 'err'); return; }
    if (!state.uploadImage) { setHint('sampleUploadHint', '请选择要上传的样本图片', 'err'); return; }
    var scope = $('sampleUploadScope') ? $('sampleUploadScope').value : 'global';
    var owner = null;
    if (scope === 'user') {
      owner = Number($('sampleUploadOwner') && $('sampleUploadOwner').value || 0);
      if (!owner) { setHint('sampleUploadHint', '用户私有样本需要填写所属用户 ID', 'err'); return; }
    }
    var thresholdRaw = ($('sampleUploadThreshold') && $('sampleUploadThreshold').value || '').trim();
    var category = $('sampleUploadCategory') ? $('sampleUploadCategory').value : 'crop_seed';
    var params = {};
    if (String(category || '') === 'crop_seed') {
      var minutes = readMinutes('sampleUploadMinutes');
      if (!minutes) {
        setHint('sampleUploadHint', '成熟时间请输入 1～1440 之间的整数（分钟）', 'err');
        return;
      }
      params.minutes = minutes;
    }
    var payload = {
      name: name,
      category: category,
      scope: scope,
      owner_user_id: owner,
      threshold: thresholdRaw === '' ? null : Number(thresholdRaw),
      roi_json: ($('sampleUploadRoi') && $('sampleUploadRoi').value || '').trim(),
      note: ($('sampleUploadNote') && $('sampleUploadNote').value || '').trim(),
      params: params,
      image_base64: state.uploadImage,
      source: 'manual'
    };
    var btn = $('btnSampleUploadSubmit');
    if (btn) { btn.disabled = true; }
    api('/api/v1/admin/samples', { method: 'POST', body: payload }).then(function (r) {
      if (btn) { btn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        setHint('sampleUploadHint', '上传失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      if ($('sampleUploadModal')) { $('sampleUploadModal').hidden = true; }
      load();
    }).catch(function () {
      if (btn) { btn.disabled = false; }
      setHint('sampleUploadHint', '网络异常，上传未完成', 'err');
    });
  }

  /* ---------------------------------------------------------------- 自进化策略卡片 */
  function paintPolicy() {
    var policy = (state.meta && state.meta.policy) || {};
    var collect = $('s-auto-collect');
    if (collect) { collect.checked = policy.sample_auto_collect_enabled !== false; }
    var gridDefault = $('s-grid-model-default');
    if (gridDefault) { gridDefault.checked = policy.farm_grid_model_beta_default !== false; }
    var mode = policy.sample_auto_promote_mode === 'auto' ? 'auto' : 'manual';
    var manual = $('s-promote-manual');
    var auto = $('s-promote-auto');
    if (manual) { manual.checked = mode === 'manual'; }
    if (auto) { auto.checked = mode === 'auto'; }
    var hits = $('s-auto-promote-hits');
    if (hits) {
      hits.value = String(Number(policy.sample_auto_promote_hits || 3));
      hits.disabled = mode !== 'auto';
    }
    // Gate 18C：异构地块台账三档灰度 + 齐步收敛合并窗口
    var ledgerMode = String(policy.hetero_ledger_mode || 'shadow');
    if (['off', 'shadow', 'active'].indexOf(ledgerMode) < 0) { ledgerMode = 'shadow'; }
    ['off', 'shadow', 'active'].forEach(function (item) {
      var el = $('s-ledger-' + item);
      if (el) { el.checked = ledgerMode === item; }
    });
    var ledgerLabels = { off: '关闭', shadow: '影子观察', active: '全面接管' };
    // Gate 20B：自动种植执行引擎灰度（legacy 经典 / blueprint 24 格蓝图引擎 v2）
    var engineMode = String(policy.farm_engine_mode || 'legacy');
    if (['legacy', 'blueprint'].indexOf(engineMode) < 0) { engineMode = 'legacy'; }
    var engineSelect = $('s-farm-engine-mode');
    if (engineSelect) { engineSelect.value = engineMode; }
    var engineLabels = { legacy: '经典引擎', blueprint: '蓝图引擎 v2' };
    var convInput = $('hetero-convergence-minutes');
    if (convInput) {
      convInput.value = String(policy.hetero_convergence_minutes == null ? 15 : policy.hetero_convergence_minutes);
    }
    var summary = $('samplePolicySummary');
    if (summary) {
      summary.textContent = (collect && collect.checked ? '自动采集已开启' : '自动采集已关闭') +
        ' · ' + (mode === 'auto' ? ('命中 ' + (hits ? hits.value : '3') + ' 次自动转正') : '人工审核转正') +
        ' · ' + ((gridDefault && gridDefault.checked) ? '地块 Beta 默认开启' : '地块 Beta 默认关闭') +
        ' · 台账' + (ledgerLabels[ledgerMode] || '影子观察') +
        ' · ' + (engineLabels[engineMode] || '经典引擎');
    }
    paintVlm();
  }

  function paintVlm() {
    var el = $('sampleVlmStatus');
    if (!el) { return; }
    var vlm = (state.meta && state.meta.vlm) || {};
    var parts = [];
    if (!vlm.vlm_enabled) {
      parts.push('主模型：未启用');
    } else if (!vlm.vlm_ready) {
      parts.push('主模型：配置不完整');
    } else {
      var main = '主模型：已启用 · ' + (vlm.vlm_model || '未设置模型');
      if (vlm.vlm_last_status === 'ok') { main += ' · 最近正常 ' + (vlm.vlm_last_latency_ms || 0) + 'ms'; }
      else if (vlm.vlm_last_status === 'error') { main += ' · 最近测试失败'; }
      parts.push(main);
    }
    if (vlm.vision_fallback_enabled) {
      var fb = '备用模型：' + (vlm.vision_fallback_ready ? '已就绪' : '配置不完整') +
        ' · ' + (vlm.vision_fallback_model || '未设置模型');
      if (vlm.vision_fallback_last_status === 'ok') {
        fb += ' · ' + (vlm.vision_fallback_last_latency_ms || 0) + 'ms';
      }
      parts.push(fb);
    } else {
      parts.push('备用模型：未启用');
    }
    var quota = vlm.quota || {};
    if (quota.limit) {
      parts.push('L2 兜底 VLM 配额 ' + (quota.remaining == null ? quota.limit : quota.remaining) +
        '/' + quota.limit + '（' + Math.round((quota.window_seconds || 600) / 60) + ' 分钟窗口' +
        (quota.reset_in_seconds ? '，' + quota.reset_in_seconds + ' 秒后重置' : '') + '）');
    }
    el.textContent = parts.join(' ｜ ');
  }

  function savePolicy(patch) {
    setHint('samplePolicyHint', '保存中…');
    return api('/api/v1/admin/samples/policy', { method: 'PATCH', body: patch }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setHint('samplePolicyHint', '保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      state.meta.policy = d.policy || state.meta.policy;
      if (d.vlm) { state.meta.vlm = d.vlm; }
      paintPolicy();
      setHint('samplePolicyHint', '策略已保存', 'ok');
    }).catch(function () {
      setHint('samplePolicyHint', '网络异常，策略保存未完成', 'err');
    });
  }

  /* ---------------------------------------------------------------- 管理员工具箱 */
  function toolResult(text, tone) {
    var el = $('sampleToolResult');
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint sample-tool-result' + (tone ? (' ' + tone) : '');
  }

  function redetectGarden() {
    toolResult('正在重新检测地块…');
    api('/api/v1/farm/detect', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        toolResult('自动检测未成功：' + (d.msg || d.detail || ('HTTP ' + r.status)) +
          '；可点击「手动标记四角地块中心」。', 'err');
        return;
      }
      var garden = (d.report || {}).garden || {};
      if (garden.found) {
        toolResult('自动检测完成，地块位置已更新。', 'ok');
      } else {
        toolResult('自动检测未确认地块，请点击「手动标记四角地块中心」。', 'err');
      }
    }).catch(function () { toolResult('网络异常，检测未启动', 'err'); });
  }

  function clearTrayCache() {
    toolResult('正在清除作物栏自动定位缓存…');
    api('/api/v1/recognition/seedbar/clear', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        toolResult('清除失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      toolResult(d.msg || (d.removed ? '已清除作物栏自动定位缓存' : '没有可清除的作物栏自动定位缓存'), 'ok');
    }).catch(function () { toolResult('网络异常，清除请求未完成', 'err'); });
  }

  var PAGE_LABELS = {
    'own-garden': '自己的花园', 'star-home': '星空主页', 'star-search': '星空寻友',
    'friend-garden': '好友花园', 'garden-orders': '花园订单', 'seedbar': '作物栏',
    'friend-list': '好友列表'
  };

  function redetectPages() {
    toolResult('正在比对页面基准…');
    api('/api/v1/recognition/pages/redetect', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        toolResult('页面基准识别失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      var pages = (d.pages || []).slice(0, 3).map(function (p) {
        return (PAGE_LABELS[p.key] || p.key) + ' ' + Number(p.score).toFixed(3);
      });
      toolResult('最佳：' + (PAGE_LABELS[d.best] || d.best || '未识别') + '（' + pages.join(' · ') + '）', 'ok');
    }).catch(function () { toolResult('网络异常，页面识别未完成', 'err'); });
  }

  function captureSeed() {
    var name = ($('sample-seed-crop') && $('sample-seed-crop').value || '').trim();
    if (!name) {
      toolResult('请先填写要采集的作物名（如 芋泥毛绒绒 / 黄色时光珀）', 'err');
      if ($('sample-seed-crop')) { $('sample-seed-crop').focus(); }
      return;
    }
    toolResult('正在打开「' + name + '」的播种图标采集…');
    if (window.SfaCalibrate && typeof window.SfaCalibrate.seed === 'function') {
      window.SfaCalibrate.seed(name);
    } else {
      toolResult('校准组件尚未加载', 'err');
    }
  }

  /* ---------------------------------------------------------------- 事件绑定 */
  function bind() {
    var root = $('samplesRoot');
    if (!root) { return; }
    var chips = $('sampleCategoryChips');
    if (chips) {
      chips.addEventListener('click', function (ev) {
        var button = ev.target && ev.target.closest ? ev.target.closest('.sample-chip') : null;
        if (!button) { return; }
        Array.prototype.forEach.call(chips.querySelectorAll('.sample-chip'), function (el) {
          el.classList.toggle('on', el === button);
        });
        if (button.hasAttribute('data-sample-status')) {
          state.filters.status = button.getAttribute('data-sample-status') || '';
          state.filters.category = '';
          if ($('sampleStatusFilter')) { $('sampleStatusFilter').value = state.filters.status; }
        } else {
          state.filters.category = button.getAttribute('data-sample-cat') || '';
          state.filters.status = '';
          if ($('sampleStatusFilter')) { $('sampleStatusFilter').value = ''; }
        }
        renderCards();
      });
    }
    if ($('sampleScopeFilter')) {
      $('sampleScopeFilter').addEventListener('change', function () {
        state.filters.scope = this.value; renderCards();
      });
    }
    if ($('sampleStatusFilter')) {
      $('sampleStatusFilter').addEventListener('change', function () {
        state.filters.status = this.value; renderCards();
      });
    }
    if ($('sampleSearch')) {
      $('sampleSearch').addEventListener('input', function () {
        state.filters.q = this.value; renderCards();
      });
    }
    if ($('sampleCards')) {
      $('sampleCards').addEventListener('click', function (ev) {
        var act = ev.target && ev.target.closest ? ev.target.closest('.sample-act') : null;
        if (act) {
          ev.preventDefault();
          ev.stopPropagation();
          var action = act.getAttribute('data-sample-act');
          if (action === 'reject') {
            askDanger({ title: '驳回候选样本', message: '驳回将删除该候选样本与图片，确定继续？',
              okText: '驳回并清理' }, function () {
              act.disabled = true;
              reviewSample(act.getAttribute('data-sample-id'), action, '');
            });
            return;
          }
          act.disabled = true;
          reviewSample(act.getAttribute('data-sample-id'), action, '');
          return;
        }
        var card = ev.target && ev.target.closest ? ev.target.closest('.sample-card') : null;
        if (card) { openDetail(card.getAttribute('data-sample-id')); }
      });
      $('sampleCards').addEventListener('keydown', function (ev) {
        if (ev.key !== 'Enter' && ev.key !== ' ') { return; }
        var card = ev.target && ev.target.closest ? ev.target.closest('.sample-card') : null;
        if (card && !(ev.target.closest && ev.target.closest('.sample-act'))) {
          ev.preventDefault();
          openDetail(card.getAttribute('data-sample-id'));
        }
      });
    }
    ['sampleDetailCategory', 'sampleUploadCategory'].forEach(function (id) {
      var el = $(id);
      if (el) { el.addEventListener('change', toggleMinutesFields); }
    });
    if ($('btnSampleUpload')) { $('btnSampleUpload').addEventListener('click', openUpload); }
    if ($('sampleUploadClose')) { $('sampleUploadClose').addEventListener('click', function () { $('sampleUploadModal').hidden = true; }); }
    if ($('btnSampleUploadCancel')) { $('btnSampleUploadCancel').addEventListener('click', function () { $('sampleUploadModal').hidden = true; }); }
    if ($('btnSampleUploadSubmit')) { $('btnSampleUploadSubmit').addEventListener('click', submitUpload); }
    if ($('sampleUploadScope')) {
      $('sampleUploadScope').addEventListener('change', function () {
        if ($('sampleUploadOwnerField')) { $('sampleUploadOwnerField').hidden = this.value !== 'user'; }
      });
    }
    if ($('sampleUploadFile')) {
      $('sampleUploadFile').addEventListener('change', function () {
        var file = this.files && this.files[0];
        if (!file) { state.uploadImage = ''; return; }
        readFileDataUrl(file).then(function (dataUrl) {
          state.uploadImage = dataUrl;
          if ($('sampleUploadPreview')) {
            $('sampleUploadPreview').innerHTML = '<img src="' + esc(dataUrl) + '" alt="待上传样本预览">';
          }
        }).catch(function () { setHint('sampleUploadHint', '读取图片失败', 'err'); });
      });
    }
    if ($('sampleDetailClose')) { $('sampleDetailClose').addEventListener('click', function () { $('sampleDetailModal').hidden = true; }); }
    // Gate 19C：底部「关闭」按钮已删除；Esc 键与点击遮罩仍可关闭详情弹窗
    document.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Escape' && ev.key !== 'Esc') { return; }
      if ($('sampleDetailModal') && !$('sampleDetailModal').hidden) { $('sampleDetailModal').hidden = true; }
      if ($('sampleUploadModal') && !$('sampleUploadModal').hidden) { $('sampleUploadModal').hidden = true; }
    });
    if ($('btnSampleDetailSave')) { $('btnSampleDetailSave').addEventListener('click', saveDetail); }
    if ($('btnSamplePromote')) { $('btnSamplePromote').addEventListener('click', promoteDetail); }
    if ($('btnSampleDeviceOnly')) {
      $('btnSampleDeviceOnly').addEventListener('click', function () {
        if (state.detailId) {
          reviewSample(state.detailId, 'device', 'sampleDetailHint').then(function (ok) {
            if (ok) { load(); }
          });
        }
      });
    }
    if ($('btnSampleReject')) {
      $('btnSampleReject').addEventListener('click', function () {
        if (!state.detailId) { return; }
        askDanger({ title: '驳回候选样本', message: '驳回将删除该候选样本与图片，确定继续？',
          okText: '驳回并清理' }, function () {
          reviewSample(state.detailId, 'reject', 'sampleDetailHint').then(function (ok) {
            if (ok) { state.detailId = null; }
          });
        });
      });
    }
    if ($('btnSampleDelete')) { $('btnSampleDelete').addEventListener('click', deleteDetail); }
    if ($('sampleDetailFile')) {
      $('sampleDetailFile').addEventListener('change', function () {
        var file = this.files && this.files[0];
        if (file) { replaceDetailImage(file); }
        this.value = '';
      });
    }
    ['sampleDetailModal', 'sampleUploadModal'].forEach(function (id) {
      var modal = $(id);
      if (modal) {
        modal.addEventListener('click', function (ev) {
          if (ev.target === modal) { modal.hidden = true; }
        });
      }
    });
    if ($('s-auto-collect')) {
      $('s-auto-collect').addEventListener('change', function () {
        savePolicy({ sample_auto_collect_enabled: !!this.checked });
      });
    }
    if ($('s-grid-model-default')) {
      $('s-grid-model-default').addEventListener('change', function () {
        savePolicy({ farm_grid_model_beta_default: !!this.checked });
      });
    }
    ['s-promote-manual', 's-promote-auto'].forEach(function (id) {
      var el = $(id);
      if (el) {
        el.addEventListener('change', function () {
          if (!this.checked) { return; }
          var hits = $('s-auto-promote-hits');
          if (hits) { hits.disabled = this.value !== 'auto'; }
          savePolicy({ sample_auto_promote_mode: this.value });
        });
      }
    });
    if ($('s-auto-promote-hits')) {
      $('s-auto-promote-hits').addEventListener('change', function () {
        var value = Number(this.value || 3);
        savePolicy({ sample_auto_promote_hits: value });
      });
    }
    ['s-ledger-off', 's-ledger-shadow', 's-ledger-active'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        if (this.checked) { savePolicy({ hetero_ledger_mode: this.value }); }
      });
    });
    if ($('hetero-convergence-minutes')) {
      $('hetero-convergence-minutes').addEventListener('change', function () {
        var raw = String(this.value == null ? '' : this.value).trim();
        var value = parseInt(raw, 10);
        if (raw === '' || isNaN(value) || String(value) !== raw || value < 0 || value > 120) {
          setHint('samplePolicyHint', '齐步收敛合并窗口请输入 0～120 之间的整数（分钟）', 'err');
          paintPolicy();
          return;
        }
        savePolicy({ hetero_convergence_minutes: value });
      });
    }
    if ($('s-farm-engine-mode')) {
      $('s-farm-engine-mode').addEventListener('change', function () {
        if (this.value !== 'legacy' && this.value !== 'blueprint') { paintPolicy(); return; }
        savePolicy({ farm_engine_mode: this.value });
      });
    }
    if ($('btnSampleRestoreBuiltins')) {
      $('btnSampleRestoreBuiltins').addEventListener('click', function () {
        askDanger({ title: '恢复默认内置样本',
          message: '将清空内置样本抑制列表并重新同步（不覆盖已有全局/用户样本与管理员修改）。确定继续？',
          okText: '恢复默认' }, function () {
          api('/api/v1/admin/samples/restore-builtins', { method: 'POST', body: {} }).then(function (r) {
            var d = r.body || {};
            if (!d.ok) {
              setHint('sampleToolResult', '恢复失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
              return;
            }
            setHint('sampleToolResult', '已恢复默认内置样本', 'ok');
            load();
          }).catch(function () {
            setHint('sampleToolResult', '网络异常，恢复未完成', 'err');
          });
        });
      });
    }
    if ($('btnSampleRedetect')) { $('btnSampleRedetect').addEventListener('click', redetectGarden); }
    if ($('btnSampleCorners')) {
      $('btnSampleCorners').addEventListener('click', function () {
        if (window.SfaCalibrate) { window.SfaCalibrate.corners(); }
      });
    }
    if ($('btnSampleClearTray')) { $('btnSampleClearTray').addEventListener('click', clearTrayCache); }
    if ($('btnSamplePagesRedetect')) { $('btnSamplePagesRedetect').addEventListener('click', redetectPages); }
    if ($('btnSamplePreviews')) {
      $('btnSamplePreviews').addEventListener('click', function () {
        if (window.SfaCalibrate) { window.SfaCalibrate.previews(); }
      });
    }
    if ($('btnSampleSeedCapture')) { $('btnSampleSeedCapture').addEventListener('click', captureSeed); }
  }

  window.SfaSamples = {
    ensureLoaded: ensureLoaded,
    reload: load,
    openDetail: openDetail
  };

  document.addEventListener('DOMContentLoaded', bind);
})();
