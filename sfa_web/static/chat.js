/* Gate 14B/14D/14E · 聊天交流（微信 PC 风双栏实时聊天）
 *  - 左侧会话栏：搜索、扁平卡通 SVG 头像、最后消息预览、时间、未读红点与 [有人@我] 提醒；
 *  - 右侧消息流：日期分隔、气泡左右对齐、图片灯箱、引用块定位高亮、向上滚动分页加载历史；
 *  - 右侧滑出群成员栏（240px，含搜索成员，隐藏滚动条，自动排除已封禁成员）+ 页内个人信息卡片；
 *  - 底部输入栏：表情 + 图片上传 + Ctrl+V 粘贴截图 + @群成员候选浮层 + 引用预览条 + Enter 发送；
 *  - 向上翻历史（距底部 > 80px）时新消息不强行拉底，右下角浮现「↓ N 条新消息」胶囊；
 *  - WebSocket /ws/chat 实时推送新消息与未读红点，断线自动重连；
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
  var NEW_MSG_THRESHOLD = 80;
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
    membersQuery: '',
    search: '',
    ws: null,
    retryTimer: null,
    pendingImage: null,
    sending: false,
    replyTo: null,
    pendingNew: 0,
    mentionState: { open: false, start: 0, query: '', index: 0, items: [] },
    card: null,
    cardLoading: false,
    // Gate 14I：禁言状态 / 图片上传限制 / 禁言弹窗
    muted: null,
    muteTimer: null,
    imageMaxBytes: 5 * 1024 * 1024,
    allowedImageTypes: ['image/jpeg', 'image/png', 'image/webp', 'image/gif'],
    muteTarget: { id: 0, nick: '', duration: '10m' }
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

  function fmtDuration(seconds) {
    var s = Math.max(0, Math.floor(Number(seconds) || 0));
    var days = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    var sec = s % 60;
    if (days > 0) { return days + ' 天 ' + pad2(h) + ':' + pad2(m) + ':' + pad2(sec); }
    return pad2(h) + ':' + pad2(m) + ':' + pad2(sec);
  }

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) { return n.toFixed(0) + ' B'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB'; }
    if (n < 1024 * 1024 * 1024) { return (n / 1024 / 1024).toFixed(2) + ' MB'; }
    return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  }

  /* 扁平卡通 SVG 头像：/api/v1/avatar/<seed>.svg（本地确定性，零外部 CDN） */
  function avatarSeed(seed, fallbackName) {
    var s = String(seed || '').trim();
    if (/^[A-Za-z0-9_-]{1,64}$/.test(s)) { return s; }
    var code = 0;
    var text = String(fallbackName || 'guest');
    for (var i = 0; i < text.length; i++) { code = (code * 31 + text.charCodeAt(i)) % 999999; }
    return 'guest-' + code;
  }

  function avatarImg(seed, name, cls) {
    var s = avatarSeed(seed, name);
    return '<img class="chat-avatar chat-avatar-img ' + (cls || '') + '" src="/api/v1/avatar/' +
      encodeURIComponent(s) + '.svg" alt="">';
  }

  function isMobile() {
    return window.matchMedia && window.matchMedia('(max-width: 820px)').matches;
  }

  /* ---------------------------------------------------------------- 会话列表 */
  // Gate 15A：双端统一排序 —— 群聊置顶区在前（保持服务端固定顺序），私聊/花友在线优先、离线靠后，
  // 同组按最近消息时间倒序（presence 事件到达后调用 loadRooms 实时重排）。
  function sortRooms(list) {
    var groups = [];
    var dms = [];
    for (var i = 0; i < list.length; i++) {
      var item = list[i];
      if (item && item.kind === 'dm') { dms.push(item); } else { groups.push(item); }
    }
    dms.sort(function (a, b) {
      var ao = (a.online || a.is_online) ? 0 : 1;
      var bo = (b.online || b.is_online) ? 0 : 1;
      if (ao !== bo) { return ao - bo; }
      return Number(b.last_at || 0) - Number(a.last_at || 0);
    });
    return groups.concat(dms);
  }

  function roomDotHtml(r) {
    var online = !!(r.online || r.is_online);
    if (r.kind === 'dm') {
      return '<span class="chat-room-dot ' + (online ? 'on' : 'off') + '" aria-label="' +
        (online ? '在线' : '离线') + '"></span>';
    }
    // 群聊：有成员在线时显示绿点，全员离线不显示
    if (Number(r.online_count || 0) > 0 || online) {
      return '<span class="chat-room-dot on" aria-label="有成员在线"></span>';
    }
    return '';
  }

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
    rooms = sortRooms(rooms);
    host.innerHTML = rooms.map(function (r) {
      var on = r.room_key === state.room;
      var unread = Number(r.unread || 0);
      var preview = r.last_message || (r.kind === 'global' ? '全员交流群' :
        (r.kind === 'tree' ? '裂变层级群' : '点击开始私聊'));
      var badge = unread > 0 ? '<span class="chat-unread-dot">' + (unread > 99 ? '99+' : unread) + '</span>' : '';
      var mentionTag = (r.has_mention && unread > 0)
        ? '<span class="chat-mention-tag">[有人@我]</span>' : '';
      var pin = r.pinned ? '<span class="chat-pin">置顶</span>' : '';
      var nameLine = esc(r.name || '会话');
      return '<button class="chat-room' + (on ? ' on' : '') + (r.kind === 'dm' && !(r.online || r.is_online) ? ' offline' : '') +
        '" type="button" role="option" ' +
        'aria-selected="' + (on ? 'true' : 'false') + '" data-room="' + esc(r.room_key) + '">' +
        '<span class="chat-room-avatar-wrap">' + avatarImg(r.avatar_seed, r.name || r.avatar_initial) +
          roomDotHtml(r) + '</span>' +
        '<span class="chat-room-main">' +
          '<span class="chat-room-top"><span class="chat-room-name">' + nameLine + '</span>' +
            '<span class="chat-room-time">' + esc(fmtRoomTime(r.last_at)) + '</span></span>' +
          '<span class="chat-room-bottom"><span class="chat-room-preview">' + esc(preview) + '</span>' +
            mentionTag + pin + badge + '</span>' +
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

  function paintMeAvatar() {
    var host = $('chatMeAvatar');
    if (!host) { return; }
    var seed = host.getAttribute('data-seed') || '';
    host.innerHTML = avatarImg(seed, host.textContent || '我');
  }

  function loadRooms() {
    return api('/api/v1/chat/rooms').then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      state.rooms = d.rooms || [];
      state.emojis = d.emojis || [];
      if (d.image_max_bytes) { state.imageMaxBytes = Number(d.image_max_bytes) || state.imageMaxBytes; }
      paintRooms();
      paintRailBadge();
      if (d.me) {
        if ($('chatMeName')) { $('chatMeName').textContent = d.me.nickname || '我'; }
        if ($('chatMeAvatar') && d.me.avatar_seed) {
          $('chatMeAvatar').setAttribute('data-seed', d.me.avatar_seed);
          paintMeAvatar();
        }
        // Gate 14I：同步禁言状态（首屏即展示提示条并禁用输入区）
        if (d.me.mute !== undefined) { applyMute(d.me.mute); }
      }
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

  function isGroupRoom() {
    var kind = (state.roomInfo && state.roomInfo.kind) || '';
    return kind === 'global' || kind === 'tree';
  }

  function openRoom(key) {
    if (!key) { return; }
    state.room = key;
    state.roomInfo = findRoom(key);
    state.messages = [];
    state.hasMore = false;
    state.members = [];
    state.membersQuery = '';
    state.pendingNew = 0;
    clearReply();
    closeMentionPop();
    closeMemberCard();
    setMembersOpen(false, true);
    hideNewPill();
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
    // Gate 16A：仅管理员在群聊（总群 / 裂变小群）可见「清空消息」入口
    var clearBtn = $('chatClearBtn');
    if (clearBtn) {
      clearBtn.hidden = !(meAdmin && (info.kind === 'global' || info.kind === 'tree'));
    }
    paintRooms();
    if ($('chatMessages')) { $('chatMessages').innerHTML = '<p class="chat-empty">正在读取消息…</p>'; }
    if (info.kind === 'global' || info.kind === 'tree') { loadMembers(); }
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

  /* Gate 14D/14E：微信 PC 端消息气泡
   *  - 自己：头像最右、气泡在头像左侧；对方：头像最左、气泡在头像右侧（群聊气泡上方轻显古诗昵称）；
   *  - 时间居中浅灰时间条（相近 5 分钟内连续消息不重复刷时间戳）；
   *  - 悬停消息行显示「引用 / 撤回」操作；引用块内嵌气泡顶部并可点击定位原消息。 */
  var TIME_MERGE_SECONDS = 300;

  function highlightMentions(escaped) {
    return String(escaped || '').replace(/@([\u4e00-\u9fffA-Za-z0-9_]{2,12})/g,
      '<span class="chat-at">@$1</span>');
  }

  function quoteHtml(msg) {
    var q = msg && msg.reply;
    if (!q) { return ''; }
    var deleted = !!q.deleted;
    var summary = deleted ? '原消息已撤回'
      : (q.msg_type === 'image' ? '[图片]' : String(q.summary || ''));
    return '<button class="chat-quote' + (deleted ? ' chat-quote-deleted' : '') +
      '" type="button" data-quote-target="' + Number(q.id) + '"' +
      (deleted ? ' disabled' : '') + '>' +
      '<span class="chat-quote-name">' + esc(q.sender_nickname || '') + '</span>' +
      '<span class="chat-quote-text">' + esc(summary) + '</span>' +
      '</button>';
  }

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
    // Gate 16B：总群智能助手「星空小助手」消息带轻量「助手」徽章，且头像 / 昵称不触发成员名片
    var botTag = msg.sender_is_bot ? '<span class="chat-bot-tag">助手</span>' : '';
    var showName = !self && roomKind !== 'dm';
    var cardAttrs = ' data-card-user="' + Number(msg.sender_id) + '"';
    var nameHtml = showName
      ? (msg.sender_is_bot
        ? '<div class="chat-bubble-name"><span class="chat-sender chat-sender-bot">' +
          esc(msg.sender_nickname || '星空小助手') + botTag + '</span></div>'
        : '<div class="chat-bubble-name"><button class="chat-sender" type="button"' + cardAttrs +
          ' title="查看成员名片">' + esc(msg.sender_nickname || '') + adminTag + '</button></div>')
      : '';
    var quote = deleted ? '' : quoteHtml(msg);
    var body = '';
    if (deleted) {
      return '';
    } else if (msg.msg_type === 'image') {
      var url = mediaUrl(msg);
      body = '<button class="chat-img-btn" type="button" data-lightbox="' + esc(url) + '" aria-label="查看图片">' +
        '<img class="chat-img" src="' + esc(url) + '" alt="聊天图片" loading="lazy"></button>';
    } else {
      body = '<span class="chat-text">' + highlightMentions(esc(msg.content || '')).replace(/\n/g, '<br>') + '</span>';
    }
    var quoteBtn = deleted ? ''
      : '<button class="chat-reply-btn" type="button" data-reply-msg="' + Number(msg.id) +
        '" title="引用回复" aria-label="引用回复">引用</button>';
    var delBtn = (meAdmin && !deleted)
      ? '<button class="chat-del-btn" type="button" data-del-msg="' + Number(msg.id) +
        '" title="撤回消息" aria-label="撤回消息">撤回</button>'
      : '';
    var avatar = msg.sender_is_bot
      ? '<span class="chat-avatar-btn chat-avatar-bot" aria-hidden="false">' +
        avatarImg(msg.sender_avatar_seed, msg.sender_nickname) + '</span>'
      : '<button class="chat-avatar-btn" type="button"' + cardAttrs +
        ' title="查看成员名片" aria-label="查看成员名片">' +
        avatarImg(msg.sender_avatar_seed, msg.sender_nickname) + '</button>';
    // DOM 顺序：对方 [头像][气泡][操作]；自己 row-reverse 下 [头像][气泡][操作] → 头像最右、气泡居中、操作在气泡左侧
    return out + '<div class="chat-msg' + (self ? ' self' : '') + '" data-msg-id="' + Number(msg.id) + '">' +
      avatar +
      '<div class="chat-bubble-wrap">' +
        nameHtml +
        '<div class="chat-bubble">' + quote + body + '</div>' +
      '</div>' +
      quoteBtn + delBtn +
    '</div>';
  }

  /** Gate 17A：从当前消息列表彻底移除一条已撤回消息，并把引用它的气泡改为安全态。 */
  function removeMessage(msgId) {
    var id = Number(msgId) || 0;
    if (!id) { return; }
    var before = state.messages.length;
    state.messages = state.messages.filter(function (m) { return Number(m.id) !== id; });
    state.messages.forEach(function (m) {
      if (m.reply && Number(m.reply.id) === id) {
        m.reply = { id: id, sender_nickname: m.reply.sender_nickname || '',
          summary: '原消息已撤回', deleted: true, msg_type: 'text' };
      }
    });
    if (state.messages.length !== before) {
      hideNewPillIfAny();
      paintMessages();
    }
  }

  function hideNewPillIfAny() {
    // 撤回后消息数变化，右下角新消息胶囊同步归零，避免误导
    if (typeof hideNewPill === 'function') { hideNewPill(); }
  }

  var botNoticeTimer = null;
  /** Gate 17A：助手超频临时提示条（不落库，4 秒后自动消失）。 */
  function showBotNotice(text) {
    var bar = $('chatNoticeBar');
    if (!bar) { return; }
    bar.textContent = String(text || '');
    if (!bar.textContent) { bar.hidden = true; return; }
    bar.hidden = false;
    clearTimeout(botNoticeTimer);
    botNoticeTimer = setTimeout(function () { bar.hidden = true; }, 4000);
  }

  function paintMessages() {
    var host = $('chatMessages');
    if (!host) { return; }
    // Gate 17A：撤回消息彻底无痕 —— 已撤回记录不参与渲染（服务端历史接口也已过滤）
    var visible = state.messages.filter(function (m) { return !m.deleted; });
    if (!visible.length) {
      host.innerHTML = '<p class="chat-empty">还没有消息，打个招呼吧～</p>';
      return;
    }
    var html = '';
    var roomKind = (state.roomInfo && state.roomInfo.kind) || '';
    for (var i = 0; i < visible.length; i++) {
      html += messageHtml(visible[i], i > 0 ? visible[i - 1] : null, roomKind);
    }
    host.innerHTML = html;
    var more = $('chatLoadMore');
    if (more) { more.hidden = !state.hasMore; }
  }

  function isNearBottom() {
    var stream = $('chatStream');
    if (!stream) { return true; }
    return stream.scrollHeight - stream.scrollTop - stream.clientHeight <= NEW_MSG_THRESHOLD;
  }

  function scrollToBottom(smooth) {
    var stream = $('chatStream');
    if (!stream) { return; }
    if (smooth && stream.scrollTo) {
      stream.scrollTo({ top: stream.scrollHeight, behavior: 'smooth' });
    } else {
      stream.scrollTop = stream.scrollHeight;
    }
    hideNewPill();
  }

  function hideNewPill() {
    var pill = $('chatNewMsgPill');
    if (pill) { pill.hidden = true; }
    state.pendingNew = 0;
  }

  function showNewPill(count) {
    var pill = $('chatNewMsgPill');
    if (!pill) { return; }
    pill.textContent = '↓ ' + count + ' 条新消息';
    pill.hidden = false;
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
        scrollToBottom(false);
      }
    }).catch(function () {});
  }

  function loadMore() {
    if (state.loadingMore || !state.hasMore || !state.messages.length) { return; }
    state.loadingMore = true;
    var firstId = state.messages[0].id;
    loadMessages(state.room, firstId).then(function () { state.loadingMore = false; });
  }

  function appendMessage(msg, opts) {
    opts = opts || {};
    if (!msg || String(msg.room_key) !== state.room) { return; }
    for (var i = 0; i < state.messages.length; i++) {
      if (Number(state.messages[i].id) === Number(msg.id)) { return; }
    }
    var stream = $('chatStream');
    var near = isNearBottom();
    var prevTop = stream ? stream.scrollTop : 0;
    state.messages.push(msg);
    paintMessages();
    if (msg.is_self || near || opts.forceBottom) {
      scrollToBottom(false);
      markRead();
    } else {
      if (stream) { stream.scrollTop = prevTop; }
      state.pendingNew += 1;
      showNewPill(state.pendingNew);
    }
  }

  function replaceMessage(msg) {
    if (!msg) { return; }
    if (String(msg.room_key) !== state.room) { return; }
    var stream = $('chatStream');
    var prevTop = stream ? stream.scrollTop : 0;
    var changed = false;
    for (var i = 0; i < state.messages.length; i++) {
      if (Number(state.messages[i].id) === Number(msg.id)) {
        state.messages[i] = msg;
        changed = true;
      }
    }
    if (!changed) { return; }
    // 引用了被撤回消息的其他消息同步进入「原消息已撤回」安全态
    if (msg.deleted) {
      for (var j = 0; j < state.messages.length; j++) {
        var item = state.messages[j];
        if (item.reply && Number(item.reply.id) === Number(msg.id)) {
          item.reply = { id: Number(msg.id), sender_id: 0, sender_nickname: '',
            sender_avatar_seed: '', summary: '原消息已撤回', deleted: true, is_self: false };
        }
      }
    }
    paintMessages();
    if (stream) { stream.scrollTop = prevTop; }
  }

  function markRead() {
    if (!state.room || !state.messages.length) { return; }
    var lastId = state.messages[state.messages.length - 1].id;
    var info = findRoom(state.room);
    if (info && Number(info.unread || 0) === 0 && !info.has_mention) { return; }
    api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/read', {
      method: 'POST', body: { last_id: Number(lastId) }
    }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      if (info) { info.unread = 0; info.has_mention = false; }
      paintRooms();
      paintRailBadge();
    }).catch(function () {});
  }

  /* ---------------------------------------------------------------- 引用回复 */
  function replyPreview(msg) {
    if (!msg) { return ''; }
    var summary = msg.msg_type === 'image' ? '[图片]'
      : String(msg.content || '').replace(/\n/g, ' ').slice(0, 48);
    return '回复 ' + (msg.sender_nickname || '') + '：' + (summary || '[图片]');
  }

  function setReply(msg) {
    if (!msg || msg.deleted) { return; }
    state.replyTo = msg;
    var bar = $('chatReplyBar');
    var text = $('chatReplyText');
    if (text) { text.textContent = replyPreview(msg); }
    if (bar) { bar.hidden = false; }
    var input = $('chatInput');
    if (input) { input.focus(); }
  }

  function clearReply() {
    state.replyTo = null;
    var bar = $('chatReplyBar');
    if (bar) { bar.hidden = true; }
  }

  function scrollToMessage(msgId) {
    var host = $('chatMessages');
    if (!host) { return; }
    var target = host.querySelector('.chat-msg[data-msg-id="' + Number(msgId) + '"]');
    if (!target) { return; }
    try {
      target.scrollIntoView({ block: 'center', behavior: 'smooth' });
    } catch (e) { target.scrollIntoView(); }
    target.classList.remove('chat-msg-flash');
    // 触发重排以便重复点击也能重新播放高亮
    void target.offsetWidth;
    target.classList.add('chat-msg-flash');
    window.setTimeout(function () { target.classList.remove('chat-msg-flash'); }, 1500);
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

  function textMentions(text) {
    // 由正文解析被 @ 的当前群成员（后端仍做房间成员校验）
    var ids = [];
    var body = String(text || '');
    for (var i = 0; i < state.members.length; i++) {
      var m = state.members[i];
      if (!m || m.banned || Number(m.user_id) <= 0 || Number(m.user_id) === meId) { continue; }
      if (m.nickname && body.indexOf('@' + m.nickname) >= 0 && ids.indexOf(Number(m.user_id)) < 0) {
        ids.push(Number(m.user_id));
      }
    }
    return ids;
  }

  function sendText() {
    var input = $('chatInput');
    if (!input || state.sending || !state.room) { return; }
    var text = input.value.trim();
    if (!text) { return; }
    state.sending = true;
    var payload = {
      msg_type: 'text', content: text,
      reply_to: state.replyTo ? Number(state.replyTo.id) : 0,
      mentions: textMentions(text)
    };
    api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/messages', {
      method: 'POST', body: payload
    }).then(function (r) {
      state.sending = false;
      var d = r.body || {};
      if (!d.ok) {
        if (d.code === 'muted') { applyMute(d.mute || { muted: true }); }
        setComposerHint(d.msg || d.detail || '发送失败', 'err');
        return;
      }
      input.value = '';
      autoGrow();
      resetComposerHint();
      clearReply();
      closeMentionPop();
      appendMessage(d.message, { forceBottom: true });
    }).catch(function () {
      state.sending = false;
      setComposerHint('网络异常，发送未完成', 'err');
    });
  }

  function sendImageFile(file) {
    if (!file || !state.room) { return; }
    // Gate 14I：前端先校验格式与大小，超限或非图片立即拦截，不发无效请求
    var type = String(file.type || '').toLowerCase();
    if (state.allowedImageTypes.indexOf(type) < 0) {
      setComposerHint('仅支持 JPG / PNG / WEBP / GIF 图片文件', 'err');
      return;
    }
    if (Number(file.size || 0) > Number(state.imageMaxBytes || 5 * 1024 * 1024)) {
      var mb = Math.max(1, Math.round(Number(state.imageMaxBytes || 5 * 1024 * 1024) / (1024 * 1024)));
      setComposerHint('图片不能超过 ' + mb + 'MB', 'err');
      return;
    }
    setComposerHint('正在上传图片…');
    var form = new FormData();
    form.append('file', file, file.name || 'paste.png');
    api('/api/v1/chat/upload', { method: 'POST', body: form }).then(function (r) {
      var d = r.body || {};
      if (!d.ok) {
        if (d.code === 'muted') { applyMute(d.mute || { muted: true }); }
        setComposerHint(d.msg || d.detail || ('上传失败（HTTP ' + r.status + '）'), 'err');
        return;
      }
      return api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/messages', {
        method: 'POST',
        body: { msg_type: 'image', content: '', media_key: d.media_key,
                media_storage: d.media_storage, media_mime: d.media_mime,
                reply_to: state.replyTo ? Number(state.replyTo.id) : 0 }
      }).then(function (r2) {
        var d2 = r2.body || {};
        if (!d2.ok) {
          setComposerHint('发送失败：' + (d2.msg || d2.detail || ('HTTP ' + r2.status)), 'err');
          return;
        }
        resetComposerHint();
        clearReply();
        appendMessage(d2.message, { forceBottom: true });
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
    if (open) { closeMentionPop(); }
    if ($('btnChatEmoji')) { $('btnChatEmoji').classList.toggle('on', open); }
  }

  function insertEmoji(emoji) {
    var input = $('chatInput');
    if (!input) { return; }
    input.value = (input.value || '') + emoji;
    input.focus();
    autoGrow();
    // Gate 14H：选中表情后自动收起表情面板
    toggleEmoji(false);
  }

  /* ---------------------------------------------------------------- @群成员候选浮层 */
  function closeMentionPop() {
    var pop = $('chatMentionPop');
    if (pop) { pop.hidden = true; }
    state.mentionState.open = false;
    state.mentionState.items = [];
    state.mentionState.index = 0;
  }

  function paintMentionPop() {
    var pop = $('chatMentionPop');
    if (!pop) { return; }
    var st = state.mentionState;
    if (!st.open || !st.items.length) {
      pop.hidden = true;
      pop.innerHTML = '';
      return;
    }
    pop.innerHTML = st.items.map(function (m, idx) {
      return '<button class="chat-mention-item' + (idx === st.index ? ' on' : '') +
        '" type="button" role="option" data-mention-id="' + Number(m.user_id) +
        '" data-mention-name="' + esc(m.nickname || '') + '" aria-selected="' +
        (idx === st.index ? 'true' : 'false') + '">' +
        avatarImg(m.avatar_seed, m.nickname) +
        '<span class="chat-mention-name">' + esc(m.nickname || '') + '</span>' +
        (m.is_bot ? '<span class="chat-bot-tag">助手</span>' : (m.is_admin ? '<span class="chat-admin-tag">管理员</span>' : '')) +
        '</button>';
    }).join('');
    pop.hidden = false;
  }

  function updateMentionPop() {
    var input = $('chatInput');
    var pop = $('chatMentionPop');
    if (!input || !pop) { return; }
    if (!isGroupRoom()) { closeMentionPop(); return; }
    var pos = typeof input.selectionStart === 'number' ? input.selectionStart : input.value.length;
    var before = String(input.value || '').slice(0, pos);
    var m = /@([^\s@]{0,16})$/.exec(before);
    if (!m) { closeMentionPop(); return; }
    var query = m[1] || '';
    var start = pos - query.length - 1;
    var kw = query.toLowerCase();
    var items = state.members.filter(function (mem) {
      if (!mem || mem.banned) { return false; }
      if (!kw) { return true; }
      return String(mem.nickname || '').toLowerCase().indexOf(kw) >= 0;
    }).slice(0, 8);
    if (!items.length) { closeMentionPop(); return; }
    var st = state.mentionState;
    st.open = true;
    st.start = start;
    st.query = query;
    st.items = items;
    if (st.index >= items.length) { st.index = 0; }
    paintMentionPop();
  }

  function insertMention(member) {
    if (!member) { return; }
    var input = $('chatInput');
    if (!input) { return; }
    var value = String(input.value || '');
    var pos = typeof input.selectionStart === 'number' ? input.selectionStart : value.length;
    var st = state.mentionState;
    var start = st.open ? st.start : value.lastIndexOf('@', Math.max(0, pos - 1));
    if (start < 0 || start > pos) { start = pos; }
    var token = '@' + (member.nickname || '') + ' ';
    input.value = value.slice(0, start) + token + value.slice(pos);
    var caret = start + token.length;
    try { input.setSelectionRange(caret, caret); } catch (e) { /* 忽略 */ }
    closeMentionPop();
    input.focus();
    autoGrow();
  }

  /* ---------------------------------------------------------------- 群成员栏（右侧滑出） + 名片 */
  function setMembersOpen(open, silent) {
    var panel = $('chatMembers');
    state.membersOpen = !!open;
    if ($('chatMembersBtn')) {
      $('chatMembersBtn').setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    if (!panel) { return; }
    if (open) {
      panel.hidden = false;
      window.requestAnimationFrame(function () { panel.classList.add('open'); });
    } else {
      panel.classList.remove('open');
      if (silent) {
        panel.hidden = true;
      } else {
        window.setTimeout(function () {
          if (!state.membersOpen) { panel.hidden = true; }
        }, 220);
      }
    }
  }

  function loadMembers() {
    if (!state.room) { return Promise.resolve(); }
    return api('/api/v1/chat/rooms/' + encodeURIComponent(state.room) + '/members').then(function (r) {
      var d = r.body || {};
      if (!d.ok) { return; }
      // Gate 15A：在线优先、离线靠后（在线组内管理员优先，其余按 user_id 稳定）
      state.members = (d.members || []).slice().sort(function (a, b) {
        var ab = (a && a.is_bot) ? 0 : 1;
        var bb = (b && b.is_bot) ? 0 : 1;
        if (ab !== bb) { return ab - bb; }
        var ao = (a && (a.online || a.is_online)) ? 0 : 1;
        var bo = (b && (b.online || b.is_online)) ? 0 : 1;
        if (ao !== bo) { return ao - bo; }
        var aa = (a && a.is_admin) ? 0 : 1;
        var ba = (b && b.is_admin) ? 0 : 1;
        if (aa !== ba) { return aa - ba; }
        return Number((a && a.user_id) || 0) - Number((b && b.user_id) || 0);
      });
      if ($('chatMembersCount')) { $('chatMembersCount').textContent = state.members.length + ' 人'; }
      paintMembers();
    }).catch(function () {});
  }

  function paintMembers() {
    var host = $('chatMembersList');
    if (!host) { return; }
    var kw = String(state.membersQuery || '').trim().toLowerCase();
    var list = state.members.filter(function (m) {
      if (!m || m.banned) { return false; }
      if (!kw) { return true; }
      return String(m.nickname || '').toLowerCase().indexOf(kw) >= 0;
    });
    if (!state.members.length) {
      host.innerHTML = '<p class="chat-empty">暂无成员信息</p>';
      return;
    }
    if (!list.length) {
      host.innerHTML = '<p class="chat-empty">没有匹配的成员</p>';
      return;
    }
    host.innerHTML = list.map(function (m) {
      var tags = '';
      if (m.is_bot) { tags += '<span class="chat-bot-tag">助手</span>'; }
      else if (m.is_admin) { tags += '<span class="chat-admin-tag">管理员</span>'; }
      var online = !!(m.online || m.is_online);
      var botAttr = m.is_bot ? ' data-bot="1"' : (' data-card-user="' + Number(m.user_id) + '"');
      var title = m.is_bot ? '星空小助手' : '查看成员名片';
      return '<button class="chat-member' + (online ? '' : ' offline') + (m.is_bot ? ' chat-member-bot' : '') +
        '" type="button" role="listitem"' + botAttr + ' title="' + title + '">' +
        avatarImg(m.avatar_seed, m.nickname) +
        '<span class="chat-member-name">' + esc(m.nickname) + '</span>' + tags +
        '<span class="chat-member-dot ' + (online ? 'on' : 'off') + '" aria-label="' +
          (online ? '在线' : '离线') + '"></span>' +
        '</button>';
    }).join('');
  }

  function toggleMembers() {
    if (!state.room || (state.roomInfo && state.roomInfo.kind === 'dm')) { return; }
    var open = !state.membersOpen;
    setMembersOpen(open, false);
    if (open) {
      loadMembers();
      var input = $('chatMembersSearch');
      if (input) { input.value = ''; state.membersQuery = ''; }
    }
  }

  /* ---------------------------------------------------------------- 页内个人信息卡片 */
  function closeMemberCard() {
    var card = $('chatMemberCard');
    var mask = $('chatMemberCardMask');
    if (card) { card.hidden = true; }
    if (mask) { mask.hidden = true; }
    state.card = null;
    state.cardLoading = false;
  }

  function cardBadges(c) {
    var parts = [];
    parts.push('<span class="badge ' + (c.is_admin ? 'gold' : '') + '">' + esc(c.role_label || '') + '</span>');
    // Gate 16C：在线/离线徽章与聊天页绿点共用 /ws/chat 实时在线态（所有视角一致）
    if (c.online) {
      parts.push('<span class="badge online"><span class="dot"></span>在线</span>');
    } else {
      parts.push('<span class="badge">离线</span>');
    }
    // Gate 14G：普通用户视角卡片不展示客户端渠道等管理员信息
    if (!c.viewer_is_admin) { return parts.join(''); }
    parts.push('<span class="badge client-badge ' + esc(c.client_kind || 'none') + '">' +
      esc(c.client_label || '未绑定') + '</span>');
    return parts.join('');
  }

  function memberCardHtml(c) {
    if (!c) { return '<p class="hint">正在读取名片…</p>'; }
    var html = '';
    html += '<div class="chat-card-head">' +
      '<span class="chat-card-avatar">' + avatarImg(c.avatar_seed, c.nickname) + '</span>' +
      '<div class="chat-card-ident"><b class="chat-card-name">' + esc(c.nickname || '未命名') + '</b>' +
      '<div class="chat-card-sub">' + cardBadges(c) + '</div></div></div>';
    html += '<div class="chat-card-meta">' +
      '<div><span>加入天数</span><b>' + Number(c.joined_days || 1) + ' 天</b></div>' +
    '</div>';
    if (c.viewer_is_admin) {
      html += '<div class="chat-card-meta">' +
        '<div class="wide"><span>邮箱</span><b>' + esc(c.email || '—') + '</b></div>' +
        '<div><span>本次在线</span><b>' + esc(fmtDuration(c.session_seconds)) + '</b></div>' +
        '<div><span>累计在线</span><b>' + esc(fmtDuration(c.total_seconds)) + '</b></div>' +
        '<div><span>累计流量</span><b>' + esc(fmtBytes(c.total_down_bytes)) + '</b></div>' +
        '<div><span>封禁状态</span><b>' + (c.banned ? '封禁中' : '正常') + '</b></div>' +
        '<div><span>隧道状态</span><b>' + (c.tunnel_online ? '在线' : '离线') + '</b></div>' +
        // Gate 14I：禁言状态（管理员视角）
        '<div><span>禁言状态</span><b>' + (c.muted
          ? ('已禁言' + (c.mute && c.mute.permanent ? '（永久）' : ''))
          : '正常') + '</b></div>' +
      '</div>';
      if (c.muted && c.mute_text) {
        html += '<p class="chat-card-mute-note">' + esc(c.mute_text) + '</p>';
      }
      var tagHtml = '';
      (c.tags || []).forEach(function (t) {
        var cls = t.level === 'danger' ? 'danger' : 'gold';
        tagHtml += '<span class="badge tag-pill ' + cls + '">' + esc(t.label || t.key || '') + '</span>';
      });
      (c.ai_tags || []).forEach(function (label) {
        tagHtml += '<span class="badge tag-pill ai">AI · ' + esc(label) + '</span>';
      });
      // Gate 17A：仅在确有异常标签时才渲染整行，无标签时整行隐藏（不留空信息）
      if (tagHtml) {
        html += '<div class="chat-card-tags"><span class="chat-card-label">异常状态标签</span>' +
          tagHtml + '</div>';
      }
    }
    html += '<div class="chat-card-actions">';
    if (c.can_mention) {
      html += '<button class="btn primary-solid sm" type="button" data-card-mention="' +
        Number(c.user_id) + '" data-card-nick="' + esc(c.nickname || '') + '">@TA</button>';
    }
    if (c.can_dm) {
      html += '<button class="btn ghost sm" type="button" data-card-dm="' + Number(c.user_id) + '">发私聊</button>';
    }
    // Gate 14I：管理员红色操作按钮由「封禁」改为「禁言」（已禁言时显示「解除禁言」）
    if (c.can_mute) {
      if (c.muted) {
        html += '<button class="btn primary-solid sm" type="button" data-card-unmute="' +
          Number(c.user_id) + '" data-card-nick="' + esc(c.nickname || '') + '">解除禁言</button>';
      } else if (!c.banned) {
        html += '<button class="btn danger sm" type="button" data-card-mute="' +
          Number(c.user_id) + '" data-card-nick="' + esc(c.nickname || '') + '">禁言</button>';
      }
    }
    html += '</div>';
    return html;
  }

  /** Gate 14G：名片默认居中于聊天主窗口（#chatMain），并在窗口尺寸变化时跟随。 */
  function positionMemberCard() {
    var card = $('chatMemberCard');
    if (!card || card.hidden) { return; }
    var main = $('chatMain');
    var rect = main && main.getBoundingClientRect ? main.getBoundingClientRect() : null;
    if (!rect || rect.width <= 0 || rect.height <= 0) {
      card.style.left = '50%';
      card.style.top = '50%';
      return;
    }
    card.style.left = Math.round(rect.left + rect.width / 2) + 'px';
    card.style.top = Math.round(rect.top + rect.height / 2) + 'px';
  }

  function paintMemberCard() {
    var body = $('chatMemberCardBody');
    if (body) { body.innerHTML = memberCardHtml(state.card); }
  }

  function openMemberCard(userId) {
    var id = Number(userId) || 0;
    if (!id) { return; }
    var card = $('chatMemberCard');
    var mask = $('chatMemberCardMask');
    if (!card || !mask) { return; }
    state.card = null;
    state.cardLoading = true;
    if ($('chatMemberCardBody')) {
      $('chatMemberCardBody').innerHTML = '<p class="hint">正在读取成员名片…</p>';
    }
    card.hidden = false;
    mask.hidden = false;
    positionMemberCard();
    var url = '/api/v1/chat/member-card/' + encodeURIComponent(id);
    if (state.room) { url += '?room=' + encodeURIComponent(state.room); }
    api(url).then(function (r) {
      if (!state.cardLoading) { return; }
      var d = r.body || {};
      if (!d.ok) {
        if ($('chatMemberCardBody')) {
          $('chatMemberCardBody').innerHTML = '<p class="hint">' +
            esc(d.msg || d.detail || '读取成员信息失败') + '</p>';
        }
        return;
      }
      state.cardLoading = false;
      state.card = d.card || null;
      paintMemberCard();
    }).catch(function () {
      state.cardLoading = false;
      if ($('chatMemberCardBody')) {
        $('chatMemberCardBody').innerHTML = '<p class="hint">网络异常，名片未读取</p>';
      }
    });
  }

  function handleCardAction(ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    var mentionBtn = t.closest('[data-card-mention]');
    if (mentionBtn) {
      var mid = Number(mentionBtn.getAttribute('data-card-mention') || 0);
      var nick = mentionBtn.getAttribute('data-card-nick') || '';
      var member = { user_id: mid, nickname: nick };
      closeMemberCard();
      insertMention(member);
      return;
    }
    var dmBtn = t.closest('[data-card-dm]');
    if (dmBtn) {
      var target = Number(dmBtn.getAttribute('data-card-dm') || 0);
      closeMemberCard();
      var key = 'dm:' + target;
      if (findRoom(key)) {
        openRoom(key);
      } else {
        loadRooms().then(function () { if (findRoom(key)) { openRoom(key); } });
      }
      return;
    }
    var muteBtn = t.closest('[data-card-mute]');
    if (muteBtn) {
      openMuteModal(Number(muteBtn.getAttribute('data-card-mute') || 0),
        muteBtn.getAttribute('data-card-nick') || '');
      return;
    }
    var unmuteBtn = t.closest('[data-card-unmute]');
    if (unmuteBtn) {
      var unmuteId = Number(unmuteBtn.getAttribute('data-card-unmute') || 0);
      var unmuteNick = unmuteBtn.getAttribute('data-card-nick') || ('用户 #' + unmuteId);
      var doUnmute = function () {
        api('/api/v1/admin/users/' + encodeURIComponent(unmuteId) + '/unmute', {
          method: 'POST', body: {}
        }).then(function (r) {
          var d = r.body || {};
          if (!d.ok) { setComposerHint('解除禁言失败：' + (d.msg || d.detail || ('HTTP ' + r.status)), 'err'); return; }
          if (window.SfaToast) { window.SfaToast('已解除该用户的禁言'); }
          openMemberCard(unmuteId);
        }).catch(function () {});
      };
      if (window.SfaConfirm) {
        window.SfaConfirm.open({
          title: '解除禁言',
          message: '确认解除「' + unmuteNick + '」的禁言？解除后该用户可立即恢复发言。',
          okText: '确认解除', danger: false, onConfirm: doUnmute
        });
      } else { doUnmute(); }
    }
  }

  /* ---------------------------------------------------------------- Gate 14I：禁言弹窗 */
  function paintMute() {
    var bar = $('chatMuteBar');
    var input = $('chatInput');
    var send = $('btnChatSend');
    var imgBtn = $('btnChatImage');
    var emojiBtn = $('btnChatEmoji');
    var m = state.muted;
    var muted = !!(m && m.muted);
    if (muted) {
      var reason = (m.reason || '违反聊天规范');
      var leftText = m.permanent ? '永久禁言' : ('解禁倒计时 ' + muteRemainingText(m));
      if (bar) { bar.textContent = '你已被禁言（原因：' + reason + '）· ' + leftText; bar.hidden = false; }
      if (input) { input.disabled = true; input.placeholder = '你已被禁言，暂时无法发送消息'; }
      if (send) { send.disabled = true; }
      if (imgBtn) { imgBtn.disabled = true; }
      if (emojiBtn) { emojiBtn.disabled = true; }
    } else {
      if (bar) { bar.hidden = true; bar.textContent = ''; }
      if (input) { input.disabled = false; input.placeholder = '输入消息…'; }
      if (send) { send.disabled = false; }
      if (imgBtn) { imgBtn.disabled = false; }
      if (emojiBtn) { emojiBtn.disabled = false; }
    }
  }

  function muteRemainingText(m) {
    if (!m) { return ''; }
    if (m.permanent) { return '永久禁言'; }
    var left = m.muted_until
      ? Math.max(0, Math.floor(Number(m.muted_until) - Date.now() / 1000))
      : Math.max(0, Number(m.remaining) || 0);
    var h = Math.floor(left / 3600);
    var mi = Math.floor((left % 3600) / 60);
    var sec = left % 60;
    if (h > 0) { return h + ' 小时 ' + mi + ' 分钟'; }
    if (mi > 0) { return mi + ' 分 ' + (sec < 10 ? '0' : '') + sec + ' 秒'; }
    return sec + ' 秒';
  }

  function clearMuteTimer() {
    if (state.muteTimer) { clearInterval(state.muteTimer); state.muteTimer = null; }
  }

  function applyMute(mute) {
    clearMuteTimer();
    if (!mute || !mute.muted) {
      state.muted = null;
      paintMute();
      return;
    }
    state.muted = {
      muted: true,
      permanent: !!mute.permanent,
      muted_until: Number(mute.muted_until) || 0,
      remaining: Number(mute.remaining) || 0,
      reason: mute.reason || ''
    };
    paintMute();
    state.muteTimer = setInterval(function () {
      var cur = state.muted;
      if (!cur || !cur.muted) { clearMuteTimer(); return; }
      if (cur.permanent) { return; }
      var left = Math.floor(cur.muted_until - Date.now() / 1000);
      if (left <= 0) {
        state.muted = null;
        clearMuteTimer();
        paintMute();
        return;
      }
      cur.remaining = left;
      paintMute();
    }, 1000);
  }

  function openMuteModal(uid, nick) {
    var modal = $('chatMuteModal');
    if (!modal || !uid) { return; }
    state.muteTarget = { id: uid, nick: nick || ('用户 #' + uid), duration: '10m' };
    if ($('chatMuteTarget')) {
      $('chatMuteTarget').textContent = '即将禁言：' + state.muteTarget.nick + '（仅影响聊天发言，其余功能不受影响）';
    }
    if ($('chatMuteReason')) { $('chatMuteReason').value = ''; }
    if ($('chatMuteHint')) { $('chatMuteHint').textContent = ''; }
    paintMuteDurations();
    modal.hidden = false;
  }

  function closeMuteModal() {
    var modal = $('chatMuteModal');
    if (modal) { modal.hidden = true; }
  }

  function paintMuteDurations() {
    Array.prototype.forEach.call(document.querySelectorAll('#chatMuteDurations [data-mute-duration]'), function (btn) {
      var on = btn.getAttribute('data-mute-duration') === state.muteTarget.duration;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  }

  function submitMute() {
    var t = state.muteTarget;
    if (!t || !t.id) { return; }
    var okBtn = $('chatMuteOk');
    var hint = $('chatMuteHint');
    if (okBtn) { okBtn.disabled = true; }
    if (hint) { hint.textContent = '正在提交禁言…'; hint.className = 'hint'; }
    api('/api/v1/admin/users/' + encodeURIComponent(t.id) + '/mute', {
      method: 'POST',
      body: { duration: t.duration, reason: ($('chatMuteReason') ? $('chatMuteReason').value.trim() : '') }
    }).then(function (r) {
      if (okBtn) { okBtn.disabled = false; }
      var d = r.body || {};
      if (!d.ok) {
        if (hint) { hint.textContent = '禁言失败：' + (d.msg || d.detail || ('HTTP ' + r.status)); hint.className = 'hint err'; }
        return;
      }
      closeMuteModal();
      if (window.SfaToast) { window.SfaToast(d.msg || '已禁言该用户'); }
      loadRooms();
      loadMembers();
      openMemberCard(t.id);
    }).catch(function () {
      if (okBtn) { okBtn.disabled = false; }
      if (hint) { hint.textContent = '网络异常，禁言未完成'; hint.className = 'hint err'; }
    });
  }

  function bindMuteModal() {
    var modal = $('chatMuteModal');
    if (!modal) { return; }
    if ($('chatMuteClose')) { $('chatMuteClose').addEventListener('click', closeMuteModal); }
    if ($('chatMuteCancel')) { $('chatMuteCancel').addEventListener('click', closeMuteModal); }
    if ($('chatMuteOk')) { $('chatMuteOk').addEventListener('click', submitMute); }
    modal.addEventListener('click', function (ev) {
      if (ev.target === modal) { closeMuteModal(); }
    });
    var durations = $('chatMuteDurations');
    if (durations) {
      durations.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-mute-duration]') : null;
        if (!btn) { return; }
        state.muteTarget.duration = btn.getAttribute('data-mute-duration') || '10m';
        paintMuteDurations();
      });
    }
    var reasons = $('chatMuteReasons');
    if (reasons) {
      reasons.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-mute-reason]') : null;
        if (!btn) { return; }
        if ($('chatMuteReason')) { $('chatMuteReason').value = btn.getAttribute('data-mute-reason') || ''; }
        Array.prototype.forEach.call(reasons.querySelectorAll('[data-mute-reason]'), function (b) {
          b.classList.toggle('on', b === btn);
        });
      });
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
        // 广播消息的 is_self 以当前接收者视角重算（服务端以发送者视角序列化）
        msg.is_self = Number(msg.sender_id) === meId;
        if (String(msg.room_key) === state.room) {
          appendMessage(msg);
        }
        loadRooms();
      } else if (data.type === 'message_recalled' || data.type === 'message_deleted') {
        // Gate 17A：撤回彻底无痕 —— 直接从消息列表删除该节点（不显示占位、头像与昵称）
        var recalledId = Number(data.msg_id || (data.message && data.message.id) || 0);
        if (recalledId > 0) { removeMessage(recalledId); }
        loadRooms();
      } else if (data.type === 'bot_notice') {
        // Gate 17A：星空小助手超频提示（仅本人可见，4 秒自动消失，不落库）
        showBotNotice(data.msg || '');
      } else if (data.type === 'room_cleared') {
        // Gate 16A：管理员清空群消息 → 当前消息流立即清空并刷新会话列表预览
        var clearedKey = String(data.room_key || '');
        if (clearedKey && clearedKey === state.room) {
          state.messages = [];
          state.hasMore = false;
          hideNewPill();
          paintMessages();
        }
        loadRooms();
      } else if (data.type === 'unread') {
        loadRooms();
      } else if (data.type === 'read') {
        // Gate 15A：跨端已读同步（另一端的 Web / App 已读后立即刷新红点清零）
        loadRooms();
      } else if (data.type === 'presence') {
        // Gate 15A：用户上线 / 离线 → 在线优先重新排序并刷新绿点；群成员面板同步刷新
        loadRooms();
        if (state.membersOpen && isGroupRoom()) { loadMembers(); }
      } else if (data.type === 'hello') {
        if (data.mute !== undefined) { applyMute(data.mute); }
        // 首屏在线态可能与本地列表快照不同（他人上下线），握手后重新拉一次会话列表
        loadRooms();
      } else if (data.type === 'muted') {
        // Gate 14I：管理员禁言即时推送 —— 立即展示提示条并禁用输入区
        applyMute(data.mute || { muted: true });
        if (window.SfaToast) { window.SfaToast(data.msg || '你已被管理员禁言'); }
      } else if (data.type === 'unmuted') {
        applyMute(null);
      } else if (data.type === 'chat_error') {
        setComposerHint(data.msg || '发送失败', 'err');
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
        if (isNearBottom()) {
          if (state.pendingNew > 0) { hideNewPill(); }
          markRead();
        }
        if (stream.scrollTop <= 24) { loadMore(); }
      });
      stream.addEventListener('click', function (ev) {
        var t = ev.target;
        if (!t || !t.closest) { return; }
        var cardBtn = t.closest('[data-card-user]');
        if (cardBtn) {
          openMemberCard(cardBtn.getAttribute('data-card-user'));
          return;
        }
        var replyBtn = t.closest('[data-reply-msg]');
        if (replyBtn) {
          var rid = Number(replyBtn.getAttribute('data-reply-msg') || 0);
          for (var i = 0; i < state.messages.length; i++) {
            if (Number(state.messages[i].id) === rid) { setReply(state.messages[i]); break; }
          }
          return;
        }
        var quoteEl = t.closest('[data-quote-target]');
        if (quoteEl) {
          if (!quoteEl.disabled) { scrollToMessage(quoteEl.getAttribute('data-quote-target')); }
          return;
        }
        var lbBtn = t.closest('[data-lightbox]');
        if (lbBtn) { openLightbox(lbBtn.getAttribute('data-lightbox')); return; }
        var delBtn = t.closest('[data-del-msg]');
        var del = delBtn ? delBtn.getAttribute('data-del-msg') : '';
        if (del) {
          var doDelete = function () {
            api('/api/v1/chat/messages/' + encodeURIComponent(del), { method: 'DELETE' }).then(function (r) {
              var d = r.body || {};
              // Gate 17A：撤回后本端也直接删除节点（WS 广播同事件时幂等）
              if (d.ok) { removeMessage(Number(del)); loadRooms(); }
            }).catch(function () {});
          };
          if (window.SfaConfirm) {
            window.SfaConfirm.open({
              title: '撤回消息',
              message: '确认撤回这条消息？撤回后所有成员的消息列表中将直接消失，不留任何痕迹。',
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
    // Gate 16A：管理员一键清空群聊（Apple 风格二次确认弹窗）
    if ($('chatClearBtn')) {
      $('chatClearBtn').addEventListener('click', function () {
        var info = findRoom(state.room) || (state.roomInfo || {});
        var roomName = info.name || '当前群聊';
        var roomKey = state.room;
        if (!roomKey) { return; }
        var doClear = function () {
          api('/api/v1/chat/rooms/' + encodeURIComponent(roomKey) + '/clear', {
            method: 'POST', body: {}
          }).then(function (r) {
            var d = r.body || {};
            if (!d.ok) {
              if (window.SfaToast) { window.SfaToast(d.msg || d.detail || '清空失败'); }
              return;
            }
            if (roomKey === state.room) {
              state.messages = [];
              state.hasMore = false;
              hideNewPill();
              paintMessages();
            }
            loadRooms();
            if (window.SfaToast) { window.SfaToast(d.msg || '已清空群消息'); }
          }).catch(function () {
            if (window.SfaToast) { window.SfaToast('网络异常，清空未完成'); }
          });
        };
        if (window.SfaConfirm) {
          window.SfaConfirm.open({
            title: '清空群消息',
            message: '将清空「' + roomName + '」全部历史消息且不可恢复，确认清空吗？',
            okText: '确认清空', danger: true, onConfirm: doClear
          });
        } else {
          doClear();
        }
      });
    }
    if ($('chatMembersClose')) {
      $('chatMembersClose').addEventListener('click', function () { setMembersOpen(false, false); });
    }
    var membersSearch = $('chatMembersSearch');
    if (membersSearch) {
      membersSearch.addEventListener('input', function () {
        state.membersQuery = membersSearch.value || '';
        paintMembers();
      });
    }
    if ($('chatNewMsgPill')) {
      $('chatNewMsgPill').addEventListener('click', function () {
        scrollToBottom(true);
        markRead();
      });
    }
    if ($('chatPeerAdminBtn')) {
      $('chatPeerAdminBtn').addEventListener('click', function () {
        var peerId = $('chatPeerAdminBtn').getAttribute('data-peer-id');
        // Gate 17A：不跳页，直接在当前聊天页打开与群名片一致的用户详情弹窗
        if (peerId) { openMemberCard(peerId); }
      });
    }
    var membersList = $('chatMembersList');
    if (membersList) {
      membersList.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-card-user]') : null;
        if (!btn) { return; }
        openMemberCard(btn.getAttribute('data-card-user'));
      });
    }
    if ($('chatReplyClose')) {
      $('chatReplyClose').addEventListener('click', function () {
        clearReply();
        if ($('chatInput')) { $('chatInput').focus(); }
      });
    }
    if ($('chatMemberCardMask')) { $('chatMemberCardMask').addEventListener('click', closeMemberCard); }
    window.addEventListener('resize', positionMemberCard);
    // Gate 14G：打开群成员抽屉后，点击聊天消息区或抽屉外部任意空白区域自动收起
    document.addEventListener('click', function (ev) {
      if (!state.membersOpen) { return; }
      var t = ev.target;
      if (t && t.closest && (t.closest('#chatMembers') || t.closest('#chatMembersBtn'))) { return; }
      setMembersOpen(false, false);
    });
    if ($('chatMemberCardClose')) { $('chatMemberCardClose').addEventListener('click', closeMemberCard); }
    var cardBody = $('chatMemberCardBody');
    if (cardBody) { cardBody.addEventListener('click', handleCardAction); }
    var mentionPop = $('chatMentionPop');
    if (mentionPop) {
      mentionPop.addEventListener('mousedown', function (ev) {
        // 防止点击候选时输入框失焦
        if (ev.target.closest && ev.target.closest('[data-mention-id]')) { ev.preventDefault(); }
      });
      mentionPop.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('[data-mention-id]') : null;
        if (!btn) { return; }
        insertMention({ user_id: Number(btn.getAttribute('data-mention-id') || 0),
          nickname: btn.getAttribute('data-mention-name') || '' });
      });
    }
    var input = $('chatInput');
    if (input) {
      input.addEventListener('input', function () {
        autoGrow();
        updateMentionPop();
      });
      input.addEventListener('click', updateMentionPop);
      input.addEventListener('keyup', function (ev) {
        if (ev.key === 'ArrowUp' || ev.key === 'ArrowDown' || ev.key === 'Enter' ||
            ev.key === 'Escape' || ev.key === 'Tab') { return; }
        updateMentionPop();
      });
      // 键盘发送：Enter 发送，Shift+Enter 换行；@候选浮层打开时方向键选择、Enter 插入
      input.addEventListener('keydown', function (ev) {
        var st = state.mentionState;
        if (st.open && st.items.length) {
          if (ev.key === 'ArrowDown') {
            ev.preventDefault();
            st.index = (st.index + 1) % st.items.length;
            paintMentionPop();
            return;
          }
          if (ev.key === 'ArrowUp') {
            ev.preventDefault();
            st.index = (st.index - 1 + st.items.length) % st.items.length;
            paintMentionPop();
            return;
          }
          if (ev.key === 'Enter' || ev.key === 'Tab') {
            ev.preventDefault();
            insertMention(st.items[st.index]);
            return;
          }
          if (ev.key === 'Escape') {
            ev.preventDefault();
            closeMentionPop();
            return;
          }
        }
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
    // Gate 14H：点击表情面板外部任意区域（失焦）自动收起表情面板
    document.addEventListener('click', function (ev) {
      var panel = $('chatEmojiPanel');
      if (!panel || panel.hidden) { return; }
      var target = ev.target;
      if (panel.contains(target)) { return; }
      var btn = $('btnChatEmoji');
      if (btn && (target === btn || (btn.contains && btn.contains(target)))) { return; }
      toggleEmoji(false);
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') {
        if ($('chatLightbox') && !$('chatLightbox').hidden) { closeLightbox(); return; }
        if ($('chatMuteModal') && !$('chatMuteModal').hidden) { closeMuteModal(); return; }
        if ($('chatMemberCard') && !$('chatMemberCard').hidden) { closeMemberCard(); return; }
        if (state.mentionState.open) { closeMentionPop(); return; }
        if ($('chatEmojiPanel') && !$('chatEmojiPanel').hidden) { toggleEmoji(false); }
      }
    });
  }

  /* ---------------------------------------------------------------- 启动 */
  bind();
  bindMuteModal();
  paintMute();
  paintEmojiPanel();
  paintMeAvatar();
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
