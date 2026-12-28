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
    view: 'samples',
    page: 1,
    pageSize: 24,
    detailId: null,
    detailSample: null,
    uploadImage: '',
    dt: {
      loaded: false,
      crops: [],
      stages: [],
      summary: {},
      plots: [],
      numbering: {},
      themes: [],
      tab: 'crops',
      editCode: null,
      editCrop: null,
      flash: ''
    }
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

  /* Gate 21J：通用样本列表轻量分页（默认每页 24 条） */
  function renderSamplePager(total, totalPages, page) {
    var pager = $('samplePager');
    if (!pager) { return; }
    pager.hidden = String(state.view || 'samples') !== 'samples';
    var info = $('samplePageInfo');
    if (info) { info.textContent = '第 ' + page + ' / ' + totalPages + ' 页'; }
    var prev = $('samplePagePrev');
    var next = $('samplePageNext');
    if (prev) { prev.disabled = page <= 1 || total <= 0; }
    if (next) { next.disabled = page >= totalPages || total <= 0; }
  }

  function goSamplePage(delta) {
    var items = filteredSamples();
    var pageSize = Math.max(1, Number(state.pageSize) || 24);
    var totalPages = Math.max(1, Math.ceil(items.length / pageSize));
    var target = Math.max(1, Math.min(totalPages, Number(state.page || 1) + Number(delta || 0)));
    if (target === state.page) { return; }
    state.page = target;
    renderCards();
    var card = $('sampleListCard');
    if (card && card.scrollIntoView) { card.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
  }

  function renderCards() {
    var host = $('sampleCards');
    var summary = $('sampleListSummary');
    if (!host) { return; }
    var view = String(state.view || 'samples');
    var archivePane = $('sampleArchivePane');
    var plotsPane = $('samplePlotsPane');
    var filters = document.querySelector('.sample-filters');
    if (archivePane) { archivePane.hidden = view !== 'archive'; }
    if (plotsPane) { plotsPane.hidden = view !== 'plots'; }
    if (filters) { filters.hidden = view !== 'samples'; }
    host.hidden = view !== 'samples';
    if (view === 'archive' || view === 'plots') {
      host.innerHTML = '';
      if (summary) {
        summary.textContent = view === 'archive' ? '作物种子 / 作物档案' : '地块编号与主题 UI 样本';
      }
      if (!state.dt.loaded) { loadDigitalTwin(); }
      else { renderDigitalTwin(); }
      return;
    }
    var items = filteredSamples();
    var pageSize = Math.max(1, Number(state.pageSize) || 24);
    var totalPages = Math.max(1, Math.ceil(items.length / pageSize));
    if (state.page > totalPages) { state.page = totalPages; }
    if (state.page < 1) { state.page = 1; }
    var page = state.page;
    var start = (page - 1) * pageSize;
    var paged = items.slice(start, start + pageSize);
    renderSamplePager(items.length, totalPages, page);
    if (summary) {
      summary.textContent = '共 ' + state.samples.length + ' 个样本，当前筛选显示 ' + items.length +
        ' 个 · 第 ' + page + '/' + totalPages + ' 页';
    }
    if (!items.length) {
      host.innerHTML = '<div class="sample-empty hint">没有匹配的样本；可调整筛选条件或上传新样本。</div>';
      return;
    }
    host.innerHTML = paged.map(function (item) {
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
        effectBadgeHtml(sample) +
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

  /* Gate 20J：样本详情诚实标注运行期生效范围（crop_seed / global_ui 真正被运行期读取） */
  function effectBadgeHtml(sample) {
    var cat = String((sample && sample.category) || '');
    var live = cat === 'crop_seed' || cat === 'global_ui';
    if (live) {
      return '<span class="badge live" title="运行期会被 FarmRunner / BlueprintEngine 读取使用">运行期生效</span>';
    }
    return '<span class="badge archive" title="仅归档参考，当前没有被运行期读取">仅归档参考</span>';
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
    // Gate 20J：候选仅管理员人工审核后全局生效（旧自动转正配置后端只读兼容，不再展示占位选项）
    // Gate 20G：台账三选一 UI 已移除（旧字段仅后端只读兼容）；仅保留齐步收敛合并窗口
    // Gate 20B/20G：自动种植执行引擎（blueprint 默认，异常自动降级；legacy 兜底兼容）
    var engineMode = String(policy.farm_engine_mode || 'blueprint');
    if (['legacy', 'blueprint'].indexOf(engineMode) < 0) { engineMode = 'blueprint'; }
    var engineSelect = $('s-farm-engine-mode');
    if (engineSelect) { engineSelect.value = engineMode; }
    var engineLabels = { legacy: '经典引擎（兜底兼容）', blueprint: '蓝图引擎（默认，异常自动降级）' };
    var convInput = $('hetero-convergence-minutes');
    if (convInput) {
      convInput.value = String(policy.hetero_convergence_minutes == null ? 15 : policy.hetero_convergence_minutes);
    }
    var summary = $('samplePolicySummary');
    if (summary) {
      summary.textContent = (collect && collect.checked ? '自动采集已开启' : '自动采集已关闭') +
        ' · 人工审核转正' +
        ' · ' + (engineLabels[engineMode] || '蓝图引擎（默认，异常自动降级）') +
        ' · 齐步收敛 ' + (convInput ? convInput.value : '15') + ' 分钟';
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
    toolResult('正在执行当前帧地块识别诊断（只读，不修改标定）…');
    api('/api/v1/farm/detect', { method: 'POST', body: {} }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        toolResult('地块识别诊断未成功：' + (d.msg || d.detail || ('HTTP ' + r.status)) +
          '（未修改标定）；可点击「手动标记四角地块中心」。', 'err');
        return;
      }
      var garden = (d.report || {}).garden || {};
      if (garden.found) {
        toolResult('已完成当前帧地块识别诊断（未修改标定）。', 'ok');
      } else {
        toolResult('当前帧地块识别诊断未确认地块（未修改标定），请检查画面或使用「手动标记四角地块中心」。', 'err');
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

  /* ---------------------------------------------------------------- Gate 21A：数字孪生底座 */
  function loadDigitalTwin() {
    var summary = $('dtCropSummary');
    if (summary && !state.dt.loaded) { summary.textContent = '正在读取标准作物档案…'; }
    return Promise.all([
      api('/api/v1/admin/crops'),
      api('/api/v1/admin/twin/plots'),
      api('/api/v1/admin/theme-ui-assets')
    ]).then(function (results) {
      var cropsBody = (results[0] && results[0].body) || {};
      var plotsBody = (results[1] && results[1].body) || {};
      var themesBody = (results[2] && results[2].body) || {};
      if (cropsBody.ok) {
        state.dt.crops = cropsBody.crops || [];
        state.dt.stages = cropsBody.stages || [];
        state.dt.summary = cropsBody.summary || {};
      }
      if (plotsBody.ok) {
        state.dt.plots = plotsBody.plots || [];
        state.dt.numbering = plotsBody.numbering || {};
      }
      if (themesBody.ok) { state.dt.themes = themesBody.themes || []; }
      state.dt.loaded = true;
      renderDigitalTwin();
    }).catch(function () {
      if ($('dtCropSummary')) { $('dtCropSummary').textContent = '数字孪生底座读取失败，请稍后重试'; }
    });
  }

  function renderDigitalTwin() {
    renderCropMatrix();
    renderPlotBoard();
    renderThemeAssets();
    var badge = $('dtSummaryBadge');
    if (badge) {
      badge.textContent = state.dt.crops.length + ' 种作物 · ' + state.dt.plots.length + ' 格地块';
    }
  }

  function cropIconHtml(crop, big) {
    var cls = big ? 'dt-crop-icon dt-crop-icon-lg' : 'dt-crop-icon';
    var size = big ? 52 : 44;
    var name = esc(crop.name || crop.crop_code || '');
    if (crop.icon_exists && crop.icon_url) {
      return '<img class="' + cls + '" src="' + esc(crop.icon_url) + '" alt="' + name +
        '" width="' + size + '" height="' + size + '" loading="lazy">';
    }
    return '<span class="' + cls + ' dt-icon-missing" aria-hidden="true">' +
      esc(String(crop.crop_code || '').slice(1) || '?') + '</span>';
  }

  var COVERAGE_STATUS_LABELS = { active: '已生效', candidate: '待审候选', missing: '缺失' };

  function coverageHtml(crop) {
    var stages = state.dt.stages.length ? state.dt.stages : [
      { key: 'seed', label: '种子' }, { key: 'seedling', label: '幼苗' },
      { key: 'bud', label: '花苞' }, { key: 'mature', label: '成熟' }
    ];
    var coverage = crop.coverage || {};
    var states = crop.coverage_states || {};
    return '<div class="dt-crop-coverage" aria-label="' + esc(crop.name) + ' 四阶段样本覆盖">' +
      stages.map(function (stage) {
        var info = states[stage.key] || {};
        var status = info.status || (coverage[stage.key] ? 'active' : 'missing');
        var statusLabel = COVERAGE_STATUS_LABELS[status] || '缺失';
        var themes = (info.themes || []).join(' / ');
        var title = stage.label + '样本：' + statusLabel + (themes ? ('（主题：' + themes + '）') : '');
        if (status === 'candidate') {
          return '<button type="button" class="dt-cov candidate dt-cov-btn" data-dt-review-stage="' +
            esc(stage.key) + '" data-dt-review-crop="' + esc(crop.name || '') + '" title="' +
            esc(title + ' · 点击直达待审列表') + '" aria-label="' + esc(title + '，点击查看待审候选') +
            '"><i aria-hidden="true"></i>' + esc(stage.label) + '</button>';
        }
        return '<span class="dt-cov ' + (status === 'active' ? 'on' : 'off') + '" title="' +
          esc(title) + '" aria-label="' + esc(title) + '"><i aria-hidden="true"></i>' +
          esc(stage.label) + '</span>';
      }).join('') + '</div>';
  }

  function themesHtml(crop) {
    var themes = crop.coverage_themes || [];
    if (!themes.length) {
      return '<div class="dt-crop-themes"><span class="hint">覆盖主题：暂无</span></div>';
    }
    return '<div class="dt-crop-themes"><span class="hint">覆盖主题</span>' +
      themes.map(function (label) {
        return '<span class="dt-theme-tag">' + esc(label) + '</span>';
      }).join('') + '</div>';
  }

  function tiersText(crop) {
    var tiers = crop.stage_tiers || [];
    if (!tiers.length) { return '无阶梯参数'; }
    return tiers.map(function (item) {
      return '阶' + item.tier + ' ' + item.need_qty + '棵/+' + item.exp + 'exp';
    }).join(' · ');
  }

  function jumpToCandidateReview(cropName) {
    state.view = 'samples';
    state.page = 1;
    state.filters.category = '';
    state.filters.scope = '';
    state.filters.status = 'candidate';
    state.filters.q = String(cropName || '').trim();
    if ($('sampleStatusFilter')) { $('sampleStatusFilter').value = 'candidate'; }
    if ($('sampleScopeFilter')) { $('sampleScopeFilter').value = ''; }
    if ($('sampleSearch')) { $('sampleSearch').value = state.filters.q; }
    var chips = $('sampleCategoryChips');
    if (chips) {
      Array.prototype.forEach.call(chips.querySelectorAll('.sample-chip'), function (chip) {
        chip.classList.toggle('on',
          chip.hasAttribute('data-sample-status') &&
          chip.getAttribute('data-sample-status') === 'candidate');
      });
    }
    var card = $('sampleListCard');
    if (card && card.scrollIntoView) { card.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
    load();
  }

  function renderCropMatrix() {
    var grid = $('dtCropGrid');
    if (!grid) { return; }
    var crops = state.dt.crops || [];
    var summary = state.dt.summary || {};
    var summaryEl = $('dtCropSummary');
    if (summaryEl) {
      summaryEl.textContent = '共 ' + (summary.total || crops.length) + ' 种标准作物 · 已解锁 ' +
        (summary.unlocked == null ? 0 : summary.unlocked) + ' · 未解锁 ' +
        (summary.locked == null ? 0 : summary.locked) +
        ' · 三态样本：绿=已生效 / 黄=待审候选 / 灰=缺失 · 点击「编辑档案」维护生长时间 / 解锁状态 / 升阶阶梯' +
        (state.dt.flash ? (' · ' + state.dt.flash) : '');
    }
    if (!crops.length) {
      grid.innerHTML = '<div class="sample-empty hint">尚未读取到作物档案</div>';
      return;
    }
    grid.innerHTML = crops.map(function (crop) {
      var code = String(crop.crop_code || '');
      var unlocked = !!crop.is_unlocked;
      var tiers = crop.stage_tiers || [];
      var tierCount = crop.tier_count == null ? tiers.length : Number(crop.tier_count);
      return '<article class="dt-crop-card" data-crop-code="' + esc(code) + '">' +
        '<div class="dt-crop-top">' +
          cropIconHtml(crop, false) +
          '<div class="dt-crop-title">' +
            '<span class="dt-crop-code mono">' + esc(code) + '</span>' +
            '<b class="dt-crop-name">' + esc(crop.name || '') + '</b>' +
            '<span class="hint dt-crop-planet">' + esc(crop.planet || '—') + ' · ' +
              esc(crop.grow_minutes) + ' 分钟</span>' +
          '</div>' +
          '<span class="badge ' + (unlocked ? 'ok' : '') + '">' +
            (unlocked ? '已解锁' : '未解锁') + '</span>' +
        '</div>' +
        '<div class="dt-crop-meta">' +
          '<span>当前阶 ' + esc(crop.current_tier) + '</span>' +
          '<span>已种 ' + esc(crop.harvested_qty) + '</span>' +
          '<span class="dt-crop-tier-count">升阶 ' + esc(tierCount) + ' 档</span>' +
          '<span class="dt-crop-tiers" title="' + esc(tiersText(crop)) + '">' +
            esc(tiersText(crop)) + '</span>' +
        '</div>' +
        '<div class="dt-crop-coverage-row">' + coverageHtml(crop) + themesHtml(crop) + '</div>' +
        '<div class="dt-crop-actions">' +
          '<span class="hint dt-crop-unlock">' + esc(crop.unlock_method || '—') + '</span>' +
          '<button class="btn ghost sm" type="button" data-dt-edit="' + esc(code) + '">编辑档案</button>' +
        '</div>' +
      '</article>';
    }).join('');
  }

  var PLOT_STATE_LABELS = {
    locked: '未解锁', empty: '空地', growing: '生长中', mature: '成熟', unknown: '待核对'
  };

  function renderPlotBoard() {
    var board = $('dtBoard');
    if (!board) { return; }
    var plots = state.dt.plots || [];
    if (!plots.length) {
      board.innerHTML = '<div class="sample-empty hint">尚未读取到地块台账</div>';
      return;
    }
    var rows = [];
    for (var row = 0; row < 6; row += 1) {
      var cells = plots.filter(function (plot) { return Number(plot.row_idx) === row; });
      cells.sort(function (a, b) { return Number(a.col_idx) - Number(b.col_idx); });
      rows.push(cells);
    }
    board.innerHTML = rows.map(function (cells, rowIndex) {
      return '<div class="dt-board-row dt-row-r' + rowIndex + '" role="presentation">' +
        cells.map(function (plot) {
          var unlocked = !!plot.is_unlocked;
          var stateLabel = unlocked
            ? (PLOT_STATE_LABELS[plot.state] || plot.state || '待核对')
            : '未解锁';
          return '<div class="dt-plot ' + (unlocked ? 'on' : 'locked') + '" role="listitem" ' +
            'data-plot-no="' + esc(plot.plot_no) + '" title="' + esc(plot.plot_no) + ' 号地块 · (' +
            esc(plot.row_idx) + ',' + esc(plot.col_idx) + ') · ' + esc(stateLabel) + '">' +
            '<b class="dt-plot-no">' + (Number(plot.plot_no) < 10 ? '0' : '') + esc(plot.plot_no) + '</b>' +
            '<small class="dt-plot-rc">(' + esc(plot.row_idx) + ',' + esc(plot.col_idx) + ')</small>' +
            '<span class="dt-plot-state">' + esc(stateLabel) + '</span>' +
          '</div>';
        }).join('') +
      '</div>';
    }).join('');
    var legend = $('dtBoardLegend');
    if (legend) {
      var unlockedCount = plots.filter(function (plot) { return !!plot.is_unlocked; }).length;
      legend.innerHTML = '<span class="dt-legend-item"><i class="dt-dot on" aria-hidden="true"></i>' +
        unlockedCount + ' 格已解锁</span>' +
        '<span class="dt-legend-item"><i class="dt-dot locked" aria-hidden="true"></i>' +
        (plots.length - unlockedCount) + ' 格未解锁</span>' +
        '<span class="dt-legend-item">1 号顶右 → 24 号底左</span>';
    }
  }

  function renderThemeAssets() {
    var host = $('dtThemeList');
    if (!host) { return; }
    var themes = state.dt.themes || [];
    if (!themes.length) {
      host.innerHTML = '<div class="sample-empty hint">尚未读取到主题 UI 样本</div>';
      return;
    }
    host.innerHTML = themes.map(function (theme) {
      var controls = theme.controls || [];
      return '<section class="dt-theme-card" data-theme-id="' + esc(theme.theme_id) + '">' +
        '<div class="dt-theme-head">' +
          '<b>' + esc(theme.label || theme.theme_id) + '</b>' +
          '<span class="hint">' + esc(theme.covered_count == null ? 0 : theme.covered_count) +
            '/' + esc(theme.total == null ? controls.length : theme.total) + ' 控件样本就绪</span>' +
        '</div>' +
        '<div class="dt-theme-controls">' +
        controls.map(function (item) {
          var enabled = !!item.enabled;
          var exists = !!item.asset_exists;
          return '<div class="dt-theme-row">' +
            '<div class="dt-theme-main">' +
              '<b>' + esc(item.control_label || item.control_key) + '</b>' +
              '<code class="dt-theme-key">' + esc(item.control_key) + '</code>' +
            '</div>' +
            '<span class="badge ' + (enabled ? 'ok' : '') + '">' + (enabled ? '启用' : '停用') + '</span>' +
            '<div class="dt-theme-sub">' +
              '<span class="dt-theme-path" title="' + esc(item.asset_path || '') + '">' +
                esc(item.asset_path || '—') + '</span>' +
              '<span>内缩 ' + esc(item.core_inset) + '%</span>' +
              '<span>阈值 ' + Number(item.match_threshold || 0).toFixed(2) + '</span>' +
              '<span class="dt-theme-file ' + (exists ? 'ok' : 'missing') + '">' +
                (exists ? '资源就绪' : '缺少资源') + '</span>' +
            '</div>' +
          '</div>';
        }).join('') +
        '</div>' +
      '</section>';
    }).join('');
  }

  function openCropModal(code) {
    var crop = null;
    (state.dt.crops || []).forEach(function (item) {
      if (String(item.crop_code) === String(code)) { crop = item; }
    });
    if (!crop) { return; }
    state.dt.editCode = crop.crop_code;
    state.dt.editCrop = crop;
    if ($('dtCropModalName')) { $('dtCropModalName').textContent = crop.name || crop.crop_code; }
    if ($('dtCropModalSub')) {
      $('dtCropModalSub').textContent = crop.crop_code + ' · ' + (crop.planet || '—') + ' · ' +
        (crop.unlock_method || '—');
    }
    var icon = $('dtCropModalIcon');
    if (icon) {
      if (crop.icon_exists && crop.icon_url) {
        icon.src = crop.icon_url;
        icon.alt = crop.name || crop.crop_code;
        icon.hidden = false;
      } else {
        icon.hidden = true;
        icon.removeAttribute('src');
      }
    }
    if ($('dtCropMinutes')) { $('dtCropMinutes').value = String(crop.grow_minutes); }
    if ($('dtCropUnlocked')) { $('dtCropUnlocked').value = crop.is_unlocked ? '1' : '0'; }
    if ($('dtCropTier')) { $('dtCropTier').value = String(crop.current_tier); }
    if ($('dtCropHarvested')) { $('dtCropHarvested').value = String(crop.harvested_qty); }
    if ($('dtCropTiers')) { $('dtCropTiers').value = JSON.stringify(crop.stage_tiers || []); }
    setHint('dtCropModalHint', '', '');
    if ($('dtCropModal')) { $('dtCropModal').hidden = false; }
  }

  function closeCropModal() {
    if ($('dtCropModal')) { $('dtCropModal').hidden = true; }
    state.dt.editCode = null;
    state.dt.editCrop = null;
  }

  function readDtInt(id, label, min, max) {
    var el = $(id);
    var raw = el ? String(el.value == null ? '' : el.value).trim() : '';
    if (!/^\d+$/.test(raw)) { return { error: label + '必须是整数' }; }
    var value = parseInt(raw, 10);
    if (value < min || value > max) {
      return { error: label + '必须在 ' + min + '～' + max + ' 之间' };
    }
    return { value: value };
  }

  function saveCropModal() {
    var code = state.dt.editCode;
    if (!code) { return; }
    var minutes = readDtInt('dtCropMinutes', '生长时间（分钟）', 1, 1440);
    if (minutes.error) { setHint('dtCropModalHint', minutes.error, 'err'); return; }
    var tier = readDtInt('dtCropTier', '当前阶数', 1, 99);
    if (tier.error) { setHint('dtCropModalHint', tier.error, 'err'); return; }
    var harvested = readDtInt('dtCropHarvested', '已种棵数', 0, 1000000000);
    if (harvested.error) { setHint('dtCropModalHint', harvested.error, 'err'); return; }
    var rawTiers = $('dtCropTiers') ? String($('dtCropTiers').value || '').trim() : '';
    var tiers = [];
    if (rawTiers) {
      try { tiers = JSON.parse(rawTiers); } catch (e) {
        setHint('dtCropModalHint', '升阶阶梯不是合法 JSON 数组', 'err');
        return;
      }
      if (!Array.isArray(tiers)) {
        setHint('dtCropModalHint', '升阶阶梯必须是 JSON 数组', 'err');
        return;
      }
      var bad = false;
      tiers = tiers.map(function (item) {
        if (!item || typeof item !== 'object' || Array.isArray(item)) { bad = true; return null; }
        var t = Number(item.tier); var n = Number(item.need_qty); var e = Number(item.exp);
        if (!isFinite(t) || !isFinite(n) || !isFinite(e) ||
            Math.floor(t) !== t || Math.floor(n) !== n || Math.floor(e) !== e ||
            t < 1 || t > 99 || n < 1 || e < 0) { bad = true; }
        return { tier: t, need_qty: n, exp: e };
      });
      if (bad) {
        setHint('dtCropModalHint', '每项阶梯需为整数对象：tier 1~99、need_qty ≥1、exp ≥0', 'err');
        return;
      }
    }
    var payload = {
      grow_minutes: minutes.value,
      is_unlocked: $('dtCropUnlocked') ? $('dtCropUnlocked').value === '1' : false,
      current_tier: tier.value,
      harvested_qty: harvested.value,
      stage_tiers: tiers
    };
    var saveBtn = $('dtCropModalSave');
    if (saveBtn) { saveBtn.disabled = true; }
    setHint('dtCropModalHint', '正在保存…', '');
    api('/api/v1/admin/crops/' + encodeURIComponent(code), {
      method: 'PUT', body: payload
    }).then(function (r) {
      if (saveBtn) { saveBtn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        setHint('dtCropModalHint', '保存失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      if (d.crop) {
        state.dt.crops = state.dt.crops.map(function (item) {
          return String(item.crop_code) === String(d.crop.crop_code) ? d.crop : item;
        });
      }
      state.dt.flash = '已保存 ' + code;
      closeCropModal();
      renderCropMatrix();
    }).catch(function () {
      if (saveBtn) { saveBtn.disabled = false; }
      setHint('dtCropModalHint', '网络异常，保存未完成', 'err');
    });
  }

  /* ---------------------------------------------------------------- 事件绑定 */
  function bind() {
    var root = $('samplesRoot');
    if (!root) { return; }
    root.addEventListener('click', function (ev) {
      var reviewDot = ev.target && ev.target.closest ? ev.target.closest('[data-dt-review-stage]') : null;
      if (reviewDot) {
        ev.preventDefault();
        jumpToCandidateReview(reviewDot.getAttribute('data-dt-review-crop') || '');
        return;
      }
      var edit = ev.target && ev.target.closest ? ev.target.closest('[data-dt-edit]') : null;
      if (edit) { openCropModal(edit.getAttribute('data-dt-edit')); }
    });
    if ($('dtCropModalClose')) { $('dtCropModalClose').addEventListener('click', closeCropModal); }
    if ($('dtCropModalCancel')) { $('dtCropModalCancel').addEventListener('click', closeCropModal); }
    if ($('dtCropModalSave')) { $('dtCropModalSave').addEventListener('click', saveCropModal); }
    if ($('dtCropModal')) {
      $('dtCropModal').addEventListener('click', function (ev) {
        if (ev.target === $('dtCropModal')) { closeCropModal(); }
      });
    }
    var chips = $('sampleCategoryChips');
    if (chips) {
      chips.addEventListener('click', function (ev) {
        var button = ev.target && ev.target.closest ? ev.target.closest('.sample-chip') : null;
        if (!button) { return; }
        Array.prototype.forEach.call(chips.querySelectorAll('.sample-chip'), function (el) {
          el.classList.toggle('on', el === button);
        });
        var view = button.getAttribute('data-sample-view') || 'samples';
        state.view = view;
        state.page = 1;
        Array.prototype.forEach.call(chips.querySelectorAll('.sample-chip'), function (el) {
          var selected = el === button;
          el.classList.toggle('on', selected);
          if (el.hasAttribute('role')) { el.setAttribute('aria-selected', selected ? 'true' : 'false'); }
        });
        if (button.hasAttribute('data-sample-status')) {
          state.filters.status = button.getAttribute('data-sample-status') || '';
          state.filters.category = '';
          if ($('sampleStatusFilter')) { $('sampleStatusFilter').value = state.filters.status; }
        } else {
          state.filters.category = view === 'samples'
            ? (button.getAttribute('data-sample-cat') || '') : '';
          state.filters.status = '';
          if ($('sampleStatusFilter')) { $('sampleStatusFilter').value = ''; }
        }
        renderCards();
      });
    }
    if ($('samplePagePrev')) {
      $('samplePagePrev').addEventListener('click', function () { goSamplePage(-1); });
    }
    if ($('samplePageNext')) {
      $('samplePageNext').addEventListener('click', function () { goSamplePage(1); });
    }
    if ($('sampleScopeFilter')) {
      $('sampleScopeFilter').addEventListener('change', function () {
        state.filters.scope = this.value; state.page = 1; renderCards();
      });
    }
    if ($('sampleStatusFilter')) {
      $('sampleStatusFilter').addEventListener('change', function () {
        state.filters.status = this.value; state.page = 1; renderCards();
      });
    }
    if ($('sampleSearch')) {
      $('sampleSearch').addEventListener('input', function () {
        state.filters.q = this.value; state.page = 1; renderCards();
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
      if ($('dtCropModal') && !$('dtCropModal').hidden) { closeCropModal(); }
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
    if ($('btnSampleSeedCapture')) { $('btnSampleSeedCapture').addEventListener('click', captureSeed); }
  }

  window.SfaSamples = {
    ensureLoaded: ensureLoaded,
    reload: load,
    reloadDigitalTwin: loadDigitalTwin,
    openDetail: openDetail
  };

  document.addEventListener('DOMContentLoaded', bind);
})();
