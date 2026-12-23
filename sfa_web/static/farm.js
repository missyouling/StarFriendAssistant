/* 自动种植控制台：对接 main 分支真实配置与动作。
 * Gate 8B / 8C：
 *   - 页面不再承载「最近日志」（日志统一在「运行日志」页查看）；
 *   - 开始按钮默认关闭态，只有隧道在线时才允许手动开启（离线禁用并轻提示）；
 *   - 12 项参数与 App 端经 SSE + LWW 双向实时同步；
 *   - 顶部控制卡只保留单行动态条：轮询 /api/v1/metrics 绑定 current_action 与
 *     task.status / task.running，彻底修复一直卡在「正在读取服务端状态…」的问题。
 */
(function () {
  'use strict';

  var MODULE = 'farm';
  var revision = 0;
  var clientId = (function () {
    try {
      if (window.crypto && window.crypto.getRandomValues) {
        var buf = new Uint8Array(8);
        window.crypto.getRandomValues(buf);
        var hex = '';
        for (var i = 0; i < buf.length; i++) {
          hex += ('0' + buf[i].toString(16)).slice(-2);
        }
        return 'web-' + hex;
      }
    } catch (e) { /* 隐私模式降级 */ }
    return 'web-' + Date.now().toString(36) + '-' + Math.floor(Math.random() * 1e9).toString(36);
  })();
  var crops = [];
  var cropMinutes = {};
  var customLabel = '自定义作物';
  var sse = null;
  var running = false;
  var tunnelOnline = false;
  var tunnelKnown = false;
  var lastMetrics = null;
  var toastUntil = 0;
  var TASK_STATUS = {
    idle: '未运行', starting: '启动中', running: '运行中',
    stopping: '停止中', stopped: '已停止', failed: '已失败'
  };

  function $(id) { return document.getElementById(id); }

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

  function toast(text, kind) {
    var el = $('live');
    if (!el) { return; }
    el.textContent = text;
    el.className = 'live farm-status-bar' + (kind ? ' ' + kind : '');
    // 短暂展示操作反馈，4 秒后由实时轮询接管动态条
    toastUntil = Date.now() + 4000;
  }

  /* ---------------------------------------------------------------- 作物下拉 */
  function fillCrops(list, custom) {
    crops = list || [];
    customLabel = custom || '自定义作物';
    var sel = $('f-crop');
    sel.innerHTML = '<option value="">请选择作物</option>';
    crops.forEach(function (c) {
      var o = document.createElement('option');
      o.value = c.name;
      o.textContent = c.name + '（' + c.minutes + ' 分钟）';
      o.dataset.minutes = c.minutes;
      sel.appendChild(o);
    });
    var co = document.createElement('option');
    co.value = customLabel;
    co.textContent = customLabel;
    sel.appendChild(co);
  }

  function minutesFor(name) {
    if (!name) { return 0; }
    if (cropMinutes && Object.prototype.hasOwnProperty.call(cropMinutes, name)) {
      return parseInt(cropMinutes[name], 10) || 0;
    }
    for (var i = 0; i < crops.length; i++) {
      if (crops[i].name === name) { return parseInt(crops[i].minutes, 10) || 0; }
    }
    if (name === customLabel) { return 60; }
    return 0;
  }

  /* Gate 11B：自定义作物名称输入框的可编辑性。
   * 对齐 origin/main：只有选中「自定义作物」时才允许填写新品种名称；但 Web 端旧逻辑在
   * fillForm / 初次加载时把输入框永久置灰（disabled），用户误以为输入框坏了。
   * 现在改为：输入框始终可编辑（选中「自定义作物」或正在输入时都保持可编辑），
   * 仅以 placeholder 与提示文案引导「先输入名称再采集播种图标」的顺序。 */
  function syncCustomInput() {
    var el = $('f-custom');
    if (!el) { return; }
    el.disabled = false;
    el.removeAttribute('disabled');
  }

  function onCropChange() {
    var sel = $('f-crop');
    var opt = sel.options[sel.selectedIndex];
    if (!opt || !opt.value) { return; }
    // 切换循环作物自动加载默认成熟分钟（消费后端 crop_minutes，绝不留 0）
    var def = minutesFor(opt.value);
    if (def > 0) {
      $('f-minutes').value = def;
    }
    var isCustom = opt.value === customLabel;
    syncCustomInput();
    if (isCustom && $('f-custom')) { $('f-custom').focus(); }
    save();
  }

  /* ---------------------------------------------------------------- 表单读写 */
  function fillForm(v) {
    $('f-crop').value = v.crop || '';
    var minutes = parseInt(v.minutes, 10) || 0;
    if (minutes <= 0 && v.crop) {
      minutes = minutesFor(v.crop);
    }
    $('f-minutes').value = minutes > 0 ? minutes : '';
    $('f-interval').value = v.click_interval_ms || 600;
    $('f-scroll').value = v.seedbar_scroll_speed || 600;
    $('f-order-scroll').value = v.order_scroll_speed || 500;
    $('f-order-interval').value = v.order_interval_ms || 600;
    $('o-order-auto').checked = v.order_auto_submit !== false;
    if ($('f-custom')) { $('f-custom').value = v.custom_name || ''; }
    syncCustomInput();
    $('o-device-batch').checked = v.device_batch !== false;
    $('o-auto-open').checked = v.auto_open !== false;
    $('o-auto-recover').checked = v.auto_recover !== false;
    $('o-close-star').checked = !!v.close_star_after_planting;
    $('o-slow-mode').checked = !!v.slow_mode;
    if ($('o-grid-beta')) { $('o-grid-beta').checked = v.grid_model_beta !== false; }
    if ($('o-cloud-vlm')) { $('o-cloud-vlm').checked = v.cloud_vlm_assist !== false; }
    applyVlmGate(vlmReady);
    setRunning(!!v.running);
    $('seed-state').textContent = v.crop ? (v.crop === customLabel ? (v.custom_name || customLabel) : v.crop) : '请选择作物';
  }

  function readForm() {
    return {
      crop: $('f-crop').value || '',
      minutes: num('f-minutes', 0),
      click_interval_ms: num('f-interval', 600),
      seedbar_scroll_speed: num('f-scroll', 600),
      order_scroll_speed: num('f-order-scroll', 500),
      order_interval_ms: num('f-order-interval', 600),
      order_auto_submit: $('o-order-auto').checked,
      device_batch: $('o-device-batch').checked,
      auto_open: $('o-auto-open').checked,
      auto_recover: $('o-auto-recover').checked,
      close_star_after_planting: $('o-close-star').checked,
      slow_mode: $('o-slow-mode').checked,
      grid_model_beta: !!($('o-grid-beta') && $('o-grid-beta').checked),
      cloud_vlm_assist: !!($('o-cloud-vlm') && $('o-cloud-vlm').checked)
    };
  }

  function num(id, fallback) {
    var v = parseInt($(id).value, 10);
    return isNaN(v) ? fallback : v;
  }

  /* ---------------------------------------------------------------- 开关、门控与实时动态条 */
  function applyGate() {
    var btn = $('btn-toggle');
    if (!btn) { return; }
    // 运行中始终可停止；未运行时必须隧道在线才允许开启
    var canClick = running || tunnelOnline;
    btn.disabled = !canClick;
    btn.title = canClick ? '' : '隧道离线，请先在「服务状态」页确认在线';
  }

  function setRunning(value, fromPoll) {
    running = !!value;
    var btn = $('btn-toggle');
    if (btn) {
      btn.textContent = running ? '停止种植' : '开始种植';
      btn.className = 'btn start' + (running ? ' running' : '');
      btn.dataset.running = running ? '1' : '0';
    }
    paintTaskBadge(fromPoll ? lastMetrics : null);
    applyGate();
    if (!fromPoll) { paintLive(lastMetrics); }
  }

  /* Gate 12A：「等待时关闭星空」反向条件显隐 —— 打开开关隐藏提醒条，关闭（取消勾选）时才显示 */
  function paintCloseStarHint() {
    var hint = $('close-star-lock-hint');
    var box = $('o-close-star');
    if (!hint || !box) { return; }
    hint.hidden = !!box.checked;
  }

  /* Gate 12A：云端视觉模型辅助定位按配置联动 —— 管理员未配置时置灰禁用并提示 */
  var vlmReady = false;
  function applyVlmGate(ready) {
    vlmReady = !!ready;
    var row = $('cloud-vlm-row');
    var box = $('o-cloud-vlm');
    var hint = $('cloud-vlm-hint');
    if (hint) { hint.hidden = vlmReady; }
    if (box) {
      box.disabled = !vlmReady;
      if (!vlmReady) { box.checked = false; }
    }
    if (row) {
      row.classList.toggle('disabled', !vlmReady);
      row.setAttribute('data-vlm-disabled', vlmReady ? '0' : '1');
    }
  }

  /* Gate 10G：运行状态徽标与倒计时状态保持一致 —— 期望运行但隧道离线/等待恢复时显示「等待恢复」，
     不再出现「未运行」却同时在倒计时唤醒的矛盾。 */
  function paintTaskBadge(metrics) {
    var badge = $('task-badge');
    if (!badge) { return; }
    var d = metrics || lastMetrics || {};
    var waiting = !!d.resume_waiting;
    var waking = !!(d.wake_at && Number(d.wake_at) > 0 && (running || d.desired_running));
    if (waiting) {
      badge.textContent = '等待隧道恢复';
      badge.className = 'badge waiting';
    } else if (running) {
      badge.textContent = waking ? '运行中 · 等待唤醒' : '运行中';
      badge.className = 'badge online';
    } else if (d.desired_running) {
      badge.textContent = '等待恢复';
      badge.className = 'badge waiting';
    } else {
      badge.textContent = '未运行';
      badge.className = 'badge waiting';
    }
  }

  /* Gate 12B：订单状态胶囊 —— 仅在运行中且有真实订单数据（含「订单总数」）时展示精简胶囊，
     无数据时隐藏，不再出现空态占位胶囊。 */
  function paintOrderState(metrics) {
    var badge = $('order-state');
    if (!badge) { return; }
    var d = metrics || lastMetrics || {};
    var task = d.task || {};
    var raw = String(task.order_state || '');
    var isRunning = running || task.running === true || task.status === 'running';
    if (!isRunning || raw.indexOf('订单总数') < 0) {
      badge.hidden = true;
      badge.textContent = '';
      return;
    }
    var compact = raw.split(' · ').slice(0, 2).join(' · ');
    badge.hidden = false;
    badge.textContent = compact;
    badge.className = 'badge online';
  }

  /* Gate 10A：按绝对时间戳 wake_at 每秒刷新顶部状态条倒计时 */
  var lastLiveText = '';
  function renderLiveCountdown() {
    var el = $('live');
    if (!el || Date.now() < toastUntil) { return; }
    if (!lastLiveText) { return; }
    var wakeAt = lastMetrics ? Number(lastMetrics.wake_at) || 0 : 0;
    var fmt = window.SfaTaskCountdown && window.SfaTaskCountdown.formatMessage;
    el.textContent = fmt ? fmt(lastLiveText, wakeAt) : lastLiveText;
  }

  /** 单行动态条：实时展示隧门控 / current_action / task.status（toast 期间让位）。 */
  function paintLive(metrics) {
    var el = $('live');
    if (!el || Date.now() < toastUntil) { return; }
    if (!tunnelKnown) {
      el.textContent = '正在读取服务端状态…';
      el.className = 'live farm-status-bar';
      return;
    }
    var d = metrics || lastMetrics || {};
    var task = d.task || {};
    var isRunning = running || task.running === true || task.status === 'running';
    // Gate 11A：消除矛盾红字 —— 运行中/等待唤醒且隧道在线时绝不显示「隧道离线」；
    // 仅当隧道真正离线时才按真实状态提示（运行中断联 → 柔和橙色自动续种提示）。
    if (!tunnelOnline) {
      if (isRunning || d.desired_running) {
        el.textContent = '隧道暂时离线，恢复后将自动续种';
        el.className = 'live farm-status-bar warn';
      } else {
        el.textContent = '隧道离线：请先在「服务状态」页确认在线，在线后才能开启自动种植';
        el.className = 'live farm-status-bar err';
      }
      paintTaskBadge(d);
      return;
    }
    var action = d.current_action || '空闲';
    var statusText = TASK_STATUS[task.status] || task.status || (isRunning ? '运行中' : '未运行');
    var text = (action && action !== '空闲')
      ? action
      : ('当前无执行操作 · 任务' + (isRunning ? '运行中' : statusText));
    // Gate 10B：期望运行但隧道离线/等待恢复 → 明确提示自动续种（停止按钮仍可真正取消）
    if (d.resume_waiting) {
      text = '等待隧道恢复后自动续种…（点击「停止种植」可取消自动续种）';
      lastLiveText = text;
      el.textContent = text;
      el.className = 'live farm-status-bar warn';
      paintTaskBadge(d);
      return;
    }
    lastLiveText = text;
    el.textContent = text;
    el.className = 'live farm-status-bar';
    renderLiveCountdown();
  }

  function pollStatus() {
    api('/api/v1/metrics').then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      var d = r.body;
      lastMetrics = d;
      tunnelOnline = !!d.tunnel_online;
      tunnelKnown = true;
      if (d.task && typeof d.task.running === 'boolean') {
        setRunning(d.task.running, true);
      }
      paintTaskBadge(d);
      paintOrderState(d);
      applyGate();
      paintLive(d);
    }).catch(function () { /* 网络抖动保持上一次状态 */ });
  }

  /* ---------------------------------------------------------------- 保存 */
  var saveTimer = null;
  function save(immediate) {
    if (saveTimer) { clearTimeout(saveTimer); }
    var run = function () {
      api('/api/v1/config/' + MODULE, {
        method: 'PUT',
        body: { value: readForm(), expected_revision: revision, source: 'web', client_id: clientId }
      }).then(function (r) {
        if (r.status === 409) {
          // 兼容旧后端：旧版返回 409 时自动刷新为服务端最新值
          toast('已被其它端更新，已同步最新设置', 'warn');
          loadConfig();
          return;
        }
        if (!r.body || !r.body.ok) { toast('保存失败', 'err'); return; }
        revision = r.body.config.revision;
        toast('已自动保存', 'ok');
      }).catch(function () { toast('网络异常，配置未保存', 'err'); });
    };
    if (immediate) { run(); } else { saveTimer = setTimeout(run, 400); }
  }

  /* ---------------------------------------------------------------- 加载 */
  function loadSchema() {
    return api('/api/v1/farm/schema').then(function (r) {
      if (r.body && r.body.ok) { fillCrops(r.body.crops, r.body.custom); }
    });
  }

  function loadConfig() {
    return api('/api/v1/config/' + MODULE).then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      revision = r.body.config.revision;
      if (r.body.crop_minutes && typeof r.body.crop_minutes === 'object') {
        cropMinutes = r.body.crop_minutes;
      }
      if (Array.isArray(r.body.crops) && r.body.crops.length > 0 && crops.length === 0) {
        fillCrops(r.body.crops, customLabel);
      }
      fillForm(r.body.config.value || {});
    });
  }

  /* ---------------------------------------------------------------- 动作 */
  function toggleRun() {
    if (!running) {
      // Gate 16C：空作物防呆 —— 未选择循环作物前先前端拦截，不发起启动请求
      var form = readForm();
      var chosen = String(form.crop || '').trim();
      var customName = String(form.custom_name || '').trim();
      if (!customName && (!chosen || chosen === customLabel)) {
        toast('请先选择循环作物后再启动', 'err');
        if ($('f-crop')) { $('f-crop').focus(); }
        return;
      }
    }
    if (!running && !tunnelOnline) {
      toast('请先在「服务状态」页确认隧道在线，在线后才能开始种植', 'err');
      applyGate();
      return;
    }
    var wasRunning = running;
    var action = wasRunning ? 'stop' : 'start';
    var submit = function () {
      api('/api/v1/task/' + action, { method: 'POST', body: {} }).then(function (r) {
        if (r.body && r.body.ok) {
          setRunning(!wasRunning, true);
          toast(wasRunning ? '已请求停止种植' : '已请求开始种植', 'ok');
          pollStatus();
        } else {
          toast((r.body && (r.body.msg || r.body.error)) || '操作失败', 'err');
        }
      }).catch(function () { toast('网络异常，操作未提交', 'err'); });
    };
    // Gate 11A：停止种植为危险操作，必须二次确认（提醒将关闭自动续种）
    if (wasRunning && window.SfaConfirm) {
      window.SfaConfirm.open({
        title: '停止种植',
        message: '停止后将立即结束当前任务并关闭自动续种（隧道恢复也不会自动重新开始），确认停止吗？',
        okText: '确认停止',
        danger: true,
        onConfirm: submit
      });
      return;
    }
    submit();
  }

  function captureSeed() {
    if (!window.SfaCalibrate) {
      toast('校准模块未加载，请刷新页面', 'err');
      return;
    }
    // Gate 11B：对齐 origin/main 的「先输入名称再采集」顺序 —— 自定义作物必须已有名称
    var crop = $('f-crop') ? $('f-crop').value : '';
    var customName = $('f-custom') ? $('f-custom').value.trim() : '';
    if (crop === customLabel && !customName) {
      toast('请先输入自定义作物名称，再采集播种图标', 'err');
      if ($('f-custom')) { $('f-custom').focus(); }
      return;
    }
    toast('正在截取手机作物栏…');
    window.SfaCalibrate.seed();
  }

  /* ---------------------------------------------------------------- SSE（Gate 7B 统一事件总线） */
  function activeElementIsInput() {
    var el = document.activeElement;
    if (!el) { return false; }
    var tag = (el.tagName || '').toUpperCase();
    return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA';
  }

  function openStream() {
    if (sse) { sse.close(); }
    sse = new EventSource('/api/v1/events/stream');
    sse.onmessage = function (ev) {
      try {
        var d = JSON.parse(ev.data);
        if (!d || d.type !== 'config' || d.module !== MODULE) { return; }
        // 防回声：自己发出的变更不重复回填
        if (d.origin_client_id && d.origin_client_id === clientId) {
          if (d.revision && d.revision > revision) { revision = d.revision; }
          return;
        }
        if (d.revision && d.revision > revision) {
          revision = d.revision;
          // 正在聚焦输入框时跳过回填，避免打断输入；仅提示
          if (!activeElementIsInput()) {
            fillForm(d.value || {});
          }
          toast(d.source === 'app' ? '已同步手机端最新设置' : '已同步网页端最新设置', 'ok');
        }
      } catch (e) { /* 心跳帧 */ }
    };
  }

  /* ---------------------------------------------------------------- 初始化 */
  document.addEventListener('DOMContentLoaded', function () {
    $('f-crop').addEventListener('change', onCropChange);
    // Gate 14G：自定义作物名称已迁至「识别与定位管理」，此处仅保留种植参数输入
    ['f-minutes', 'f-interval', 'f-scroll', 'f-order-scroll', 'f-order-interval'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () { save(); });
      el.addEventListener('blur', function () { save(); });
    });
    // Gate 11B：在自定义名称框直接输入新品种名时，自动把循环作物切到「自定义作物」
    if ($('f-custom')) {
      $('f-custom').addEventListener('input', function () {
        var name = this.value.trim();
        var sel = $('f-crop');
        if (!sel) { return; }
        if (name && sel.value !== customLabel) {
          sel.value = customLabel;
          if (!$('f-minutes').value) { $('f-minutes').value = 60; }
        }
        if ($('seed-state')) {
          $('seed-state').textContent = name || (sel.value === customLabel ? customLabel : '请选择作物');
        }
      });
    }
    syncCustomInput();
    ['o-device-batch', 'o-auto-open', 'o-auto-recover', 'o-close-star',
     'o-slow-mode', 'o-order-auto', 'o-grid-beta', 'o-cloud-vlm'].forEach(function (id) {
      var el = $(id);
      if (!el) { return; }
      el.addEventListener('change', function () {
        // Gate 12A：被禁用的云端视觉开关不触发保存
        if (el.disabled) { return; }
        save();
        if (id === 'o-close-star') { paintCloseStarHint(); }
      });
    });
    paintCloseStarHint();
    applyVlmGate(false);

    $('btn-toggle').addEventListener('click', toggleRun);
    if ($('btn-capture')) { $('btn-capture').addEventListener('click', captureSeed); }
    $('btn-view-seed').addEventListener('click', function () {
      if (window.SfaCalibrate) { window.SfaCalibrate.previews(); }
    });

    applyGate();
    paintLive(null);
    pollStatus();
    setInterval(function () {
      if (!document.hidden) { pollStatus(); }
    }, 3000);
    setInterval(function () {
      if (!document.hidden) { renderLiveCountdown(); }
    }, 1000);
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) { pollStatus(); }
    });

    api('/api/v1/meta').then(function (r) {
      if (!r.body || !r.body.ok) { return; }
      applyVlmGate(!!r.body.cloud_vlm_ready);
    }).catch(function () {});
    loadSchema().then(function () {
      loadConfig().then(function () {
        openStream();
        paintCloseStarHint();
        if (window.SfaCalibrate) { window.SfaCalibrate.refreshSeedStatus(); }
      });
    });
  });
})();
