/* Gate 14B · 聊天交流（微信 PC 风双栏实时聊天）
 *  - 左侧会话栏：搜索、头像、最后消息预览、时间与未读红点；
 *  - 右侧消息流：日期分隔、气泡左右对齐、图片灯箱、向上滚动分页加载历史；
 *  - 底部输入栏：常用表情 + 图片上传 + Ctrl+V 粘贴截图 + Enter 发送 / Shift+Enter 换行；
 *  - WebSocket /ws/chat 实时推送新消息与未读红点，断线自动重连；
 *  - 普通用户视角彻底隐藏他人邮箱；管理员可查看成员、跳转用户管理、撤回任意消息；
 *  - 外置脚本，遵守 CSP script-src 'self'；零内联脚本 / 零 onclick / 零 window.confirm。
 */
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
    var headers = {};
    if (opt.body && !(opt.body instanceof FormData)) {
      headers['Content-Type'] = 'application/json';
    }
    return fetch(path, {
      method: opt.method || 'GET',
      headers: headers,
      body: opt.body ? (opt.body instanceof FormData ? opt.body : JSON.stringify(opt.body)) : undefined,
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (b) {
        return { status: r.status, body: b || {} };
      });
    });
  }

  var root = $('chatRoot');
  if (!root) { return; }

  var meId = Number(root.getAttribute('data-me-id') || 0);
  var meAdmin = root.getAttribute('data-me-admin') === '1';
  var state = {
    rooms: [],
    room: '',
    roomInfo: null,
    messages: [],
    hasMore: false,
    loadingMore: false,
    emojis: [],
    members: [],
    membersOpen: false,
    search: '',
    ws: null,
    retryTimer: null,
    pendingImage: null,
    sending: false
  };

  /* ---------------------------------------------------------------- 工具 */
  function pad2(n) { return n < 10 ? '0' + n : '' + n; }

  function fmtTime(ts, withDate) {
    var n = Number(ts) || 0;
    if (!n) { return ''; }
    var d = new Date(n * 1000);
    if (isNaN(d.getTime())) { return ''; }
    var hm = pad2(d.getHours()) + ':' + pad2(d.getMinutes());
    if (!withDate) { return hm; }
    var now = new Date();
    var sameYear = d.getFullYear() === now.getFullYear();
    var date = (sameYear ? '' : (d.getFullYear() + '/')) + (d.getMonth() + 1) + '/' + d.getDate();
    return date + ' ' + hm;
  }

  function fmtDay(ts) {
    var n = Number(ts) || 0;
    if (!n) { return ''; }
    var d = new Date(n * 1000);
    var now = new Date();
    var y = new Date(now.getTime() - 86400000);
    if (d.toDateString() === now.toDateString()) { return '今天'; }
    if (d.toDateString() === y.toDateString()) { return '昨天'; }
    return d.getFullYear() + '年' + (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function fmtRoomTime(ts) {
    var n = Number(ts) || 0;
    if (!n) { return ''; }
    var d = new Date(n * 1000);
    var now = new Date();
    if (d.toDateString() === now.toDateString()) { return fmtTime(n, false); }
    var y = new Date(now.getTime() - 86400000);
    if (d.toDateString() === y.toDateString()) { return '昨天'; }
    return (d.getMonth() + 1) + '/' + d.getDate();
  }

  function avatarHtml(name, hue, cls) {
    var h = Number(hue) || 0;
    var initial = String(name || '?').slice(0, 1);
    return '<span class="chat-avatar ' + (cls || '') + '" style="--avatar-hue:' + h + '">' +
      esc(initial) + '</span>';
  }

  function isMobile() {
    return window.matchMedia && window.matchMedia('(max-width: 820px)').matches;
  }

  /* ---------------------------------------------------------------- 会话列表 */
  function paintRooms() {
    var host = $('chatRooms');
    if (!host) { return; }
    var kw = state.search.trim().toLowerCase();
    var rooms = state.rooms.filter(function (r) {
      // Gate 14D：已封禁用户的私聊入口自动隐藏
      if (r.peer_banned) { return false; }
      if (!kw) { return true; }
      var hay = (r.name || '') + ' ' + (r.peer_nickname || '') + ' ' + (r.peer_email || '');
      return hay.toLowerCase().indexOf(kw) >= 0;
    });
    if (!rooms.length) {
      host.innerHTML = '<p class="chat-empty">' + (state.rooms.length ? '没有匹配的会话' : '暂无会话') + '</p>';
      return;
    }
    host.innerHTML = rooms.map(function (r) {
      var on = r.room_key === state.room;
      var unread = Number(r.unread || 0);
      var preview = r.last_message || (r.kind === 'global' ? '全员交流群' :
        (r.kind === 'tree' ? '裂变层级群' : '点击开始私聊'));
      var badge = unread > 0 ? '<span class="chat-unread-dot">' + (unread > 99 ? '99+' : unread) + '</span>' : '';
      var pin = r.pinned ? '<span class="chat-pin">置顶</span>' : '';
      var nameLine = esc(r.name || '会话');
      return '<button class="chat-room' + (on ? ' on' : '') + '" type="button" role="option" ' +
        'aria-selected="' + (on ? 'true' : 'false') + '" data-room="' + esc(r.room_key) + '">' +
        avatarHtml(r.avatar_initial || r.name, r.avatar_hue) +
        '<span class="chat-room-main">' +
          '<span class="chat-room-top"><span class="chat-room-name">' + nameLine + '</span>' +
            '<span class="chat-room-time">' + esc(fmtRoomTime(r.last_at)) + '</span></span>' +
          '<span class="chat-room-bottom"><span class="chat-room-preview">' + esc(preview) + '</span>' +
            pin + badge + '</span>' +
        '</span>' +
      '</button>';
    }).join('');
  }

  function totalUnread() {
    return state.rooms.reduce(function (acc, r) {
      if (r.peer_banned) { return acc; }
      return acc + Number(r.unread || 0);
    }, 0);
  }

  function paintRailBadge() {
    var badge = $('railChatUnread');
    if (!badge) { return; }
    var n = totalUnread();
    if (n <= 0) { badge.hidden = true; badge.textContent = '0'; return; }
    badge.hidden = false;
    badge.textContent = n > 99 ? '99+' : String(n);
  }

  function loadRooms() {
    return api('/api/v1/chat/rooms').then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      state.rooms = d.rooms || [];
      state.emojis = d.emojis || [];
      paintRooms();
      paintRailBadge();
      if (d.me && $('chatMeName')) { $('chatMeName').textContent = d.me.nickname || '我'; }
      paintEmojiPanel();
    }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 会话切换 */
  function findRoom(key) {
    for (var i = 0; i < state.rooms.length; i++) {
      if (state.rooms[i].room_key === key) { return state.rooms[i]; }
    }
    return null;
  }

  function openRoom(key) {
    if (!key) { return; }
    state.room = key;
    state.roomInfo = findRoom(key);
    state.messages = [];
    state.hasMore = false;
    state.members = [];
    state.membersOpen = false;
    var empty = $('chatEmptyState');
    var conv = $('chatConv');
    if (empty) { empty.hidden = true; }
    if (conv) { conv.hidden = false; }
    var info = state.roomInfo || {};
    if ($('chatConvName')) { $('chatConvName').textContent = info.name || '会话'; }
    if ($('chatConvMeta')) {
      var meta = '';
      if (info.kind === 'global') { meta = info.member_count + ' 位成员 · 全员群'; }
      else if (info.kind === 'tree') { meta = info.member_count + ' 位成员 · 裂变群'; }
      else if (info.kind === 'dm') {
        meta = meAdmin ? ('私聊 · ' + (info.peer_nickname || '') + (info.peer_email ? ' · ' + info.peer_email : ''))
          : '私聊 · 联系管理员';
      }
      $('chatConvMeta').textContent = meta;
    }
    var peerBtn = $('chatPeerAdminBtn');
    if (peerBtn) {
      var showPeer = meAdmin && info.kind === 'dm' && info.peer_id;
      peerBtn.hidden = !showPeer;
      if (showPeer) { peerBtn.setAttribute('data-peer-id', String(info.peer_id)); }
    }
    var membersBtn = $('chatMembersBtn');
    if (membersBtn) {
      membersBtn.hidden = info.kind === 'dm';
      membersBtn.setAttribute('aria-expanded', 'false');
      membersBtn.textContent = info.kind === 'dm' ? '群成员' : ('群成员 (' + Number(info.member_count || 0) + ')');
    }
    if ($('chatMembers')) { $('chatMembers').hidden = true; }
    paintRooms();
    if ($('chatMessages')) { $('chatMessages').innerHTML = '<p class="chat-empty">正在读取消息…</p>'; }
    loadMessages(key, 0).then(function () {
      markRead();
      if (isMobile()) { document.body.classList.add('chat-conv-open'); }
    });
  }

  function closeRoomMobile() {
    document.body.classList.remove('chat-conv-open');
  }

  /* ---------------------------------------------------------------- 消息渲染 */
  function mediaUrl(msg) {
    return '/api/v1/chat/media/' + String(msg.media_key || '').split('/').map(encodeURIComponent).join('/');
  }

  /* Gate 14D：微信 PC 端消息气泡
   *  - 自己：头像最右、气泡在头像左侧；对方：头像最左、气泡在头像右侧（群聊气泡上方轻显古诗昵称）；
   *  - 时间改为居中浅灰时间条（相近 5 分钟内连续消息不重复刷时间戳）；
   *  - 每条消息不再常驻时间/撤回文字，撤回按钮仅在悬停消息行时于气泡外侧轻显。 */
  var TIME_MERGE_SECONDS = 300;

  function messageHtml(msg, prev, roomKind) {
    var out = '';
    var curDay = fmtDay(msg.created_at);
    var newDay = !prev || fmtDay(prev.created_at) !== curDay;
    if (newDay) {
      out += '<div class="chat-day-sep"><span>' + esc(curDay) + '</span></div>';
    }
    var gap = prev ? (Number(msg.created_at || 0) - Number(prev.created_at || 0)) : 0;
    if (newDay || gap > TIME_MERGE_SECONDS) {
      out += '<div class="chat-time-sep"><span>' + esc(fmtTime(msg.created_at, false)) + '</span></div>';
    }
    var self = !!msg.is_self;
    var deleted = !!msg.deleted;
    var adminTag = msg.sender_is_admin ? '<span class="chat-admin-tag">管理员</span>' : '';
    var showName = !self && roomKind !== 'dm';
    var nameHtml = showName
      ? '<div class="chat-bubble-name"><span class="chat-sender">' + esc(msg.sender_nickname || '') +
        adminTag + '</span></div>'
      : '';
    var body = '';
    if (deleted) {
      body = '<span class="chat-deleted">该消息已撤回</span>';
    } else if (msg.msg_type === 'image') {
      var url = mediaUrl(msg);
      body = '<button class="chat-img-btn" type="button" data-lightbox="' + esc(url) + '" aria-label="查看图片">' +
        '<img class="chat-img" src="' + esc(url) + '" alt="聊天图片" loading="lazy"></button>';
    } else {
      body = '<span class="chat-text">' + esc(msg.content || '').replace(/\n/g, '<br>') + '</span>';
    }
    var delBtn = (meAdmin && !deleted)
      ? '<button class="chat-del-btn" type="button" data-del-msg="' + Number(msg.id) +
        '" title="撤回消息" aria-label="撤回消息">撤回</button>'
      : '';
    var avatar = avatarHtml(msg.sender_avatar_initial || msg.sender_nickname, msg.sender_avatar_hue);
    // DOM 顺序：对方 [头像][气泡][撤回]；自己 row-reverse 下 [头像][气泡][撤回] → 头像最右、气泡居中、撤回在气泡左侧
    return out + '<div class="chat-msg' + (self ? ' self' : '') + '" data-msg-id="' + Number(msg.id) + '">' +
      avatar +
      '<div class="chat-bubble-wrap">' +
        nameHtml +
        '<div class="chat-bubble">' + body + '</div>' +
      '</div>' +
      delBtn +
    '</div>';
  }

  function paintMessages() {
    var host = $('chatMessages');
    if (!host) { return; }
    if (!state.messages.length) {
      host.innerHTML = '<p class="chat-empty">还没有消息，打个招呼吧～</p>';
      return;
    }
    var html = '';
    var roomKind = (state.roomInfo && state.roomInfo.kind) || '';
    for (var i = 0; i < state.messages.length; i++) {
      html += messageHtml(state.messages[i], i > 0 ? state.messages[i - 1] : null, roomKind);
    }
    host.innerHTML = html;
    var more = $('chatLoadMore');
    if (more) { more.hidden = !state.hasMore; }
  }

  function scrollToBottom() {
    var stream = $('chatStream');
    if (stream) { stream.scrollTop = stream.scrollHeight; }
  }

  function loadMessages(roomKey, beforeId) {
    var url = '/api/v1/chat/rooms/' + encodeURIComponent(roomKey) + '/messages?limit=30' +
      (beforeId ? ('&before_id=' + Number(beforeId)) : '');
    return api(url).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if ($('chatMessages')) {
          $('chatMessages').innerHTML = '<p class="chat-empty">' + esc(d.msg || d.detail || '读取消息失败') + '</p>';
        }
        return;
      }
      var items = d.items || [];
      if (beforeId) {
        state.messages = items.concat(state.messages);
        state.hasMore = !!d.has_more;
        paintMessages();
        // 保持当前阅读位置
        var stream = $('chatStream');
        if (stream) { stream.scrollTop = 40; }
      } else {
        state.messages = items;
        state.hasMore = !!d.has_more;
        paintMessages();
        scrollToBottom();
      }
    }).catch(function () {});
  }

  function loadMore() {
    if (state.loadingMore || !state.hasMore || !state.messages.length) { return; }
    state.loadingMore = true;
    var firstId = state.messages[0].id;
    loadMessages(state.room, firstId).then(function () { state.loadingMore = false; });
  }

  function appendMessage(msg) {
    if (!msg || String(msg.room_key) !== state.room) { return; }
    for (var i = 0; i < state.messages.length; i++) {
      if (Number(state.messages[i].id) === Number(msg.id)) { return; }
    }
    state.messages.push(msg);
    paintMessages();
    scrollToBottom();
  }

  function replaceMessage(msg) {
    if (!msg) { return; }
    if (String(msg.room_key) !== state.room) { return; }
    for (var i = 0; i < state.messages.length; i++) {
      if (Number(state.messages[i].id) === Number(msg.id)) {
        state.messages[i] = msg;
        paintMessages();
        return;
      }
    }
  }

  function markRead() {
    if (!state.room || !state.messages.length) { return; }
    var lastId = state.messages[state.messages.length - 1].id;
    var info = findRoom(state.room);
    if (info && Number(info.unread || 0) === 0) { return; }
    api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/read', {
      method: 'POST', body: { last_id: Number(lastId) }
    }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      if (info) { info.unread = 0; }
      paintRooms();
      paintRailBadge();
    }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 发送 */
  function setComposerHint(text, kind) {
    var el = $('chatComposerHint');
    if (!el) { return; }
    el.textContent = text;
    el.className = 'hint chat-composer-hint' + (kind ? ' ' + kind : '');
  }

  function resetComposerHint() {
    // Gate 14D：去掉常驻冗余提示文字，仅在发送/上传出错或进度时显示状态
    setComposerHint('');
  }

  function sendText() {
    var input = $('chatInput');
    if (!input || state.sending || !state.room) { return; }
    var text = input.value.trim();
    if (!text) { return; }
    state.sending = true;
    api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/messages', {
      method: 'POST', body: { msg_type: 'text', content: text }
    }).then(function (r) {
      state.sending = false;
      var d = r.body || {};
      if (!d.ok) {
        setComposerHint(d.msg || d.detail || '发送失败', 'err');
        return;
      }
      input.value = '';
      autoGrow();
      resetComposerHint();
      appendMessage(d.message);
    }).catch(function () {
      state.sending = false;
      setComposerHint('网络异常，发送未完成', 'err');
    });
  }

  function sendImageFile(file) {
    if (!file || !state.room) { return; }
    if (file.size > 5 * 1024 * 1024) {
      setComposerHint('图片不能超过 5MB', 'err');
      return;
    }
    setComposerHint('正在上传图片…');
    var form = new FormData();
    form.append('file', file, file.name || 'paste.png');
    api('/api/v1/chat/upload', { method: 'POST', body: form }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        setComposerHint('上传失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err');
        return;
      }
      return api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/messages', {
        method: 'POST',
        body: { msg_type: 'image', content: '', media_key: d.media_key,
                media_storage: d.media_storage, media_mime: d.media_mime }
      }).then(function (r2) {
        var d2 = r2.body || {};
        if (!d2.ok) {
          setComposerHint('发送失败：' + (d2.msg || d2.detail || ('HTTP ' + r2.status)), 'err');
          return;
        }
        resetComposerHint();
        appendMessage(d2.message);
      });
    }).catch(function () {
      setComposerHint('网络异常，图片未发送', 'err');
    });
  }

  /* ---------------------------------------------------------------- 表情面板 */
  function paintEmojiPanel() {
    var host = $('chatEmojiPanel');
    if (!host) { return; }
    var list = state.emojis.length ? state.emojis :
      ['😀', '😄', '😁', '😂', '😊', '😍', '😎', '🤔', '😭', '😡', '👍', '👏', '🙏', '🎉', '🌻', '🌙', '⭐', '❤️'];
    host.innerHTML = list.map(function (e) {
      return '<button class="chat-emoji" type="button" data-emoji="' + esc(e) + '">' + esc(e) + '</button>';
    }).join('');
  }

  function toggleEmoji(force) {
    var panel = $('chatEmojiPanel');
    if (!panel) { return; }
    var open = typeof force === 'boolean' ? force : panel.hidden;
    panel.hidden = !open;
    if ($('btnChatEmoji')) { $('btnChatEmoji').classList.toggle('on', open); }
  }

  function insertEmoji(emoji) {
    var input = $('chatInput');
    if (!input) { return; }
    input.value = (input.value || '') + emoji;
    input.focus();
    autoGrow();
  }

  /* ---------------------------------------------------------------- 群成员 */
  function paintMembers() {
    var host = $('chatMembersList');
    if (!host) { return; }
    if (!state.members.length) {
      host.innerHTML = '<p class="chat-empty">暂无成员信息</p>';
      return;
    }
    host.innerHTML = state.members.map(function (m) {
      var tags = '';
      if (m.is_admin) { tags += '<span class="chat-admin-tag">管理员</span>'; }
      if (m.banned) { tags += '<span class="chat-banned-tag">已封禁</span>'; }
      var clickable = meAdmin && !m.is_admin;
      return '<button class="chat-member' + (clickable ? ' clickable' : '') + '" type="button"' +
        (clickable ? (' data-member-id="' + Number(m.user_id) + '" data-member-name="' + esc(m.nickname) + '"') : '') +
        (clickable ? '' : ' disabled') + '>' +
        avatarHtml(m.avatar_initial || m.nickname, m.avatar_hue) +
        '<span class="chat-member-name">' + esc(m.nickname) + '</span>' + tags +
        '</button>';
    }).join('');
  }

  function toggleMembers() {
    var panel = $('chatMembers');
    if (!panel || !state.room) { return; }
    var open = !state.membersOpen;
    state.membersOpen = open;
    panel.hidden = !open;
    if ($('chatMembersBtn')) {
      $('chatMembersBtn').setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    if (open) {
      api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/members').then(function (r) {
        var d = r.body || {};
        if (!d.ok) { return; }
        state.members = d.members || [];
        if ($('chatMembersCount')) { $('chatMembersCount').textContent = state.members.length + ' 人'; }
        paintMembers();
      }).catch(function () {});
    }
  }

  /* ---------------------------------------------------------------- 灯箱 */
  function openLightbox(url) {
    var box = $('chatLightbox');
    var img = $('chatLightboxImg');
    if (!box || !img) { return; }
    img.src = url;
    box.hidden = false;
  }

  function closeLightbox() {
    var box = $('chatLightbox');
    if (box) { box.hidden = true; }
    if ($('chatLightboxImg')) { $('chatLightboxImg').src = ''; }
  }

  /* ---------------------------------------------------------------- WebSocket */
  function connectWs() {
    if (state.ws) { return; }
    var proto = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
    try {
      state.ws = new WebSocket(proto + window.location.host + '/ws/chat');
    } catch (e) {
      state.ws = null;
      scheduleReconnect();
      return;
    }
    state.ws.onmessage = function (ev) {
      var data = null;
      try { data = JSON.parse(ev.data); } catch (e) { data = null; }
      if (!data) { return; }
      if (data.type === 'message') {
        var msg = data.message || {};
        if (String(msg.room_key) === state.room) {
          appendMessage(msg);
          markRead();
        }
        loadRooms();
      } else if (data.type === 'message_deleted') {
        replaceMessage(data.message);
        loadRooms();
      } else if (data.type === 'unread') {
        loadRooms();
      } else if (data.type === 'kicked') {
        window.location.href = '/app/status';
      }
    };
    state.ws.onclose = function () {
      state.ws = null;
      scheduleReconnect();
    };
    state.ws.onerror = function () {
      if (state.ws) { try { state.ws.close(); } catch (e) { /* ignore */ } }
    };
  }

  function scheduleReconnect() {
    if (state.retryTimer) { return; }
    state.retryTimer = window.setTimeout(function () {
      state.retryTimer = null;
      connectWs();
    }, 3000);
  }

  /* ---------------------------------------------------------------- 输入框 */
  function autoGrow() {
    var input = $('chatInput');
    if (!input) { return; }
    input.style.height = 'auto';
    input.style.height = Math.min(180, Math.max(104, input.scrollHeight)) + 'px';
  }

  /* ---------------------------------------------------------------- 事件绑定 */
  function bind() {
    var roomsHost = $('chatRooms');
    if (roomsHost) {
      roomsHost.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-room]') : null;
        if (btn) { openRoom(btn.getAttribute('data-room')); }
      });
    }
    var search = $('chatSearch');
    if (search) {
      search.addEventListener('input', function () {
        state.search = search.value || '';
        paintRooms();
      });
    }
    var stream = $('chatStream');
    if (stream) {
      stream.addEventListener('scroll', function () {
        if (stream.scrollTop <= 24) { loadMore(); }
      });
      stream.addEventListener('click', function (ev) {
        var t = ev.target;
        if (!t || !t.closest) { return; }
        var lbBtn = t.closest('[data-lightbox]');
        if (lbBtn) { openLightbox(lbBtn.getAttribute('data-lightbox')); return; }
        var delBtn = t.closest('[data-del-msg]');
        var del = delBtn ? delBtn.getAttribute('data-del-msg') : '';
        if (del) {
          var doDelete = function () {
            api('/api/v1/chat/messages/' + encodeURIComponent(del), { method: 'DELETE' }).then(function (r) {
              var d = r.body || {};
              if (d.ok) { replaceMessage(d.message); loadRooms(); }
            }).catch(function () {});
          };
          if (window.SfaConfirm) {
            window.SfaConfirm.open({
              title: '撤回消息',
              message: '确认撤回这条消息？撤回后所有成员将看到「该消息已撤回」。',
              okText: '确认撤回', danger: true, onConfirm: doDelete
            });
          } else {
            doDelete();
          }
        }
      });
    }
    if ($('btnChatLoadMore')) { $('btnChatLoadMore').addEventListener('click', loadMore); }
    if ($('chatBackBtn')) { $('chatBackBtn').addEventListener('click', closeRoomMobile); }
    if ($('chatMembersBtn')) { $('chatMembersBtn').addEventListener('click', toggleMembers); }
    if ($('chatPeerAdminBtn')) {
      $('chatPeerAdminBtn').addEventListener('click', function () {
        var peerId = $('chatPeerAdminBtn').getAttribute('data-peer-id');
        if (peerId) { window.location.href = '/app/users#users-' + encodeURIComponent(peerId); }
      });
    }
    var membersList = $('chatMembersList');
    if (membersList) {
      membersList.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-member-id]') : null;
        if (!btn) { return; }
        var mid = btn.getAttribute('data-member-id');
        if (mid) { window.location.href = '/app/users#users-' + encodeURIComponent(mid); }
      });
    }
    var input = $('chatInput');
    if (input) {
      input.addEventListener('input', autoGrow);
      input.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' && !ev.shiftKey) {
          ev.preventDefault();
          sendText();
        }
      });
      input.addEventListener('paste', function (ev) {
        var items = (ev.clipboardData && ev.clipboardData.items) || [];
        for (var i = 0; i < items.length; i++) {
          var item = items[i];
          if (item.type && item.type.indexOf('image/') === 0) {
            var file = item.getAsFile();
            if (file) {
              ev.preventDefault();
              sendImageFile(file);
              return;
            }
          }
        }
      });
    }
    if ($('btnChatSend')) { $('btnChatSend').addEventListener('click', sendText); }
    if ($('btnChatEmoji')) {
      $('btnChatEmoji').addEventListener('click', function () { toggleEmoji(); });
    }
    if ($('btnChatImage')) {
      $('btnChatImage').addEventListener('click', function () { if ($('chatImageInput')) { $('chatImageInput').click(); } });
    }
    if ($('chatImageInput')) {
      $('chatImageInput').addEventListener('change', function () {
        var inp = $('chatImageInput');
        var file = inp.files && inp.files[0];
        if (file) { sendImageFile(file); }
        inp.value = '';
      });
    }
    var emojiPanel = $('chatEmojiPanel');
    if (emojiPanel) {
      emojiPanel.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-emoji]') : null;
        if (btn) { insertEmoji(btn.getAttribute('data-emoji')); }
      });
    }
    if ($('chatLightbox')) {
      $('chatLightbox').addEventListener('click', function (ev) {
        if (ev.target === $('chatLightbox') || ev.target === $('chatLightboxClose')) { closeLightbox(); }
      });
    }
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        if ($('chatLightbox') && !$('chatLightbox').hidden) { closeLightbox(); return; }
        if ($('chatEmojiPanel') && !$('chatEmojiPanel').hidden) { toggleEmoji(false); }
      }
    });
  }

  /* ---------------------------------------------------------------- 启动 */
  bind();
  paintEmojiPanel();
  loadRooms().then(function () {
    connectWs();
    // Gate 14C：支持 /app/chat?dm=<user_id> 直接打开与该用户的私聊会话（用户管理 ⋯ 菜单 / 详情抽屉「聊天」）
    var dmId = '';
    try {
      dmId = String(new URLSearchParams(window.location.search || '').get('dm') || '').trim();
    } catch (e) { dmId = ''; }
    var dmKey = dmId ? ('dm:' + dmId) : '';
    var hash = String(window.location.hash || '').replace('#', '');
    if (dmKey && findRoom(dmKey)) {
      openRoom(dmKey);
    } else if (hash && hash.indexOf('room=') === 0) {
      var wanted = decodeURIComponent(hash.slice(5));
      if (findRoom(wanted)) { openRoom(wanted); }
    } else if (!isMobile() && state.rooms.length) {
      // 桌面端默认打开第一个会话（普通用户=联系管理员；管理员=星空交流总群）
      openRoom(state.rooms[0].room_key);
    }
  });
})();
