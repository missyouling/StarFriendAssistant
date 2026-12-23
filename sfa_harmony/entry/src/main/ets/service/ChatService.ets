/**
 * Gate 15A：鸿蒙端聊天服务（独立文件，不改动任何保活 / 隧道核心文件）。
 *
 * 职责：
 *  - 通过 Bearer 设备令牌调用既有 /api/v1/chat/* REST 接口（会话 / 消息 / 已读 / 成员 / 名片 / 上传 / 媒体）；
 *  - 维持 /ws/chat 长连接（Authorization: Bearer 头鉴权），断线指数退避重连（1s → 30s），绝不触碰保活音频与隧道；
 *  - 处理 hello / message / read / presence / unread / muted / unmuted / kicked / chat_error 帧：
 *    会话列表在线优先重排、跨端已读清零红点、新消息通知（后台或未停留该会话时）；
 *  - 统一对外暴露状态快照与监听器，供 ChatTab / ChatRoomPage / Index 角标使用。
 */
import { http, webSocket } from '@kit.NetworkKit';
import { image } from '@kit.ImageKit';
import { common } from '@kit.AbilityKit';
import { BusinessError } from '@kit.BasicServicesKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { asArray, asNumber, asString } from '../common/Safe';
import { Redactor } from '../common/Redactor';
import { Credential } from './Credential';
import { AppLifecycle } from './AppLifecycle';
import { ChatNotifier } from './ChatNotifier';
import {
  ChatCard, ChatCardPayload, ChatMe, ChatMember, ChatMembersPayload, ChatMessage, ChatMessagesPayload,
  ChatMessagePage, ChatMuteState, ChatRoom, ChatRoomsPayload, ChatSendPayload, ChatUploadPayload,
  ChatWsFrame,
} from '../model/ChatModels';

const TAG: string = 'SfaChatSvc';
const DOMAIN: number = 0x0001;
const DEFAULT_BASE: string = 'https://sky.mozuiapp.com';
const HTTP_TIMEOUT_MS: number = 15000;
const MEDIA_TIMEOUT_MS: number = 30000;
const PING_INTERVAL_MS: number = 25000;
const RETRY_MIN_MS: number = 1000;
const RETRY_MAX_MS: number = 30000;

/** AppStorage key：聊天总未读数（Index 底部 Tab 角标订阅）。 */
export const KEY_CHAT_UNREAD: string = 'sfa_chat_unread';
/** AppStorage key：通知点击待打开的会话（与 ChatNotifier 共用）。 */
export const KEY_CHAT_OPEN_ROOM: string = 'sfa_chat_open_room';

/** 聊天接口错误（携带 HTTP 状态码 / 业务 code / 重试秒数，供 UI 展示服务端提示文案）。 */
export class ChatError extends Error {
  status: number = 0;
  code: string = '';
  retryAfter: number = 0;

  constructor(message: string, status: number = 0, code: string = '', retryAfter: number = 0) {
    super(message);
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

/** 聊天状态监听器（各回调均可选）。 */
export interface ChatListener {
  onRooms?: () => void;
  onState?: () => void;
  onMessage?: (msg: ChatMessage) => void;
  onRead?: (roomKey: string, lastId: number) => void;
  onPresence?: () => void;
  onMute?: () => void;
  onChatError?: (msg: string, retryAfter: number) => void;
  /** Gate 17A：收到撤回事件（room_key + msg_id）→ 直接从消息列表删除该节点。 */
  onMessageDeleted?: (msgId: number) => void;
  /** Gate 17A：星空小助手超频临时提示（仅本人可见，4 秒自动消失，不落库）。 */
  onBotNotice?: (text: string) => void;
}

class ChatJsonHeaders {
  'Content-Type': string = 'application/json';
  Authorization: string = '';
}

class ChatAuthHeader {
  Authorization: string = '';
}

interface ChatErrorBody {
  ok?: boolean;
  msg?: string;
  code?: string;
  retry_after?: number;
}

interface ChatReadAck {
  ok?: boolean;
  last_read_msg_id?: number;
  total_unread?: number;
}

interface ChatReadBody {
  last_id: number;
}

interface ChatTextBody {
  msg_type: string;
  content: string;
}

interface ChatImageBody {
  msg_type: string;
  content: string;
  media_key: string;
  media_storage: string;
  media_mime: string;
}

interface ChatPingBody {
  type: string;
}

export class ChatService {
  private static base: string = DEFAULT_BASE;
  private static token: string = '';
  private static ctx: common.UIAbilityContext | null = null;
  private static me: ChatMe = new ChatMe();
  private static rooms: ChatRoom[] = [];
  private static emojis: string[] = [];
  private static imageMaxBytes: number = 5 * 1024 * 1024;
  private static totalUnread: number = 0;
  private static ws: webSocket.WebSocket | null = null;
  private static wsGen: number = 0;
  private static wsState: string = 'off';
  private static started: boolean = false;
  private static retryTimer: number = -1;
  private static retryDelay: number = RETRY_MIN_MS;
  private static pingTimer: number = -1;
  private static activeRoom: string = '';
  private static listeners: ChatListener[] = [];
  private static mediaCache: Map<string, image.PixelMap> = new Map<string, image.PixelMap>();
  private static mediaLoading: Map<string, boolean> = new Map<string, boolean>();

  // ------------------------------------------------------------ 生命周期
  static attach(ctx: common.UIAbilityContext): void {
    ChatService.ctx = ctx;
    ChatNotifier.attach(ctx);
  }

  static publicBase(): string {
    return ChatService.baseUrl();
  }

  static configure(base: string): void {
    if (base !== undefined && base !== null && base.length > 0) {
      ChatService.base = base.replace(/\/+$/, '');
    }
  }

  /** 已绑定且能读到设备令牌时启动（幂等；登录态失效时静默退出）。 */
  static async start(): Promise<void> {
    if (ChatService.started) {
      return;
    }
    let token: string | null = null;
    try {
      token = await Credential.token();
    } catch (error) {
      token = null;
    }
    if (token === null || token.length === 0) {
      return;
    }
    ChatService.token = token;
    ChatService.started = true;
    ChatService.wsState = 'connecting';
    ChatService.emitState();
    ChatService.connectWs();
    try {
      await ChatService.refreshRooms();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'initial rooms failed: %{public}s', Redactor.clean(String(error)));
    }
  }

  /** 退出登录 / 切到未绑定状态时干净断开并清理状态。 */
  static stop(): void {
    ChatService.started = false;
    ChatService.closeWs();
    ChatService.clearPing();
    if (ChatService.retryTimer >= 0) {
      clearTimeout(ChatService.retryTimer);
      ChatService.retryTimer = -1;
    }
    ChatService.retryDelay = RETRY_MIN_MS;
    ChatService.wsState = 'off';
    ChatService.activeRoom = '';
    ChatService.rooms = [];
    ChatService.totalUnread = 0;
    ChatService.me = new ChatMe();
    ChatService.mediaCache.clear();
    ChatService.mediaLoading.clear();
    ChatService.publishUnread();
    ChatService.emitState();
    ChatService.emitRooms();
  }

  /** 设备令牌更新（重新绑定 / claim 后）时调用：重启连接。 */
  static async restart(): Promise<void> {
    ChatService.stop();
    await ChatService.start();
  }

  static isStarted(): boolean {
    return ChatService.started;
  }

  static isConnected(): boolean {
    return ChatService.wsState === 'connected';
  }

  static getWsState(): string {
    return ChatService.wsState;
  }

  static getRooms(): ChatRoom[] {
    const out: ChatRoom[] = [];
    for (const room of ChatService.rooms) {
      out.push(room);
    }
    return out;
  }

  static getMe(): ChatMe {
    return ChatService.me;
  }

  static getEmojis(): string[] {
    return ChatService.emojis;
  }

  static getImageMaxBytes(): number {
    return ChatService.imageMaxBytes;
  }

  static getTotalUnread(): number {
    return ChatService.totalUnread;
  }

  static getActiveRoom(): string {
    return ChatService.activeRoom;
  }

  static setActiveRoom(roomKey: string): void {
    ChatService.activeRoom = roomKey;
  }

  static findRoom(roomKey: string): ChatRoom | null {
    for (const room of ChatService.rooms) {
      if (room.room_key === roomKey) {
        return room;
      }
    }
    return null;
  }

  // ------------------------------------------------------------ 监听器
  static addListener(listener: ChatListener): void {
    if (!ChatService.listeners.includes(listener)) {
      ChatService.listeners.push(listener);
    }
  }

  static removeListener(listener: ChatListener): void {
    ChatService.listeners = ChatService.listeners.filter((item: ChatListener) => item !== listener);
  }

  private static emitRooms(): void {
    for (const l of ChatService.listeners) {
      if (l.onRooms !== undefined) {
        l.onRooms();
      }
    }
  }

  private static emitState(): void {
    for (const l of ChatService.listeners) {
      if (l.onState !== undefined) {
        l.onState();
      }
    }
  }

  private static emitMessage(msg: ChatMessage): void {
    for (const l of ChatService.listeners) {
      if (l.onMessage !== undefined) {
        l.onMessage(msg);
      }
    }
  }

  private static emitRead(roomKey: string, lastId: number): void {
    for (const l of ChatService.listeners) {
      if (l.onRead !== undefined) {
        l.onRead(roomKey, lastId);
      }
    }
  }

  private static emitPresence(): void {
    for (const l of ChatService.listeners) {
      if (l.onPresence !== undefined) {
        l.onPresence();
      }
    }
  }

  private static emitMute(): void {
    for (const l of ChatService.listeners) {
      if (l.onMute !== undefined) {
        l.onMute();
      }
    }
  }

  private static emitChatError(msg: string, retryAfter: number): void {
    for (const l of ChatService.listeners) {
      if (l.onChatError !== undefined) {
        l.onChatError(msg, retryAfter);
      }
    }
  }

  private static emitMessageDeleted(msgId: number): void {
    for (const l of ChatService.listeners) {
      if (l.onMessageDeleted !== undefined) {
        l.onMessageDeleted(msgId);
      }
    }
  }

  private static emitBotNotice(text: string): void {
    for (const l of ChatService.listeners) {
      if (l.onBotNotice !== undefined) {
        l.onBotNotice(text);
      }
    }
  }

  private static publishUnread(): void {
    AppStorage.setOrCreate(KEY_CHAT_UNREAD, ChatService.totalUnread);
  }

  // ------------------------------------------------------------ HTTP 基础设施
  private static baseUrl(): string {
    return ChatService.base.length > 0 ? ChatService.base : DEFAULT_BASE;
  }

  private static parseError(status: number, text: string): ChatError {
    let msg: string = '请求失败（HTTP ' + status + '）';
    let code: string = '';
    let retryAfter: number = 0;
    try {
      const body: ChatErrorBody = JSON.parse(text) as ChatErrorBody;
      if (body !== undefined && body !== null) {
        const m: string = asString(body.msg);
        if (m.length > 0) {
          msg = m;
        }
        code = asString(body.code);
        retryAfter = asNumber(body.retry_after, 0);
      }
    } catch (error) {
      // 非 JSON 错误体：使用兜底文案
    }
    if (status === 429 && retryAfter <= 0) {
      retryAfter = 5;
    }
    return new ChatError(msg, status, code, retryAfter);
  }

  private static async requestJson(method: http.RequestMethod, path: string,
    body?: string): Promise<string> {
    const client: http.HttpRequest = http.createHttp();
    try {
      const headers: ChatJsonHeaders = new ChatJsonHeaders();
      if (ChatService.token.length > 0) {
        headers.Authorization = 'Bearer ' + ChatService.token;
      }
      const options: http.HttpRequestOptions = {
        method: method,
        header: headers,
        connectTimeout: HTTP_TIMEOUT_MS,
        readTimeout: HTTP_TIMEOUT_MS,
        expectDataType: http.HttpDataType.STRING,
      };
      if (body !== undefined) {
        options.extraData = body;
      }
      const response: http.HttpResponse =
        await client.request(ChatService.baseUrl() + path, options);
      const text: string = typeof response.result === 'string' ? response.result : '';
      if (response.responseCode < 200 || response.responseCode >= 300) {
        throw ChatService.parseError(response.responseCode, text);
      }
      return text;
    } finally {
      client.destroy();
    }
  }

  private static parseJson(text: string): Object | null {
    if (text === undefined || text === null || text.length === 0) {
      return null;
    }
    try {
      return JSON.parse(text) as Object;
    } catch (error) {
      return null;
    }
  }

  // ------------------------------------------------------------ REST 接口
  static async refreshRooms(): Promise<void> {
    if (!ChatService.started || ChatService.token.length === 0) {
      return;
    }
    const text: string = await ChatService.requestJson(http.RequestMethod.GET, '/api/v1/chat/rooms');
    const raw: ChatRoomsPayload = JSON.parse(text) as ChatRoomsPayload;
    if (raw === undefined || raw === null || raw.ok !== true) {
      return;
    }
    const list: ChatRoom[] = [];
    for (const item of asArray(raw.rooms)) {
      list.push(ChatRoom.normalize(item));
    }
    ChatService.rooms = list;
    ChatService.emojis = asArray<string>(raw.emojis);
    const maxBytes: number = asNumber(raw.image_max_bytes, 0);
    if (maxBytes > 0) {
      ChatService.imageMaxBytes = maxBytes;
    }
    if (raw.me !== undefined && raw.me !== null) {
      ChatService.me = ChatMe.normalize(raw.me);
    }
    ChatService.totalUnread = asNumber(raw.total_unread, 0);
    ChatService.publishUnread();
    ChatService.emitRooms();
  }

  static async fetchMessages(roomKey: string, beforeId: number = 0, limit: number = 30):
    Promise<ChatMessagePage> {
    const path: string = '/api/v1/chat/rooms/' + encodeURIComponent(roomKey)
      + '/messages?before_id=' + beforeId.toString() + '&limit=' + limit.toString();
    const text: string = await ChatService.requestJson(http.RequestMethod.GET, path);
    const raw: ChatMessagesPayload = JSON.parse(text) as ChatMessagesPayload;
    const page: ChatMessagePage = new ChatMessagePage();
    if (raw === undefined || raw === null || raw.ok !== true) {
      return page;
    }
    const items: ChatMessage[] = [];
    for (const item of asArray(raw.items)) {
      items.push(ChatMessage.normalize(item));
    }
    page.items = items;
    page.has_more = raw.has_more === true;
    return page;
  }

  static async markRead(roomKey: string, lastId: number): Promise<void> {
    if (lastId <= 0) {
      return;
    }
    const path: string = '/api/v1/chat/rooms/' + encodeURIComponent(roomKey) + '/read';
    const payload: ChatReadBody = { last_id: lastId };
    const body: string = JSON.stringify(payload);
    const text: string = await ChatService.requestJson(http.RequestMethod.POST, path, body);
    const parsed: Object | null = ChatService.parseJson(text);
    if (parsed !== null) {
      const obj: ChatReadAck = parsed as ChatReadAck;
      const total: number = asNumber(obj.total_unread, ChatService.totalUnread);
      ChatService.applyLocalRead(roomKey, lastId, total);
    }
  }

  static async fetchMembers(roomKey: string): Promise<ChatMember[]> {
    const path: string = '/api/v1/chat/rooms/' + encodeURIComponent(roomKey) + '/members';
    const text: string = await ChatService.requestJson(http.RequestMethod.GET, path);
    const raw: ChatMembersPayload = JSON.parse(text) as ChatMembersPayload;
    const out: ChatMember[] = [];
    if (raw === undefined || raw === null || raw.ok !== true) {
      return out;
    }
    for (const item of asArray(raw.members)) {
      out.push(ChatMember.normalize(item));
    }
    return out;
  }

  static async fetchCard(userId: number, roomKey: string): Promise<ChatCard | null> {
    const path: string = '/api/v1/chat/member-card/' + userId.toString()
      + '?room=' + encodeURIComponent(roomKey);
    const text: string = await ChatService.requestJson(http.RequestMethod.GET, path);
    const raw: ChatCardPayload = JSON.parse(text) as ChatCardPayload;
    if (raw === undefined || raw === null || raw.ok !== true || raw.card === undefined
      || raw.card === null) {
      return null;
    }
    return ChatCard.normalize(raw.card);
  }

  static async sendText(roomKey: string, content: string): Promise<ChatMessage> {
    const path: string = '/api/v1/chat/rooms/' + encodeURIComponent(roomKey) + '/messages';
    const payload: ChatTextBody = { msg_type: 'text', content: content };
    const body: string = JSON.stringify(payload);
    const text: string = await ChatService.requestJson(http.RequestMethod.POST, path, body);
    const raw: ChatSendPayload = JSON.parse(text) as ChatSendPayload;
    if (raw === undefined || raw === null || raw.ok !== true || raw.message === undefined
      || raw.message === null) {
      throw new ChatError(asString(raw === undefined || raw === null ? '' : raw.msg) || '发送失败', 400);
    }
    const msg: ChatMessage = ChatMessage.normalize(raw.message);
    msg.is_self = true;
    return msg;
  }

  /** 上传图片（multipart 字段名 file）并发送图片消息；严格复用后端 5MB / 仅图片 / 限频 / 禁言 / 审核。 */
  static async sendImage(roomKey: string, data: ArrayBuffer, filename: string,
    mime: string): Promise<ChatMessage> {
    const uploadText: string = await ChatService.uploadImage(data, filename, mime);
    const upload: ChatUploadPayload = JSON.parse(uploadText) as ChatUploadPayload;
    if (upload === undefined || upload === null || upload.ok !== true) {
      throw new ChatError(asString(upload === undefined || upload === null ? '' : upload.msg)
        || '图片上传失败', 400);
    }
    const path: string = '/api/v1/chat/rooms/' + encodeURIComponent(roomKey) + '/messages';
    const payload: ChatImageBody = {
      msg_type: 'image',
      content: '',
      media_key: asString(upload.media_key),
      media_storage: asString(upload.media_storage),
      media_mime: asString(upload.media_mime),
    };
    const body: string = JSON.stringify(payload);
    const text: string = await ChatService.requestJson(http.RequestMethod.POST, path, body);
    const raw: ChatSendPayload = JSON.parse(text) as ChatSendPayload;
    if (raw === undefined || raw === null || raw.ok !== true || raw.message === undefined
      || raw.message === null) {
      throw new ChatError(asString(raw === undefined || raw === null ? '' : raw.msg) || '发送失败', 400);
    }
    const msg: ChatMessage = ChatMessage.normalize(raw.message);
    msg.is_self = true;
    return msg;
  }

  private static async uploadImage(data: ArrayBuffer, filename: string,
    mime: string): Promise<string> {
    const client: http.HttpRequest = http.createHttp();
    try {
      const headers: ChatAuthHeader = new ChatAuthHeader();
      if (ChatService.token.length > 0) {
        headers.Authorization = 'Bearer ' + ChatService.token;
      }
      const part: http.MultiFormData = {
        name: 'file',
        contentType: mime,
        remoteFileName: filename,
        data: data,
      };
      const options: http.HttpRequestOptions = {
        method: http.RequestMethod.POST,
        header: headers,
        multiFormDataList: [part],
        connectTimeout: HTTP_TIMEOUT_MS,
        readTimeout: MEDIA_TIMEOUT_MS,
        expectDataType: http.HttpDataType.STRING,
      };
      const response: http.HttpResponse =
        await client.request(ChatService.baseUrl() + '/api/v1/chat/upload', options);
      const text: string = typeof response.result === 'string' ? response.result : '';
      if (response.responseCode < 200 || response.responseCode >= 300) {
        throw ChatService.parseError(response.responseCode, text);
      }
      return text;
    } finally {
      client.destroy();
    }
  }

  private static mediaUrl(mediaKey: string): string {
    const parts: string[] = mediaKey.split('/');
    const out: string[] = [];
    for (const part of parts) {
      out.push(encodeURIComponent(part));
    }
    return '/api/v1/chat/media/' + out.join('/');
  }

  /** 鉴权下载聊天图片并解码为 PixelMap（带内存缓存）；失败返回 null 由 UI 降级占位。 */
  static async loadMedia(mediaKey: string): Promise<image.PixelMap | null> {
    if (mediaKey === undefined || mediaKey === null || mediaKey.length === 0) {
      return null;
    }
    const cached: image.PixelMap | undefined = ChatService.mediaCache.get(mediaKey);
    if (cached !== undefined) {
      return cached;
    }
    if (ChatService.mediaLoading.get(mediaKey) === true) {
      return null;
    }
    ChatService.mediaLoading.set(mediaKey, true);
    const client: http.HttpRequest = http.createHttp();
    try {
      const headers: ChatAuthHeader = new ChatAuthHeader();
      if (ChatService.token.length > 0) {
        headers.Authorization = 'Bearer ' + ChatService.token;
      }
      const options: http.HttpRequestOptions = {
        method: http.RequestMethod.GET,
        header: headers,
        connectTimeout: HTTP_TIMEOUT_MS,
        readTimeout: MEDIA_TIMEOUT_MS,
        expectDataType: http.HttpDataType.ARRAY_BUFFER,
      };
      const response: http.HttpResponse =
        await client.request(ChatService.baseUrl() + ChatService.mediaUrl(mediaKey), options);
      if (response.responseCode < 200 || response.responseCode >= 300) {
        return null;
      }
      const result: Object = response.result;
      if (typeof result === 'string') {
        return null;
      }
      const buffer: ArrayBuffer = result as ArrayBuffer;
      const source: image.ImageSource = image.createImageSource(buffer);
      const pixelMap: image.PixelMap = await source.createPixelMap();
      ChatService.mediaCache.set(mediaKey, pixelMap);
      return pixelMap;
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'load media failed: %{public}s', Redactor.clean(String(error)));
      return null;
    } finally {
      client.destroy();
      ChatService.mediaLoading.delete(mediaKey);
    }
  }

  // ------------------------------------------------------------ WebSocket
  private static wsUrl(): string {
    let base: string = ChatService.baseUrl();
    if (base.indexOf('https://') === 0) {
      base = 'wss://' + base.slice(8);
    } else if (base.indexOf('http://') === 0) {
      base = 'ws://' + base.slice(7);
    }
    return base + '/ws/chat';
  }

  private static closeWs(): void {
    const socket: webSocket.WebSocket | null = ChatService.ws;
    ChatService.ws = null;
    ChatService.wsGen += 1;
    if (socket !== null) {
      try {
        socket.close((err: BusinessError, ok: boolean) => {
          // 忽略关闭结果
        });
      } catch (error) {
        // 忽略
      }
    }
  }

  private static clearPing(): void {
    if (ChatService.pingTimer >= 0) {
      clearInterval(ChatService.pingTimer);
      ChatService.pingTimer = -1;
    }
  }

  private static startPing(socket: webSocket.WebSocket): void {
    ChatService.clearPing();
    ChatService.pingTimer = setInterval(() => {
      try {
        const ping: ChatPingBody = { type: 'ping' };
        socket.send(JSON.stringify(ping));
      } catch (error) {
        // 发送失败由 close / error 回调触发重连
      }
    }, PING_INTERVAL_MS);
  }

  private static connectWs(): void {
    if (!ChatService.started || ChatService.token.length === 0) {
      return;
    }
    ChatService.closeWs();
    ChatService.wsState = 'connecting';
    ChatService.emitState();
    const gen: number = ChatService.wsGen;
    let socket: webSocket.WebSocket;
    try {
      socket = webSocket.createWebSocket();
    } catch (error) {
      ChatService.scheduleReconnect();
      return;
    }
    ChatService.ws = socket;
    const headers: ChatAuthHeader = new ChatAuthHeader();
    headers.Authorization = 'Bearer ' + ChatService.token;
    const options: webSocket.WebSocketRequestOptions = { header: headers };

    socket.on('open', (err: BusinessError, value: Object) => {
      if (gen !== ChatService.wsGen) {
        return;
      }
      ChatService.wsState = 'connected';
      ChatService.retryDelay = RETRY_MIN_MS;
      ChatService.emitState();
      ChatService.startPing(socket);
    });
    socket.on('message', (err: BusinessError, value: string | ArrayBuffer) => {
      if (gen !== ChatService.wsGen) {
        return;
      }
      if (typeof value === 'string') {
        ChatService.handleFrame(value as string);
      }
    });
    socket.on('close', (err: BusinessError, value: webSocket.CloseResult) => {
      if (gen !== ChatService.wsGen) {
        return;
      }
      ChatService.handleWsClosed();
    });
    socket.on('error', (err: BusinessError) => {
      if (gen !== ChatService.wsGen) {
        return;
      }
      ChatService.handleWsClosed();
    });
    socket.connect(ChatService.wsUrl(), options, (err: BusinessError, ok: boolean) => {
      if (err !== undefined && err !== null) {
        if (gen === ChatService.wsGen) {
          ChatService.handleWsClosed();
        }
      }
    });
  }

  private static handleWsClosed(): void {
    ChatService.clearPing();
    ChatService.ws = null;
    ChatService.wsGen += 1;
    if (!ChatService.started) {
      ChatService.wsState = 'off';
      ChatService.emitState();
      return;
    }
    ChatService.wsState = 'connecting';
    ChatService.emitState();
    ChatService.scheduleReconnect();
  }

  private static scheduleReconnect(): void {
    if (!ChatService.started || ChatService.retryTimer >= 0) {
      return;
    }
    const delay: number = ChatService.retryDelay;
    ChatService.retryDelay = Math.min(RETRY_MAX_MS, ChatService.retryDelay * 2);
    ChatService.retryTimer = setTimeout(() => {
      ChatService.retryTimer = -1;
      ChatService.connectWs();
    }, delay);
  }

  private static handleFrame(text: string): void {
    let frame: ChatWsFrame;
    try {
      frame = JSON.parse(text) as ChatWsFrame;
    } catch (error) {
      return;
    }
    if (frame === undefined || frame === null) {
      return;
    }
    const type: string = asString(frame.type);
    if (type === 'hello') {
      ChatService.wsState = 'connected';
      ChatService.retryDelay = RETRY_MIN_MS;
      const total: number = asNumber(frame.total, ChatService.totalUnread);
      ChatService.totalUnread = total;
      ChatService.publishUnread();
      ChatService.emitState();
      ChatService.refreshRoomsQuiet();
    } else if (type === 'pong') {
      // 心跳回执：无需处理
    } else if (type === 'message') {
      ChatService.onIncomingMessage(frame);
    } else if (type === 'message_recalled' || type === 'message_deleted') {
      // Gate 17A：撤回彻底无痕 —— 通知详情页直接删除该消息节点，并刷新会话预览
      const recalledId: number = frame.msg_id !== undefined
        ? asNumber(frame.msg_id, 0)
        : (frame.message !== undefined && frame.message !== null ? asNumber(frame.message.id, 0) : 0);
      if (recalledId > 0) {
        ChatService.emitMessageDeleted(recalledId);
      }
      ChatService.refreshRoomsQuiet();
    } else if (type === 'bot_notice') {
      // Gate 17A：助手超频临时提示（不落库、不进消息流）
      const notice: string = asString(frame.msg);
      if (notice.length > 0) {
        ChatService.emitBotNotice(notice);
      }
    } else if (type === 'unread') {
      ChatService.totalUnread = asNumber(frame.total, ChatService.totalUnread);
      ChatService.publishUnread();
    } else if (type === 'read') {
      const roomKey: string = asString(frame.room_key);
      const lastId: number = asNumber(frame.last_read_msg_id, 0);
      const total: number = asNumber(frame.total, ChatService.totalUnread);
      ChatService.applyLocalRead(roomKey, lastId, total);
    } else if (type === 'presence') {
      ChatService.refreshRoomsQuiet();
      ChatService.emitPresence();
    } else if (type === 'muted') {
      ChatService.me.muted = true;
      ChatService.me.mute_text = asString(frame.mute_text);
      if (frame.mute !== undefined && frame.mute !== null) {
        ChatService.me.mute = ChatMuteState.normalize(frame.mute);
      }
      ChatService.emitMute();
    } else if (type === 'unmuted') {
      ChatService.me.muted = false;
      ChatService.me.mute_text = '';
      ChatService.me.mute = new ChatMuteState();
      ChatService.emitMute();
    } else if (type === 'chat_error') {
      ChatService.emitChatError(asString(frame.msg) || '发送失败',
        asNumber(frame.retry_after, 0));
    } else if (type === 'kicked') {
      ChatService.stop();
    }
  }

  private static onIncomingMessage(frame: ChatWsFrame): void {
    if (frame.message === undefined || frame.message === null) {
      return;
    }
    const msg: ChatMessage = ChatMessage.normalize(frame.message);
    msg.is_self = msg.sender_id === ChatService.me.id;
    const roomKey: string = msg.room_key.length > 0 ? msg.room_key : asString(frame.room_key);
    const room: ChatRoom | null = ChatService.findRoom(roomKey);
    if (room !== null) {
      room.last_message = msg.deleted ? '该消息已撤回'
        : (msg.msg_type === 'image' ? '[图片]' : msg.content.slice(0, 60));
      room.last_sender_id = msg.sender_id;
      room.last_at = msg.created_at;
      room.last_id = msg.id;
      if (!msg.is_self) {
        room.unread = room.unread + 1;
        ChatService.totalUnread = ChatService.totalUnread + 1;
        ChatService.publishUnread();
      }
    } else {
      ChatService.refreshRoomsQuiet();
    }
    // 通知判定：他人消息 +（App 在后台 或 当前未停留在该会话详情页）
    if (!msg.is_self) {
      const foreground: boolean = AppLifecycle.isForeground();
      const viewing: boolean = foreground && ChatService.activeRoom === roomKey;
      if (!viewing) {
        const title: string = room !== null && room.isGroup() ? room.name : msg.sender_nickname;
        const roomName: string = room !== null ? room.name : msg.sender_nickname;
        const preview: string = msg.deleted ? '该消息已撤回'
          : (msg.msg_type === 'image' ? '[图片]' : msg.content.slice(0, 80));
        ChatNotifier.notifyMessage(title, preview, roomKey, roomName);
      }
    }
    ChatService.emitMessage(msg);
    ChatService.emitRooms();
  }

  private static refreshRoomsQuiet(): void {
    ChatService.refreshRooms().catch((error: Object) => {
      // 静默刷新失败不影响已有列表
    });
  }

  private static applyLocalRead(roomKey: string, lastId: number, total: number): void {
    const room: ChatRoom | null = ChatService.findRoom(roomKey);
    if (room !== null) {
      room.unread = 0;
      room.has_mention = false;
    }
    ChatService.totalUnread = total;
    ChatService.publishUnread();
    ChatService.emitRooms();
    ChatService.emitRead(roomKey, lastId);
  }

}
