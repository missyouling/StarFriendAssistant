/* 星空助手安装器（Gate 19A）前端逻辑：调用 Wails 绑定（window.go.main.App.*）与事件订阅。 */
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  var STEP_COUNT = 5;
  var state = { mode: 'usb', info: null, running: false, logs: [], lastErrorKind: '', lastRun: null };

  /* ---------------------------------------------------------------- 主题（跟随系统 + 手动切换） */
  function applyTheme(theme) {
    var value = theme === 'daylight' ? 'daylight' : 'orbital';
    document.documentElement.setAttribute('data-theme', value);
  }

  function savedTheme() {
    try { return localStorage.getItem('sfa-installer-theme') || ''; } catch (e) { return ''; }
  }

  (function initTheme() {
    var saved = savedTheme();
    if (saved === 'daylight' || saved === 'orbital') {
      applyTheme(saved);
      return;
    }
    var dark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    applyTheme(dark ? 'orbital' : 'daylight');
    if (window.matchMedia) {
      try {
        window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function (ev) {
          if (!savedTheme()) { applyTheme(ev.matches ? 'orbital' : 'daylight'); }
        });
      } catch (e) { /* 旧 WebView 忽略 */ }
    }
  })();

  if ($('themeToggle')) {
    $('themeToggle').addEventListener('click', function () {
      var cur = document.documentElement.getAttribute('data-theme') === 'daylight' ? 'orbital' : 'daylight';
      applyTheme(cur);
      try { localStorage.setItem('sfa-installer-theme', cur); } catch (e) { /* ignore */ }
    });
  }

  /* ---------------------------------------------------------------- Wails 调用封装 */
  function appApi() {
    if (window.go && window.go.main && window.go.main.App) { return window.go.main.App; }
    return null;
  }

  function call(method) {
    var args = Array.prototype.slice.call(arguments, 1);
    var api = appApi();
    if (!api || typeof api[method] !== 'function') {
      return Promise.reject(new Error('安装器内核尚未就绪，请稍候重试'));
    }
    try {
      return Promise.resolve(api[method].apply(api, args));
    } catch (err) {
      return Promise.reject(err);
    }
  }

  function setHint(id, text, kind) {
    var el = $(id);
    if (!el) { return; }
    el.textContent = text || '';
    el.className = 'hint' + (kind ? ' ' + kind : '');
  }

  /* ---------------------------------------------------------------- 事件 */
  function pushLog(line) {
    var text = String(line || '');
    if (!text) { return; }
    state.logs.push(text);
    if (state.logs.length > 400) { state.logs = state.logs.slice(-400); }
    var panel = $('logPanel');
    if (panel) {
      panel.textContent = state.logs.join('\n');
      panel.scrollTop = panel.scrollHeight;
    }
  }

  function stepItem(step) {
    return document.querySelector('#stepList li[data-step="' + step + '"]');
  }

  function setStepText(step, text) {
    var li = stepItem(step);
    if (!li) { return; }
    var small = li.querySelector('small');
    if (small && text) { small.textContent = text; }
  }

  function paintProgress(p) {
    var percent = Math.max(0, Math.min(100, Number(p.percent) || 0));
    $('runPercent').textContent = percent + '%';
    $('progressBar').style.width = percent + '%';
    $('progressTrack').setAttribute('aria-valuenow', String(percent));
    var step = Math.max(1, Math.min(STEP_COUNT, Number(p.step) || 1));
    for (var i = 1; i <= STEP_COUNT; i++) {
      var li = stepItem(i);
      if (!li) { continue; }
      li.classList.remove('active', 'done', 'failed');
      if (i < step) { li.classList.add('done'); }
    }
    var cur = stepItem(step);
    if (cur) {
      var status = p.status || 'running';
      if (status === 'done') { cur.classList.add('done'); }
      else if (status === 'error') { cur.classList.add('failed'); }
      else { cur.classList.add('active'); }
      setStepText(step, p.message || '');
    }
    if (p.title) { $('runTitle').textContent = p.title; }
  }

  function markAllStepsDone() {
    for (var i = 1; i <= STEP_COUNT; i++) {
      var li = stepItem(i);
      if (!li) { continue; }
      li.classList.remove('active', 'failed');
      li.classList.add('done');
    }
  }

  function markStepFailed(step) {
    for (var i = 1; i <= STEP_COUNT; i++) {
      var li = stepItem(i);
      if (!li) { continue; }
      li.classList.remove('active');
      if (i < step) { li.classList.add('done'); } else if (i === step) { li.classList.add('failed'); }
    }
  }

  function handleDone(res) {
    state.running = false;
    var box = $('resultBox');
    box.hidden = false;
    $('runActions').hidden = false;
    if (res.manual) {
      box.className = 'result manual';
      $('resultTitle').textContent = '已转入管理员人工队列';
      $('resultMsg').textContent = '已登记 UDID 并转入管理员人工队列，请稍后在网页查看或联系管理员。\n' +
        (res.message ? '服务端说明：' + res.message : '');
      $('btnOpenDownloads').hidden = true;
      $('btnRetry').hidden = false;
      $('btnCloseApp').hidden = false;
      $('runTitle').textContent = '已转入人工队列';
      return;
    }
    $('progressBar').style.width = '100%';
    $('runPercent').textContent = '100%';
    $('progressTrack').setAttribute('aria-valuenow', '100');
    markAllStepsDone();
    box.className = 'result ok';
    $('resultTitle').textContent = '安装完成！';
    $('resultMsg').textContent = '请在手机打开『星空助手』扫描网页二维码完成绑定。' +
      (res.hap_path ? '\n安装包：' + res.hap_path : '') +
      (res.sha256 ? '\nSHA256：' + res.sha256 : '');
    $('btnOpenDownloads').hidden = false;
    $('btnResultDiagnostics').hidden = true;
    $('btnRetry').hidden = true;
    $('btnCloseApp').hidden = false;
    $('runTitle').textContent = '安装完成';
  }

  function handleError(err) {
    state.running = false;
    state.lastErrorKind = err.kind || '';
    var box = $('resultBox');
    box.className = 'result error';
    box.hidden = false;
    var title = '安装失败';
    if (err.kind === 'unauthorized') { title = '接入码无效或已过期'; }
    else if (err.kind === 'need_confirm') { title = '需要先在网页确认换绑通道'; }
    else if (err.kind === 'timeout') { title = '等待签发超时'; }
    else if (err.kind === 'checksum') { title = '安装包校验失败'; }
    else if (err.kind === 'udid') { title = '读取手机 UDID 失败'; }
    $('resultTitle').textContent = title;
    var msg = err.message || '未知错误';
    // Gate 19A-Installer-Hotfix：完整透出 hdc stdout/stderr + 鸿蒙错误码中文排查提示
    if (err.hint && msg.indexOf('排查建议') < 0) { msg += '\n排查建议：' + err.hint; }
    $('resultMsg').textContent = msg;
    $('btnOpenDownloads').hidden = true;
    $('btnResultDiagnostics').hidden = false;
    $('btnRetry').hidden = false;
    $('btnCloseApp').hidden = false;
    $('runActions').hidden = false;
    $('runTitle').textContent = title;
    var step = Number(err.step) || 0;
    if (step) { markStepFailed(step); }
  }

  function bindEvents() {
    var rt = window.runtime;
    if (!rt) { return; }
    rt.EventsOn('log', function (line) { pushLog(line); });
    rt.EventsOn('progress', function (p) { paintProgress(p || {}); });
    rt.EventsOn('done', function (res) { handleDone(res || {}); });
    rt.EventsOn('error', function (err) { handleError(err || {}); });
  }

  /* ---------------------------------------------------------------- 视图切换与重置 */
  function resetRunUi() {
    state.logs = [];
    if ($('logPanel')) { $('logPanel').textContent = ''; }
    if ($('resultBox')) { $('resultBox').hidden = true; }
    if ($('runActions')) { $('runActions').hidden = true; }
    if ($('runPercent')) { $('runPercent').textContent = '0%'; }
    if ($('progressBar')) { $('progressBar').style.width = '0%'; }
    if ($('runTitle')) { $('runTitle').textContent = '正在安装'; }
    for (var i = 1; i <= STEP_COUNT; i++) {
      var li = stepItem(i);
      if (!li) { continue; }
      li.classList.remove('active', 'done', 'failed');
      var small = li.querySelector('small');
      if (small) { small.textContent = ''; }
    }
  }

  function showRunView() {
    $('setupView').hidden = true;
    $('runView').hidden = false;
    $('bottomBar').hidden = true;
  }

  function showSetupView() {
    $('runView').hidden = true;
    $('setupView').hidden = false;
    $('bottomBar').hidden = false;
  }

  /* ---------------------------------------------------------------- 连接方式切换 */
  var segButtons = document.querySelectorAll('#setupView [data-mode]');
  Array.prototype.forEach.call(segButtons, function (btn) {
    btn.addEventListener('click', function () {
      var mode = btn.getAttribute('data-mode') === 'wifi' ? 'wifi' : 'usb';
      state.mode = mode;
      Array.prototype.forEach.call(segButtons, function (other) {
        var on = other === btn;
        other.classList.toggle('on', on);
        other.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      $('wifiField').hidden = mode !== 'wifi';
    });
  });

  function currentAddress() {
    return state.mode === 'wifi' ? String($('wifiAddr').value || '').trim() : '';
  }

  /* ---------------------------------------------------------------- 仅读取 UDID */
  function readUdidOnly() {
    var btn = $('btnReadUdid');
    if (btn) { btn.disabled = true; }
    setHint('udidHint', '正在检测手机并读取 UDID…', '');
    call('ReadUDIDOnly', state.mode, currentAddress()).then(function (res) {
      var udid = (res && res.udid) || '';
      if ($('udidValue')) { $('udidValue').textContent = udid; }
      if ($('udidBox')) { $('udidBox').hidden = !udid; }
      setHint('udidHint', udid ? '已读取到 64 位 UDID' : '未读取到 UDID', udid ? 'ok' : 'err');
    }).catch(function (err) {
      setHint('udidHint', String((err && err.message) || err || '读取失败'), 'err');
    }).then(function () {
      if (btn) { btn.disabled = false; }
    });
  }

  /* ---------------------------------------------------------------- 剪贴板 */
  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch (e) { /* ignore */ }
    document.body.removeChild(ta);
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () { fallbackCopy(text); });
    }
    fallbackCopy(text);
    return Promise.resolve();
  }

  /* ---------------------------------------------------------------- 开始安装 */
  function launchInstall(mode, address, code) {
    $('btnStart').disabled = true;
    call('StartInstall', mode, address, code).then(function () {
      state.running = true;
      showRunView();
      $('btnStart').disabled = false;
    }).catch(function (err) {
      state.running = false;
      $('btnStart').disabled = false;
      var msg = String((err && err.message) || err || '启动失败');
      if ($('runView') && !$('runView').hidden) {
        handleError({ step: 5, kind: 'install', message: msg });
        return;
      }
      if (msg.indexOf('接入码') >= 0) {
        $('codeInput').classList.add('invalid');
        $('codeInput').focus();
      }
      setHint('codeHint', msg, 'err');
    });
  }

  function startInstall() {
    if (state.running) { return; }
    var code = String($('codeInput').value || '').trim();
    if (!code) {
      $('codeInput').classList.add('invalid');
      $('codeInput').focus();
      setHint('codeHint', '请先输入网页「连接向导」生成的 10 分钟接入码', 'err');
      return;
    }
    $('codeInput').classList.remove('invalid');
    resetRunUi();
    setHint('codeHint', '', '');
    var mode = state.mode;
    var address = currentAddress();
    state.lastRun = { mode: mode, address: address, code: code };
    launchInstall(mode, address, code);
  }

  function retryInstall() {
    // Gate 19A-Installer-Hotfix：第 5 步安装失败后「重试」直接复用已校验本地 .hap，
    // 跳过重新签发与重新下载，几秒内完成「重连 hdc → 侧载安装」。
    var last = state.lastRun;
    if (state.lastErrorKind === 'install' && last && last.code) {
      resetRunUi();
      showRunView();
      launchInstall(last.mode, last.address, last.code);
      return true;
    }
    return false;
  }

  /* ---------------------------------------------------------------- 初始化与事件绑定 */
  function init() {
    bindEvents();
    if ($('btnReadUdid')) { $('btnReadUdid').addEventListener('click', readUdidOnly); }
    if ($('btnCopyUdid')) {
      $('btnCopyUdid').addEventListener('click', function () {
        copyText(($('udidValue') && $('udidValue').textContent) || '');
        setHint('udidHint', '已复制 UDID', 'ok');
      });
    }
    if ($('btnStart')) { $('btnStart').addEventListener('click', startInstall); }
    if ($('codeInput')) {
      $('codeInput').addEventListener('input', function () {
        this.classList.remove('invalid');
      });
      $('codeInput').addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') { startInstall(); }
      });
    }
    if ($('btnRetry')) {
      $('btnRetry').addEventListener('click', function () {
        state.running = false;
        if (retryInstall()) { return; }
        showSetupView();
        if (state.lastErrorKind === 'unauthorized') {
          $('codeInput').classList.add('invalid');
          $('codeInput').focus();
          $('codeInput').select();
          setHint('codeHint', '请粘贴网页「连接向导」重新生成的 10 分钟接入码', 'err');
        }
      });
    }
    if ($('btnCloseApp')) {
      $('btnCloseApp').addEventListener('click', function () {
        if (window.runtime && window.runtime.Quit) { window.runtime.Quit(); }
        else { window.close(); }
      });
    }
    if ($('btnOpenDownloads')) {
      $('btnOpenDownloads').addEventListener('click', function () {
        call('OpenDownloads').catch(function (err) {
          pushLog('打开下载目录失败：' + String((err && err.message) || err));
        });
      });
    }
    function bindCopyDiagnostics(buttonId) {
      var btn = $(buttonId);
      if (!btn) { return; }
      btn.addEventListener('click', function () {
        call('CopyDiagnostics').then(function (text) {
          return copyText(String(text || '')).then(function () {
            var old = btn.textContent;
            btn.textContent = '已复制诊断日志';
            setTimeout(function () { btn.textContent = old; }, 1800);
          });
        }).catch(function (err) {
          setHint('codeHint', '复制诊断日志失败：' + String((err && err.message) || err), 'err');
        });
      });
    }
    bindCopyDiagnostics('btnDiagnostics');
    bindCopyDiagnostics('btnResultDiagnostics');
    if ($('advToggle')) {
      $('advToggle').addEventListener('click', function () {
        $('advPanel').hidden = !$('advPanel').hidden;
      });
    }
    if ($('btnSaveBase')) {
      $('btnSaveBase').addEventListener('click', function () {
        var value = String($('apiBaseInput').value || '').trim();
        call('SetBaseURL', value).then(function () {
          setHint('baseHint', '已保存服务端地址', 'ok');
        }).catch(function (err) {
          setHint('baseHint', String((err && err.message) || err || '保存失败'), 'err');
        });
      });
    }
    call('GetInfo').then(function (info) {
      state.info = info || {};
      if ($('versionText')) { $('versionText').textContent = 'v' + (info.version || '1.0.1'); }
      if (info.helper_code) { $('codeInput').value = info.helper_code; }
      if (info.code_from_filename) {
        $('codeBadge').hidden = false;
        setHint('codeHint', '已从安装包文件名自动识别接入码（10 分钟内有效）', 'ok');
      } else {
        setHint('codeHint', '请粘贴网页「连接向导」生成的 10 分钟接入码（格式 XXXX-XXXX-XXXX）', '');
      }
      if ($('apiBaseInput')) { $('apiBaseInput').value = info.base_url || info.default_base_url || 'https://sky.mozuiapp.com'; }
      if (info.hdc_ready === false) {
        setHint('udidHint', '未找到可用的 hdc.exe，请确认工具包完整或安装 DevEco Studio 后重试', 'err');
      }
    }).catch(function (err) {
      setHint('codeHint', String((err && err.message) || err || '初始化失败'), 'err');
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
