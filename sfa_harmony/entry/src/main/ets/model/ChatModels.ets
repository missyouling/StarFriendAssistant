/** Gate 15A：鸿蒙端聊天数据模型（与 /api/v1/chat/*、/ws/chat 对齐，全部显式建模 + 防御性归一化）。 */
import { asArray, asBool, asNumber, asString } from '../common/Safe';

export class ChatMuteState {
  muted: boolean = false;
  permanent: boolean = false;
  muted_until: number = 0;
  remaining: number = 0;
  reason: string = '';
  muted_at: number = 0;
  muted_by: number = 0;

  static normalize(raw: ChatMuteState | undefined | null): ChatMuteState {
    const out: ChatMuteState = new ChatMuteState();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.muted = asBool(raw.muted);
    out.permanent = asBool(raw.permanent);
    out.muted_until = asNumber(raw.muted_until, 0);
    out.remaining = asNumber(raw.remaining, 0);
    out.reason = asString(raw.reason);
    out.muted_at = asNumber(raw.muted_at, 0);
    out.muted_by = asNumber(raw.muted_by, 0);
    return out;
  }
}

export class ChatMe {
  id: number = 0;
  nickname: string = '';
  is_admin: boolean = false;
  avatar_seed: string = '';
  muted: boolean = false;
  mute_text: string = '';
  mute: ChatMuteState = new ChatMuteState();

  static normalize(raw: ChatMe | undefined | null): ChatMe {
    const out: ChatMe = new ChatMe();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.id = asNumber(raw.id, 0);
    out.nickname = asString(raw.nickname);
    out.is_admin = asBool(raw.is_admin);
    out.avatar_seed = asString(raw.avatar_seed);
    out.muted = asBool(raw.muted);
    out.mute_text = asString(raw.mute_text);
    out.mute = ChatMuteState.normalize(raw.mute);
    return out;
  }
}

export class ChatRoom {
  room_key: string = '';
  kind: string = '';
  name: string = '';
  avatar_hue: number = 210;
  avatar_initial: string = '';
  avatar_seed: string = '';
  member_count: number = 0;
  unread: number = 0;
  has_mention: boolean = false;
  last_message: string = '';
  last_sender_id: number = 0;
  last_at: number = 0;
  last_id: number = 0;
  pinned: boolean = false;
  online: boolean = false;
  is_online: boolean = false;
  online_count: number = 0;
  peer_id: number = 0;
  peer_nickname: string = '';
  peer_banned: boolean = false;

  static normalize(raw: ChatRoom | undefined | null): ChatRoom {
    const out: ChatRoom = new ChatRoom();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.room_key = asString(raw.room_key);
    out.kind = asString(raw.kind);
    out.name = asString(raw.name);
    out.avatar_hue = asNumber(raw.avatar_hue, 210);
    out.avatar_initial = asString(raw.avatar_initial);
    out.avatar_seed = asString(raw.avatar_seed);
    out.member_count = asNumber(raw.member_count, 0);
    out.unread = asNumber(raw.unread, 0);
    out.has_mention = asBool(raw.has_mention);
    out.last_message = asString(raw.last_message);
    out.last_sender_id = asNumber(raw.last_sender_id, 0);
    out.last_at = asNumber(raw.last_at, 0);
    out.last_id = asNumber(raw.last_id, 0);
    out.pinned = asBool(raw.pinned);
    out.online = asBool(raw.online) || asBool(raw.is_online);
    out.is_online = out.online;
    out.online_count = asNumber(raw.online_count, 0);
    out.peer_id = asNumber(raw.peer_id, 0);
    out.peer_nickname = asString(raw.peer_nickname);
    out.peer_banned = asBool(raw.peer_banned);
    return out;
  }

  isGroup(): boolean {
    return this.kind === 'global' || this.kind === 'tree';
  }

  isDm(): boolean {
    return this.kind === 'dm';
  }
}

export class ChatReply {
  id: number = 0;
  sender_id: number = 0;
  sender_nickname: string = '';
  summary: string = '';
  deleted: boolean = false;
  is_self: boolean = false;

  static normalize(raw: ChatReply | undefined | null): ChatReply {
    const out: ChatReply = new ChatReply();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.id = asNumber(raw.id, 0);
    out.sender_id = asNumber(raw.sender_id, 0);
    out.sender_nickname = asString(raw.sender_nickname);
    out.summary = asString(raw.summary);
    out.deleted = asBool(raw.deleted);
    out.is_self = asBool(raw.is_self);
    return out;
  }
}

export class ChatMessage {
  id: number = 0;
  room_key: string = '';
  sender_id: number = 0;
  sender_nickname: string = '';
  sender_is_admin: boolean = false;
  sender_is_bot: boolean = false;
  sender_avatar_seed: string = '';
  sender_avatar_initial: string = '';
  is_self: boolean = false;
  msg_type: string = 'text';
  content: string = '';
  media_key: string = '';
  media_mime: string = '';
  deleted: boolean = false;
  reply_to_msg_id: number = 0;
  reply: ChatReply | null = null;
  mentions: number[] = [];
  created_at: number = 0;

  static normalize(raw: ChatMessage | undefined | null): ChatMessage {
    const out: ChatMessage = new ChatMessage();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.id = asNumber(raw.id, 0);
    out.room_key = asString(raw.room_key);
    out.sender_id = asNumber(raw.sender_id, 0);
    out.sender_nickname = asString(raw.sender_nickname);
    out.sender_is_admin = asBool(raw.sender_is_admin);
    out.sender_is_bot = asBool(raw.sender_is_bot);
    out.sender_avatar_seed = asString(raw.sender_avatar_seed);
    out.sender_avatar_initial = asString(raw.sender_avatar_initial);
    out.is_self = asBool(raw.is_self);
    out.msg_type = asString(raw.msg_type) === 'image' ? 'image' : 'text';
    out.content = asString(raw.content);
    out.media_key = asString(raw.media_key);
    out.media_mime = asString(raw.media_mime);
    out.deleted = asBool(raw.deleted);
    out.reply_to_msg_id = asNumber(raw.reply_to_msg_id, 0);
    out.reply = raw.reply === undefined || raw.reply === null
      ? null : ChatReply.normalize(raw.reply);
    out.mentions = [];
    for (const item of asArray<number>(raw.mentions)) {
      const n: number = asNumber(item, 0);
      if (n > 0) {
        out.mentions.push(n);
      }
    }
    out.created_at = asNumber(raw.created_at, 0);
    return out;
  }
}

export class ChatMember {
  user_id: number = 0;
  nickname: string = '';
  is_admin: boolean = false;
  /** Gate 16C：总群本地智能助手「星空小助手」（置顶展示，带「助手」徽章）。 */
  is_bot: boolean = false;
  avatar_seed: string = '';
  avatar_initial: string = '';
  online: boolean = false;
  is_online: boolean = false;
  banned: boolean = false;

  static normalize(raw: ChatMember | undefined | null): ChatMember {
    const out: ChatMember = new ChatMember();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.user_id = asNumber(raw.user_id, 0);
    out.nickname = asString(raw.nickname);
    out.is_admin = asBool(raw.is_admin);
    out.is_bot = asBool(raw.is_bot);
    out.avatar_seed = asString(raw.avatar_seed);
    out.avatar_initial = asString(raw.avatar_initial);
    out.online = asBool(raw.online) || asBool(raw.is_online);
    out.is_online = out.online;
    out.banned = asBool(raw.banned);
    return out;
  }
}

export class ChatCard {
  user_id: number = 0;
  nickname: string = '';
  role_label: string = '';
  client_label: string = '';
  online: boolean = false;
  joined_days: number = 1;
  is_self: boolean = false;
  can_dm: boolean = false;
  can_mention: boolean = false;
  avatar_seed: string = '';

  static normalize(raw: ChatCard | undefined | null): ChatCard {
    const out: ChatCard = new ChatCard();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.user_id = asNumber(raw.user_id, 0);
    out.nickname = asString(raw.nickname);
    out.role_label = asString(raw.role_label);
    out.client_label = asString(raw.client_label);
    out.online = asBool(raw.online);
    out.joined_days = asNumber(raw.joined_days, 1);
    out.is_self = asBool(raw.is_self);
    out.can_dm = asBool(raw.can_dm);
    out.can_mention = asBool(raw.can_mention);
    out.avatar_seed = asString(raw.avatar_seed);
    return out;
  }
}

export interface ChatRoomsPayload {
  ok?: boolean;
  msg?: string;
  rooms?: ChatRoom[];
  total_unread?: number;
  emojis?: string[];
  image_max_bytes?: number;
  image_types?: string[];
  me?: ChatMe;
}

export interface ChatMessagesPayload {
  ok?: boolean;
  msg?: string;
  items?: ChatMessage[];
  has_more?: boolean;
  room_key?: string;
}

export interface ChatMembersPayload {
  ok?: boolean;
  msg?: string;
  members?: ChatMember[];
  total?: number;
}

export interface ChatSendPayload {
  ok?: boolean;
  msg?: string;
  code?: string;
  retry_after?: number;
  message?: ChatMessage;
}

export interface ChatCardPayload {
  ok?: boolean;
  msg?: string;
  card?: ChatCard;
}

export interface ChatUploadPayload {
  ok?: boolean;
  msg?: string;
  media_key?: string;
  media_storage?: string;
  media_mime?: string;
  size?: number;
}

/** /ws/chat 下行帧（按 type 区分，字段全部可选，防御式读取）。 */
export interface ChatWsFrame {
  type?: string;
  total?: number;
  total_unread?: number;
  room_key?: string;
  last_read_msg_id?: number;
  user_id?: number;
  online?: boolean;
  online_ids?: number[];
  message?: ChatMessage;
  /** Gate 17A：撤回事件携带的消息 ID（room_key + msg_id，双端彻底删除节点）。 */
  msg_id?: number;
  mute?: ChatMuteState;
  mute_text?: string;
  msg?: string;
  code?: string;
  retry_after?: number;
  reason?: string;
}

/** 会话分页结果。 */
export class ChatMessagePage {
  items: ChatMessage[] = [];
  has_more: boolean = false;
}
