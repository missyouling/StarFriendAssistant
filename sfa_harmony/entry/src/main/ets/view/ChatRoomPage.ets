/**
 * Gate 15A：聊天详情页（WeChat 气泡 + Apple 质感，晴昼 / 暗夜双主题 Token）。
 *
 * - 顶栏：返回、会话名（私聊显示在线/离线小标签，群聊显示人数）、群成员抽屉入口；
 * - 消息流：自己靠右（#0071E3 + 白字），他人靠左（surface 卡片 + 墨色字），群聊显示头像与昵称；
 *   支持文本 / 图片（点击全屏预览）/ 引用摘要 / @提及高亮 / 撤回提示；上滑加载更早；新消息胶囊；
 * - 输入区：多行输入 + Emoji 面板（选完或点空白处收起）+ 图片（仅图片且客户端 5MB 预检）+ 发送；
 *   禁言 / 限频等服务端提示清晰展示且保留已输入内容；
 * - 群成员抽屉：在线优先排序，点击成员名片可 @TA 或发起私聊。
 */
import { promptAction } from '@kit.ArkUI';
import { image } from '@kit.ImageKit';
import { fileIo } from '@kit.CoreFileKit';
import { photoAccessHelper } from '@kit.MediaLibraryKit';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { ChatCard, ChatMe, ChatMember, ChatMessage } from '../model/ChatModels';
import { ChatListener, ChatService } from '../service/ChatService';
import { ChatAvatar } from './ChatAvatar';
import { AppIcon } from './Icons';

function pad2(n: number): string {
  return n < 10 ? '0' + n.toString() : n.toString();
}

function fmtClock(ts: number): string {
  if (ts <= 0) {
    return '';
  }
  const d: Date = new Date(ts * 1000);
  return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
}

function dayStart(ts: number): number {
  const d: Date = new Date(ts * 1000);
  d.setHours(0, 0, 0, 0);
  return Math.floor(d.getTime() / 1000);
}

/** Gate 17A：微信风格时间分隔条文案（今天 HH:mm / 昨天 HH:mm / 更早 MM-dd HH:mm）。 */
function fmtSepTime(ts: number): string {
  const d: Date = new Date(ts * 1000);
  const now: number = Math.floor(Date.now() / 1000);
  const today: number = dayStart(now);
  const day: number = dayStart(ts);
  const hm: string = pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  if (day === today) {
    return hm;
  }
  if (today - day === 86400) {
    return '昨天 ' + hm;
  }
  return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + hm;
}

/** 首条消息或与上一条间隔 ≥ 5 分钟才显示时间分隔条。 */
function needTimeSep(prevAt: number, curAt: number): boolean {
  if (curAt <= 0) {
    return false;
  }
  if (prevAt <= 0) {
    return true;
  }
  return curAt - prevAt >= 300;
}

/** 图片消息气泡：鉴权下载 PixelMap 后显示；失败优雅降级为占位。 */
@Component
struct ChatImageBubble {
  @Prop mediaKey: string = '';
  @State pm: image.PixelMap | null = null;
  @State failed: boolean = false;
  onPreview: (pm: image.PixelMap) => void = (pm: image.PixelMap) => {};

  aboutToAppear(): void {
    this.load();
  }

  private async load(): Promise<void> {
    const res: image.PixelMap | null = await ChatService.loadMedia(this.mediaKey);
    if (res !== null) {
      this.pm = res;
    } else {
      this.failed = true;
    }
  }

  build() {
    if (this.pm !== null) {
      Image(this.pm)
        .width(146)
        .height(146)
        .objectFit(ImageFit.Cover)
        .borderRadius(10)
        .onClick(() => {
          if (this.pm !== null) {
            this.onPreview(this.pm);
          }
        })
    } else {
      Row() {
        Text(this.failed ? '[图片加载失败]' : '正在加载图片…')
          .fontSize(Type.micro)
          .fontColor(Color2.labelTertiary)
      }
      .width(146)
      .height(96)
      .justifyContent(FlexAlign.Center)
      .borderRadius(10)
      .backgroundColor(Color2.raised)
      .border({ width: 1, color: Color2.hairline })
    }
  }
}

@Component
export struct ChatRoomPage {
  @Prop @Watch('onRoomChanged') roomKey: string = '';
  @Prop roomName: string = '';
  @Prop roomKind: string = '';
  @Prop memberCount: number = 0;
  @Prop peerOnline: boolean = false;
  @Prop peerNickname: string = '';
  onBack: () => void = () => {};
  onOpenRoom: (roomKey: string) => void = (roomKey: string) => {};

  @State private messages: ChatMessage[] = [];
  @State private loading: boolean = true;
  @State private loadingMore: boolean = false;
  @State private hasMore: boolean = false;
  @State private draft: string = '';
  @State private emojiOpen: boolean = false;
  @State private membersOpen: boolean = false;
  @State private members: ChatMember[] = [];
  /** Gate 16C：输入 @ 弹出的成员选择列表（置顶星空小助手）。 */
  @State private mentionOpen: boolean = false;
  @State private mentionQuery: string = '';
  @State private card: ChatCard | null = null;
  @State private cardVisible: boolean = false;
  @State private newCount: number = 0;
  @State private muted: boolean = false;
  @State private muteText: string = '';
  @State private sending: boolean = false;
  @State private hint: string = '';
  @State private previewPm: image.PixelMap | null = null;
  @State private emojis: string[] = [];
  @State private myId: number = 0;
  @State private amAdmin: boolean = false;
  @State private nearBottom: boolean = true;
  @State private offlineHint: string = '';
  /** Gate 16B：消息列表区域高度（软键盘弹起 RESIZE 时变化 → 自动锚定底部最新一条）。 */
  @State private listHeight: number = 0;
  /** Gate 17A：助手超频临时提示（仅本人可见，4 秒自动消失，不写入消息列表）。 */
  @State private botNotice: string = '';

  private alive: boolean = true;
  private loadedRoom: string = '';
  private botNoticeTimer: number = -1;
  private scroller: Scroller = new Scroller();
  private initialDone: boolean = false;
  private listener: ChatListener = {
    onRooms: (): void => { this.syncMute(); },
    onMute: (): void => { this.syncMute(); },
    onMessage: (msg: ChatMessage): void => { this.onIncoming(msg); },
    onPresence: (): void => {
      if (this.membersOpen) {
        this.loadMembers();
      }
    },
    onChatError: (msg: string, retryAfter: number): void => {
      this.hint = msg;
      promptAction.showToast({ message: msg, duration: 2200 });
    },
    onMessageDeleted: (msgId: number): void => { this.removeMessage(msgId); },
    onBotNotice: (text: string): void => { this.showBotNotice(text); },
  };

  aboutToAppear(): void {
    this.alive = true;
    ChatService.addListener(this.listener);
    this.emojis = ChatService.getEmojis();
    if (this.emojis.length === 0) {
      this.emojis = ['😀', '😄', '😁', '😂', '🤣', '😊', '😍', '🥰', '😘', '😎', '🤔', '👍',
        '👏', '🙏', '🎉', '🌻', '🌙', '⭐', '✨', '❤️', '🔥'];
    }
    const me: ChatMe = ChatService.getMe();
    this.myId = me.id;
    this.amAdmin = me.is_admin;
    if (this.roomKey.length > 0) {
      this.loadRoom(this.roomKey);
    }
  }

  aboutToDisappear(): void {
    this.alive = false;
    if (this.botNoticeTimer >= 0) {
      clearTimeout(this.botNoticeTimer);
      this.botNoticeTimer = -1;
    }
    ChatService.removeListener(this.listener);
    if (ChatService.getActiveRoom() === this.loadedRoom) {
      ChatService.setActiveRoom('');
    }
  }

  private onRoomChanged(): void {
    if (this.roomKey.length > 0 && this.roomKey !== this.loadedRoom) {
      this.loadRoom(this.roomKey);
    }
  }

  private syncMute(): void {
    const me: ChatMe = ChatService.getMe();
    this.muted = me.muted;
    this.muteText = me.mute_text;
    this.myId = me.id;
    this.amAdmin = me.is_admin;
  }

  private async loadRoom(roomKey: string): Promise<void> {
    this.loadedRoom = roomKey;
    this.loading = true;
    this.loadingMore = false;
    this.hasMore = false;
    this.messages = [];
    this.newCount = 0;
    this.initialDone = false;
    this.hint = '';
    this.offlineHint = '';
    this.emojiOpen = false;
    this.membersOpen = false;
    this.cardVisible = false;
    this.members = [];
    this.mentionOpen = false;
    this.mentionQuery = '';
    this.botNotice = '';
    this.syncMute();
    ChatService.setActiveRoom(roomKey);
    try {
      const page = await ChatService.fetchMessages(roomKey, 0, 30);
      if (!this.alive || this.loadedRoom !== roomKey) {
        return;
      }
      this.messages = page.items;
      this.hasMore = page.has_more;
      this.loading = false;
      this.initialDone = true;
      this.nearBottom = true;
      this.scrollToBottom();
      this.markReadLatest();
      // Gate 16C：群聊会话打开即预取成员列表（@ 提及候选 / 群成员抽屉顶部含星空小助手）
      if (this.roomKind !== 'dm') {
        this.loadMembers();
      }
    } catch (error) {
      if (this.alive && this.loadedRoom === roomKey) {
        this.loading = false;
        this.initialDone = true;
        this.offlineHint = '消息加载失败：' + (error as Error).message;
      }
    }
  }

  private async loadMore(): Promise<void> {
    if (!this.initialDone || this.loadingMore || !this.hasMore || this.messages.length === 0) {
      return;
    }
    const roomKey: string = this.loadedRoom;
    this.loadingMore = true;
    this.nearBottom = false;
    const firstId: number = this.messages[0].id;
    try {
      const page = await ChatService.fetchMessages(roomKey, firstId, 30);
      if (!this.alive || this.loadedRoom !== roomKey) {
        return;
      }
      if (page.items.length > 0) {
        const merged: ChatMessage[] = page.items;
        for (const m of this.messages) {
          merged.push(m);
        }
        this.messages = merged;
      }
      this.hasMore = page.has_more;
    } catch (error) {
      // 加载更早失败不打断当前消息流
    } finally {
      if (this.alive) {
        this.loadingMore = false;
      }
    }
  }

  private appendMessage(msg: ChatMessage): void {
    for (const m of this.messages) {
      if (m.id === msg.id) {
        return;
      }
    }
    const next: ChatMessage[] = [];
    for (const m of this.messages) {
      next.push(m);
    }
    next.push(msg);
    this.messages = next;
  }

  /** Gate 17A：撤回彻底无痕 —— 从消息列表移除该条（不显示占位、头像与昵称）。 */
  private removeMessage(msgId: number): void {
    if (msgId <= 0 || this.messages.length === 0) {
      return;
    }
    let hit: boolean = false;
    const next: ChatMessage[] = [];
    for (const m of this.messages) {
      if (m.id === msgId) {
        hit = true;
      } else {
        next.push(m);
      }
    }
    if (!hit) {
      return;
    }
    this.messages = next;
    if (this.newCount > 0) {
      this.newCount = this.newCount - 1;
      if (this.newCount < 0) {
        this.newCount = 0;
      }
    }
  }

  /** Gate 17A：助手超频临时提示条（4 秒后自动消失，绝不落库、不污染聊天窗口）。 */
  private showBotNotice(text: string): void {
    const body: string = text.trim();
    if (body.length === 0) {
      this.botNotice = '';
      return;
    }
    this.botNotice = body;
    if (this.botNoticeTimer >= 0) {
      clearTimeout(this.botNoticeTimer);
    }
    this.botNoticeTimer = setTimeout(() => {
      this.botNotice = '';
      this.botNoticeTimer = -1;
    }, 4000);
  }

  /** Gate 17A：该位置是否需要时间分隔条（首条或与上一条间隔 ≥ 5 分钟）。 */
  private timeSepOf(index: number): string {
    if (index < 0 || index >= this.messages.length) {
      return '';
    }
    const cur: ChatMessage = this.messages[index];
    const prevAt: number = index > 0 ? this.messages[index - 1].created_at : 0;
    if (!needTimeSep(prevAt, cur.created_at)) {
      return '';
    }
    return fmtSepTime(cur.created_at);
  }

  private onIncoming(msg: ChatMessage): void {
    if (!this.alive || msg.room_key !== this.loadedRoom) {
      return;
    }
    const before: number = this.messages.length;
    this.appendMessage(msg);
    if (this.messages.length === before) {
      return;
    }
    if (msg.is_self || this.nearBottom) {
      this.scrollToBottom();
      if (!msg.is_self) {
        this.markReadLatest();
      }
    } else {
      this.newCount = this.newCount + 1;
    }
  }

  private markReadLatest(): void {
    if (this.messages.length === 0) {
      return;
    }
    const last: number = this.messages[this.messages.length - 1].id;
    ChatService.markRead(this.loadedRoom, last).catch((error: Object) => {
      // 已读上报失败不打断阅读
    });
  }

  private scrollToBottom(): void {
    // Gate 16B：40ms 首帧滚动 + 220ms 二次兜底（覆盖软键盘 RESIZE 动画与消息气泡异步布局），
    // 确保发完消息 / 进入会话 / 键盘弹起后始终紧贴输入栏上方可见。
    setTimeout(() => {
      try {
        this.scroller.scrollEdge(Edge.Bottom);
      } catch (error) {
        // 列表尚未布局完成时忽略
      }
    }, 40);
    setTimeout(() => {
      try {
        this.scroller.scrollEdge(Edge.Bottom);
      } catch (error) {
        // 列表尚未布局完成时忽略
      }
    }, 220);
  }

  /** Gate 16B：列表区域尺寸变化（软键盘弹起 / 收起）时，若原本在底部则重新锚定最新消息。 */
  private onListAreaChange(newHeight: number): void {
    if (newHeight <= 0) {
      return;
    }
    const changed: boolean = this.listHeight > 0 && Math.abs(newHeight - this.listHeight) > 1;
    this.listHeight = newHeight;
    if (changed && (this.nearBottom || this.newCount === 0)) {
      this.scrollToBottom();
    }
  }

  private onScrollToBottomTap(): void {
    this.newCount = 0;
    this.nearBottom = true;
    this.scrollToBottom();
    this.markReadLatest();
  }

  private async sendText(): Promise<void> {
    const text: string = this.draft.trim();
    if (text.length === 0 || this.sending) {
      return;
    }
    this.sending = true;
    try {
      const msg: ChatMessage = await ChatService.sendText(this.loadedRoom, text);
      if (!this.alive) {
        return;
      }
      this.draft = '';
      this.emojiOpen = false;
      this.hint = '';
      this.appendMessage(msg);
      this.nearBottom = true;
      this.scrollToBottom();
    } catch (error) {
      const message: string = (error as Error).message;
      this.hint = message;
      promptAction.showToast({ message: message, duration: 2400 });
    } finally {
      if (this.alive) {
        this.sending = false;
      }
    }
  }

  private async pickImage(): Promise<void> {
    if (this.sending) {
      return;
    }
    let uris: string[] = [];
    try {
      const picker: photoAccessHelper.PhotoViewPicker = new photoAccessHelper.PhotoViewPicker();
      const options: photoAccessHelper.PhotoSelectOptions = new photoAccessHelper.PhotoSelectOptions();
      options.MIMEType = photoAccessHelper.PhotoViewMIMETypes.IMAGE_TYPE;
      options.maxSelectNumber = 1;
      const result: photoAccessHelper.PhotoSelectResult = await picker.select(options);
      if (result.photoUris !== undefined && result.photoUris !== null) {
        uris = result.photoUris;
      }
    } catch (error) {
      return;
    }
    if (uris.length === 0) {
      return;
    }
    const uri: string = uris[0];
    let buffer: ArrayBuffer | null = null;
    try {
      const file: fileIo.File = fileIo.openSync(uri, fileIo.OpenMode.READ_ONLY);
      try {
        const stat: fileIo.Stat = fileIo.statSync(file.fd);
        const size: number = stat.size;
        if (size <= 0) {
          promptAction.showToast({ message: '图片内容为空', duration: 1800 });
          return;
        }
        if (size > ChatService.getImageMaxBytes()) {
          const mb: number = Math.max(1, Math.floor(ChatService.getImageMaxBytes() / (1024 * 1024)));
          promptAction.showToast({ message: '图片不能超过 ' + mb.toString() + 'MB', duration: 2200 });
          return;
        }
        const data: ArrayBuffer = new ArrayBuffer(size);
        fileIo.readSync(file.fd, data);
        buffer = data;
      } finally {
        fileIo.closeSync(file);
      }
    } catch (error) {
      promptAction.showToast({ message: '读取图片失败，请重试', duration: 2000 });
      return;
    }
    if (buffer === null) {
      return;
    }
    this.sending = true;
    this.hint = '';
    try {
      const filename: string = 'photo_' + Date.now().toString() + '.jpg';
      const msg: ChatMessage = await ChatService.sendImage(this.loadedRoom, buffer, filename, 'image/jpeg');
      if (!this.alive) {
        return;
      }
      this.emojiOpen = false;
      this.appendMessage(msg);
      this.nearBottom = true;
      this.scrollToBottom();
    } catch (error) {
      const message: string = (error as Error).message;
      this.hint = message;
      promptAction.showToast({ message: message, duration: 2400 });
    } finally {
      if (this.alive) {
        this.sending = false;
      }
    }
  }

  /** Gate 16C：输入 @ 时实时刷新候选成员（星空小助手置顶，其次在线优先）。 */
  private updateMention(value: string): void {
    if (this.roomKind === 'dm') {
      this.mentionOpen = false;
      return;
    }
    const at: number = value.lastIndexOf('@');
    if (at < 0) {
      this.mentionOpen = false;
      return;
    }
    const tail: string = value.substring(at + 1);
    if (tail.indexOf(' ') >= 0 || tail.indexOf('\n') >= 0 || tail.length > 16) {
      this.mentionOpen = false;
      return;
    }
    this.mentionQuery = tail;
    this.mentionOpen = true;
    if (this.members.length === 0) {
      this.loadMembers();
    }
  }

  private mentionList(): ChatMember[] {
    const kw: string = this.mentionQuery.trim().toLowerCase();
    const out: ChatMember[] = [];
    for (const m of this.members) {
      if (m.banned) {
        continue;
      }
      if (kw.length > 0 && m.nickname.toLowerCase().indexOf(kw) < 0) {
        continue;
      }
      out.push(m);
    }
    out.sort((a: ChatMember, b: ChatMember): number => {
      if (a.is_bot !== b.is_bot) {
        return a.is_bot ? -1 : 1;
      }
      if (a.online !== b.online) {
        return a.online ? -1 : 1;
      }
      if (a.is_admin !== b.is_admin) {
        return a.is_admin ? -1 : 1;
      }
      return a.user_id - b.user_id;
    });
    return out.slice(0, 8);
  }

  private insertMentionMember(member: ChatMember): void {
    const at: number = this.draft.lastIndexOf('@');
    const head: string = at >= 0 ? this.draft.substring(0, at) : this.draft;
    this.draft = head + '@' + member.nickname + ' ';
    this.mentionOpen = false;
    this.mentionQuery = '';
  }

  private async loadMembers(): Promise<void> {
    try {
      const list: ChatMember[] = await ChatService.fetchMembers(this.loadedRoom);
      if (this.alive) {
        this.members = list;
      }
    } catch (error) {
      if (this.alive) {
        this.members = [];
      }
    }
  }

  private openMembers(): void {
    this.emojiOpen = false;
    this.cardVisible = false;
    this.membersOpen = true;
    this.loadMembers();
  }

  private async openCard(member: ChatMember): Promise<void> {
    try {
      const card: ChatCard | null = await ChatService.fetchCard(member.user_id, this.loadedRoom);
      if (!this.alive) {
        return;
      }
      if (card !== null) {
        this.card = card;
      } else {
        const fallback: ChatCard = new ChatCard();
        fallback.user_id = member.user_id;
        fallback.nickname = member.nickname;
        fallback.online = member.online;
        fallback.avatar_seed = member.avatar_seed;
        fallback.role_label = member.is_admin ? '管理员' : '普通用户';
        this.card = fallback;
      }
      this.cardVisible = true;
    } catch (error) {
      promptAction.showToast({ message: '获取成员资料失败', duration: 1800 });
    }
  }

  private mentionFromCard(): void {
    const c: ChatCard | null = this.card;
    if (c === null) {
      return;
    }
    this.cardVisible = false;
    this.membersOpen = false;
    this.draft = this.draft + '@' + c.nickname + ' ';
  }

  private dmFromCard(): void {
    const c: ChatCard | null = this.card;
    if (c === null) {
      return;
    }
    let targetKey: string = '';
    if (this.amAdmin) {
      targetKey = 'dm:' + c.user_id.toString();
    } else {
      const rooms = ChatService.getRooms();
      for (const r of rooms) {
        if (r.kind === 'dm' && r.peer_id === c.user_id) {
          targetKey = r.room_key;
          break;
        }
      }
    }
    if (targetKey.length === 0) {
      this.cardVisible = false;
      promptAction.showToast({ message: '当前仅支持与管理员私聊', duration: 2000 });
      return;
    }
    this.cardVisible = false;
    this.membersOpen = false;
    this.onOpenRoom(targetKey);
  }

  private mentionMe(msg: ChatMessage): boolean {
    if (msg.is_self || msg.mentions.length === 0 || this.myId <= 0) {
      return false;
    }
    return msg.mentions.includes(this.myId);
  }

  private metaText(): string {
    if (this.roomKind === 'dm') {
      return this.peerOnline ? '在线' : '离线';
    }
    return this.memberCount.toString() + ' 人';
  }

  @Builder
  MessageRow(msg: ChatMessage) {
    if (msg.deleted) {
      Row() {
        Text('该消息已撤回')
          .fontSize(Type.micro)
          .fontColor(Color2.labelTertiary)
          .padding({ left: 10, right: 10, top: 3, bottom: 3 })
          .borderRadius(Radius.badge)
          .backgroundColor(Color2.raised)
      }
      .width('100%')
      .justifyContent(FlexAlign.Center)
      .padding({ top: 4, bottom: 4 })
    } else {
      Row({ space: Space.x2 }) {
        if (!msg.is_self) {
          ChatAvatar({ seed: msg.sender_avatar_seed, name: msg.sender_nickname, avatarSize: 36 })
        }
        Column({ space: 3 }) {
          if (!msg.is_self && this.roomKind !== 'dm') {
            Text(msg.sender_is_bot
              ? msg.sender_nickname + ' · 助手'
              : (msg.sender_avatar_initial.length > 0 && msg.sender_is_admin
                ? msg.sender_nickname + ' · 管理员' : msg.sender_nickname))
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
              .maxLines(1)
              .textOverflow({ overflow: TextOverflow.Ellipsis })
          } else if (!msg.is_self && this.roomKind === 'dm') {
            Text(msg.sender_nickname)
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
          }
          Column({ space: 4 }) {
            if (msg.reply !== null) {
              Text('回复 ' + msg.reply.sender_nickname + '：' + msg.reply.summary)
                .fontSize(Type.micro)
                .fontColor(msg.is_self ? '#E6F0FF' : Color2.accent)
                .maxLines(2)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
            }
            if (msg.msg_type === 'image') {
              ChatImageBubble({
                mediaKey: msg.media_key,
                onPreview: (pm: image.PixelMap): void => {
                  this.previewPm = pm;
                },
              })
            } else {
              Text(msg.content)
                .fontSize(Type.body)
                .lineHeight(21)
                .fontColor(msg.is_self ? '#FFFFFF' : Color2.label)
            }
            if (this.mentionMe(msg)) {
              Text('@ 提到了你')
                .fontSize(Type.micro)
                .fontColor(msg.is_self ? '#E6F0FF' : Color2.accent)
            }
          }
          .alignItems(HorizontalAlign.Start)
          .padding({ left: 14, right: 14, top: 10, bottom: 10 })
          .borderRadius({
            topLeft: msg.is_self ? 16 : 6,
            topRight: msg.is_self ? 6 : 16,
            bottomLeft: 16,
            bottomRight: 16,
          })
          .backgroundColor(msg.is_self ? Color2.accentFill : Color2.surface)
          .border({
            width: 1,
            color: msg.is_self ? Color2.accentFill
              : (this.mentionMe(msg) ? Color2.accent : Color2.hairline),
          })
        }
        .alignItems(msg.is_self ? HorizontalAlign.End : HorizontalAlign.Start)
        .constraintSize({ maxWidth: '72%' })

        if (msg.is_self) {
          ChatAvatar({ seed: msg.sender_avatar_seed, name: msg.sender_nickname, avatarSize: 36 })
        }
      }
      .width('100%')
      .justifyContent(msg.is_self ? FlexAlign.End : FlexAlign.Start)
      .alignItems(VerticalAlign.Top)
      .padding({ top: 3, bottom: 3 })
    }
  }

  @Builder
  MembersDrawer() {
    Stack({ alignContent: Alignment.End }) {
      Column()
        .width('100%')
        .height('100%')
        .backgroundColor(Color2.scrim)
        .onClick(() => {
          this.membersOpen = false;
        })
      Column() {
        Row({ space: Space.x2 }) {
          Text('群成员')
            .fontSize(Type.body)
            .fontWeight(FontWeight.Medium)
            .fontColor(Color2.label)
            .layoutWeight(1)
          Text(this.members.length.toString() + ' 人')
            .fontSize(Type.caption)
            .fontColor(Color2.labelTertiary)
          Text('关闭')
            .fontSize(Type.caption)
            .fontColor(Color2.accent)
            .padding({ left: 8, right: 4, top: 4, bottom: 4 })
            .onClick(() => {
              this.membersOpen = false;
            })
        }
        .width('100%')
        .padding({ left: Space.x4, right: Space.x3, top: Space.x4, bottom: Space.x3 })

        Divider().color(Color2.separator)

        if (this.members.length === 0) {
          Text('正在读取成员…')
            .fontSize(Type.caption)
            .fontColor(Color2.labelTertiary)
            .padding(Space.x6)
        } else {
          List({ space: 2 }) {
            ForEach(this.members, (member: ChatMember) => {
              ListItem() {
                Row({ space: Space.x2 }) {
                  ChatAvatar({
                    seed: member.avatar_seed,
                    name: member.nickname,
                    avatarSize: 32,
                    showOnline: true,
                    online: member.online,
                  })
                  Text(member.nickname)
                    .fontSize(Type.caption)
                    .fontColor(member.online ? Color2.label : Color2.labelSecondary)
                    .maxLines(1)
                    .textOverflow({ overflow: TextOverflow.Ellipsis })
                    .layoutWeight(1)
                  if (member.is_bot) {
                    Text('助手')
                      .fontSize(Type.micro)
                      .fontColor(Color2.accent)
                      .padding({ left: 6, right: 6, top: 1, bottom: 1 })
                      .borderRadius(Radius.badge)
                      .backgroundColor(Color2.accentSoft)
                  } else if (member.is_admin) {
                    Text('管理员')
                      .fontSize(Type.micro)
                      .fontColor(Color2.accent)
                      .padding({ left: 6, right: 6, top: 1, bottom: 1 })
                      .borderRadius(Radius.badge)
                      .backgroundColor(Color2.accentSoft)
                  }
                  Circle()
                    .width(8)
                    .height(8)
                    .fill(member.online ? Color2.ok : Color2.labelTertiary)
                }
                .width('100%')
                .padding({ left: Space.x3, right: Space.x3, top: 8, bottom: 8 })
                .borderRadius(Radius.field)
                .onClick(() => {
                  if (member.is_bot) {
                    // Gate 16C：点击助手成员直接插入 @星空小助手
                    this.draft = (this.draft.length > 0 && !this.draft.endsWith(' ')
                      ? this.draft + ' ' : this.draft) + '@' + member.nickname + ' ';
                    this.membersOpen = false;
                    return;
                  }
                  this.openCard(member);
                })
              }
            }, (member: ChatMember) => member.user_id.toString())
          }
          .width('100%')
          .layoutWeight(1)
          .padding({ left: Space.x2, right: Space.x2, top: Space.x2, bottom: Space.x4 })
          .scrollBar(BarState.Off)
        }
      }
      .width('78%')
      .height('100%')
      .backgroundColor(Color2.surface)
      .borderRadius({ topLeft: Radius.card, bottomLeft: Radius.card })
      .shadow({ radius: 24, color: '#33000000', offsetX: -4, offsetY: 0 })
    }
    .width('100%')
    .height('100%')
  }

  @Builder
  CardModal() {
    Stack({ alignContent: Alignment.Center }) {
      Column()
        .width('100%')
        .height('100%')
        .backgroundColor(Color2.scrim)
        .onClick(() => {
          this.cardVisible = false;
        })
      if (this.card !== null) {
        Column({ space: Space.x3 }) {
          ChatAvatar({
            seed: this.card.avatar_seed,
            name: this.card.nickname,
            avatarSize: 60,
            showOnline: true,
            online: this.card.online,
          })
          Text(this.card.nickname)
            .fontSize(Type.title)
            .fontWeight(FontWeight.Medium)
            .fontColor(Color2.label)
          Row({ space: Space.x2 }) {
            Text(this.card.role_label.length > 0 ? this.card.role_label : '普通用户')
              .fontSize(Type.micro)
              .fontColor(Color2.accent)
              .padding({ left: 8, right: 8, top: 3, bottom: 3 })
              .borderRadius(Radius.badge)
              .backgroundColor(Color2.accentSoft)
            Text(this.card.online ? '在线' : '离线')
              .fontSize(Type.micro)
              .fontColor(this.card.online ? Color2.ok : Color2.labelTertiary)
              .padding({ left: 8, right: 8, top: 3, bottom: 3 })
              .borderRadius(Radius.badge)
              .backgroundColor(Color2.raised)
            if (this.card.client_label.length > 0) {
              Text(this.card.client_label)
                .fontSize(Type.micro)
                .fontColor(Color2.labelSecondary)
                .padding({ left: 8, right: 8, top: 3, bottom: 3 })
                .borderRadius(Radius.badge)
                .backgroundColor(Color2.raised)
            }
          }
          Text('加入星空花园 ' + this.card.joined_days.toString() + ' 天')
            .fontSize(Type.caption)
            .fontColor(Color2.labelSecondary)
          Row({ space: Space.x2 }) {
            if (this.card.can_mention && this.roomKind !== 'dm') {
              Button({ type: ButtonType.Capsule }) {
                Text('@TA')
                  .fontSize(Type.caption)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(Color2.label)
              }
              .height(36)
              .layoutWeight(1)
              .backgroundColor(Color2.raised)
              .onClick(() => {
                this.mentionFromCard();
              })
            }
            if (this.card.can_dm) {
              Button({ type: ButtonType.Capsule }) {
                Text('私聊')
                  .fontSize(Type.caption)
                  .fontWeight(FontWeight.Medium)
                  .fontColor('#FFFFFF')
              }
              .height(36)
              .layoutWeight(1)
              .backgroundColor(Color2.accentFill)
              .onClick(() => {
                this.dmFromCard();
              })
            }
          }
          .width('100%')

          Text('关闭')
            .fontSize(Type.caption)
            .fontColor(Color2.labelTertiary)
            .padding({ top: 4, bottom: 4, left: 12, right: 12 })
            .onClick(() => {
              this.cardVisible = false;
            })
        }
        .width('80%')
        .padding(Space.x4)
        .borderRadius(Radius.card)
        .backgroundColor(Color2.surface)
        .border({ width: 1, color: Color2.hairline })
        .shadow({ radius: 28, color: '#40000000', offsetX: 0, offsetY: 8 })
      }
    }
    .width('100%')
    .height('100%')
  }

  /** Gate 16C：输入 @ 弹出的成员选择列表（星空小助手置顶，带「助手」徽章与专属头像）。 */
  @Builder
  MentionBar() {
    List({ space: Space.x2 }) {
      ForEach(this.mentionList(), (member: ChatMember) => {
        ListItem() {
          Row({ space: 5 }) {
            ChatAvatar({
              seed: member.avatar_seed,
              name: member.nickname,
              avatarSize: 22,
              showOnline: false,
              online: member.online,
            })
            Text(member.nickname)
              .fontSize(Type.caption)
              .fontColor(Color2.label)
              .maxLines(1)
            if (member.is_bot) {
              Text('助手')
                .fontSize(Type.micro)
                .fontColor(Color2.accent)
                .padding({ left: 5, right: 5, top: 1, bottom: 1 })
                .borderRadius(Radius.badge)
                .backgroundColor(Color2.accentSoft)
            } else if (member.is_admin) {
              Text('管理员')
                .fontSize(Type.micro)
                .fontColor(Color2.accent)
                .padding({ left: 5, right: 5, top: 1, bottom: 1 })
                .borderRadius(Radius.badge)
                .backgroundColor(Color2.accentSoft)
            }
          }
          .padding({ left: 8, right: 8, top: 5, bottom: 5 })
          .borderRadius(Radius.pill)
          .backgroundColor(Color2.raised)
          .border({ width: 1, color: Color2.hairline })
          .onClick(() => {
            this.insertMentionMember(member);
          })
        }
      }, (member: ChatMember) => 'mention-' + member.user_id.toString())
    }
    .listDirection(Axis.Horizontal)
    .width('100%')
    .height(38)
    .scrollBar(BarState.Off)
  }

  @Builder
  EmojiPanel() {
    Flex({ wrap: FlexWrap.Wrap }) {
      ForEach(this.emojis, (emoji: string) => {
        Text(emoji)
          .fontSize(22)
          .width(40)
          .height(40)
          .textAlign(TextAlign.Center)
          .onClick(() => {
            this.draft = this.draft + emoji;
            this.emojiOpen = false;
          })
      }, (emoji: string, index: number) => emoji + '-' + index.toString())
    }
    .width('100%')
    .padding({ left: Space.x2, right: Space.x2, top: Space.x2, bottom: Space.x2 })
    .borderRadius(Radius.field)
    .backgroundColor(Color2.raised)
    .border({ width: 1, color: Color2.hairline })
  }

  build() {
    Stack() {
      Column() {
        // 顶栏
        Row({ space: Space.x2 }) {
          Row() {
            AppIcon({ kind: 'arrowLeft', iconSize: 20, color: Color2.label })
          }
          .width(36)
          .height(36)
          .justifyContent(FlexAlign.Center)
          .borderRadius(Radius.field)
          .onClick(() => {
            this.onBack();
          })
          .accessibilityText('返回会话列表')

          Column({ space: 1 }) {
            Text(this.roomName.length > 0 ? this.roomName : '会话')
              .fontSize(Type.body)
              .fontWeight(FontWeight.Medium)
              .fontColor(Color2.label)
              .maxLines(1)
              .textOverflow({ overflow: TextOverflow.Ellipsis })
            Row({ space: 4 }) {
              if (this.roomKind === 'dm') {
                Circle()
                  .width(6)
                  .height(6)
                  .fill(this.peerOnline ? Color2.ok : Color2.labelTertiary)
              }
              Text(this.metaText())
                .fontSize(Type.micro)
                .fontColor(this.roomKind === 'dm' && this.peerOnline
                  ? Color2.ok : Color2.labelTertiary)
            }
          }
          .alignItems(HorizontalAlign.Start)
          .layoutWeight(1)

          if (this.roomKind !== 'dm') {
            Text('成员')
              .fontSize(Type.caption)
              .fontColor(Color2.accent)
              .padding({ left: 10, right: 10, top: 6, bottom: 6 })
              .borderRadius(Radius.pill)
              .backgroundColor(Color2.accentSoft)
              .onClick(() => {
                this.openMembers();
              })
              .accessibilityText('查看群成员')
          }
        }
        .width('100%')
        .padding({ left: Space.x2, right: Space.x3, top: Space.x2, bottom: Space.x2 })

        // Gate 15B：顶栏底边 0.5vp 细分隔线
        Divider().strokeWidth(0.5).color(Color2.separator)

        // 消息流
        Stack({ alignContent: Alignment.Bottom }) {
          if (this.loading) {
            Column() {
              Text('正在读取消息…')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
            }
            .width('100%')
            .height('100%')
            .justifyContent(FlexAlign.Center)
          } else if (this.messages.length === 0) {
            Column({ space: Space.x2 }) {
              Text(this.offlineHint.length > 0 ? this.offlineHint : '还没有消息，来打个招呼吧')
                .fontSize(Type.caption)
                .fontColor(Color2.labelSecondary)
                .textAlign(TextAlign.Center)
            }
            .width('100%')
            .height('100%')
            .justifyContent(FlexAlign.Center)
            .padding(Space.x6)
          } else {
            List({ space: 4, scroller: this.scroller }) {
              if (this.hasMore) {
                ListItem() {
                  Row() {
                    Text(this.loadingMore ? '正在加载更早消息…' : '上滑加载更早消息')
                      .fontSize(Type.micro)
                      .fontColor(Color2.labelTertiary)
                  }
                  .width('100%')
                  .justifyContent(FlexAlign.Center)
                  .padding({ top: 6, bottom: 6 })
                }
              }
              ForEach(this.messages, (msg: ChatMessage, index: number) => {
                ListItem() {
                  Column() {
                    if (this.timeSepOf(index).length > 0) {
                      Text(this.timeSepOf(index))
                        .fontSize(Type.micro)
                        .fontColor(Color2.labelTertiary)
                        .padding({ left: 10, right: 10, top: 3, bottom: 3 })
                        .borderRadius(Radius.badge)
                        .backgroundColor(Color2.raised)
                        .margin({ top: 8, bottom: 6 })
                    }
                    this.MessageRow(msg)
                  }
                  .width('100%')
                  .alignItems(HorizontalAlign.Center)
                }
              }, (msg: ChatMessage) => msg.id.toString() + '-' + msg.msg_type)
            }
            .width('100%')
            .height('100%')
            .padding({ left: Space.x3, right: Space.x3, top: Space.x2, bottom: Space.x4 })
            .scrollBar(BarState.Off)
            .onReachStart(() => {
              this.loadMore();
            })
            .onReachEnd(() => {
              this.nearBottom = true;
              if (this.newCount > 0) {
                this.newCount = 0;
              }
            })
            .onClick(() => {
              if (this.emojiOpen) {
                this.emojiOpen = false;
              }
            })
          }

          if (this.newCount > 0) {
            Text('↓ ' + this.newCount.toString() + ' 条新消息')
              .fontSize(Type.caption)
              .fontWeight(FontWeight.Medium)
              .fontColor('#FFFFFF')
              .padding({ left: 14, right: 14, top: 7, bottom: 7 })
              .borderRadius(Radius.pill)
              .backgroundColor(Color2.accentFill)
              .margin({ bottom: Space.x3 })
              .onClick(() => {
                this.onScrollToBottomTap();
              })
          }
        }
        .width('100%')
        .layoutWeight(1)
        .backgroundColor(Color2.canvas)
        .onAreaChange((oldValue: Area, newValue: Area): void => {
          this.onListAreaChange(Number(newValue.height));
        })

        // 输入区
        if (this.muted) {
          Row() {
            Text(this.muteText.length > 0 ? this.muteText : '你已被管理员禁言，暂时无法发言')
              .fontSize(Type.caption)
              .fontColor(Color2.danger)
              .textAlign(TextAlign.Center)
              .layoutWeight(1)
          }
          .width('100%')
          .padding(Space.x3)
          .backgroundColor(Color2.dangerSoft)
          .expandSafeArea([SafeAreaType.SYSTEM], [SafeAreaEdge.BOTTOM])
        } else {
          Column({ space: Space.x2 }) {
            if (this.botNotice.length > 0) {
              Text(this.botNotice)
                .fontSize(Type.micro)
                .fontColor(Color2.label)
                .width('100%')
                .textAlign(TextAlign.Center)
                .padding({ left: 12, right: 12, top: 7, bottom: 7 })
                .borderRadius(Radius.badge)
                .backgroundColor(Color2.accentSoft)
            }
            if (this.mentionOpen && this.mentionList().length > 0) {
              this.MentionBar()
            }
            if (this.offlineHint.length > 0 && this.messages.length > 0) {
              Text(this.offlineHint)
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
                .width('100%')
            }
            if (this.hint.length > 0) {
              Text(this.hint)
                .fontSize(Type.micro)
                .fontColor(Color2.danger)
                .width('100%')
            }
            Row({ space: Space.x2 }) {
              // Gate 15B：单色线性矢量表情图标（替换彩色系统 Emoji）
              Row() {
                AppIcon({
                  kind: this.emojiOpen ? 'keyboard' : 'smile',
                  iconSize: 22,
                  color: Color2.labelSecondary,
                })
              }
              .width(36)
              .height(36)
              .justifyContent(FlexAlign.Center)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.raised)
              .onClick(() => {
                this.emojiOpen = !this.emojiOpen;
              })
              .accessibilityText('表情面板')

              TextArea({ text: this.draft, placeholder: '发消息…' })
                .fontSize(Type.body)
                .fontColor(Color2.label)
                .placeholderColor(Color2.labelTertiary)
                .backgroundColor(Color2.raised)
                .borderRadius(Radius.field)
                .border({ width: 1, color: Color2.hairline })
                .constraintSize({ minHeight: 40, maxHeight: 110 })
                .maxLength(2000)
                .layoutWeight(1)
                .onChange((value: string) => {
                  this.draft = value;
                  this.updateMention(value);
                })
                .onFocus(() => {
                  if (this.emojiOpen) {
                    this.emojiOpen = false;
                  }
                })

              // Gate 15B：单色线性矢量相册图标（替换彩色系统 Emoji）
              Row() {
                AppIcon({ kind: 'image', iconSize: 22, color: Color2.labelSecondary })
              }
              .width(36)
              .height(36)
              .justifyContent(FlexAlign.Center)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.raised)
              .onClick(() => {
                this.pickImage();
              })
              .accessibilityText('发送图片')

              // Gate 15B：发送胶囊 —— 空输入淡灰禁用态 / 有内容亮起 Apple 主蓝 #0071E3 白字
              Button({ type: ButtonType.Capsule }) {
                Text(this.sending ? '…' : '发送')
                  .fontSize(Type.caption)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(this.draft.trim().length > 0 && !this.sending
                    ? '#FFFFFF' : Color2.labelTertiary)
              }
              .height(38)
              .padding({ left: 14, right: 14 })
              .backgroundColor(this.draft.trim().length > 0 && !this.sending
                ? Color2.accentFill : Color2.raised)
              .enabled(this.draft.trim().length > 0 && !this.sending)
              .onClick(() => {
                this.sendText();
              })
            }
            .width('100%')
            .alignItems(VerticalAlign.Bottom)

            if (this.emojiOpen) {
              this.EmojiPanel()
            }
          }
          .width('100%')
          .padding({ left: Space.x3, right: Space.x3, top: Space.x2, bottom: Space.x3 })
          .backgroundColor(Color2.surface)
          // Gate 15B：0.5vp 细分隔线 + 输入栏延伸覆盖底部安全区（详情页隐藏底栏后直接贴底）
          .border({ width: { top: 0.5 }, color: Color2.separator })
          .expandSafeArea([SafeAreaType.SYSTEM], [SafeAreaEdge.BOTTOM])
        }
      }
      .width('100%')
      .height('100%')
      .backgroundColor(Color2.canvas)

      if (this.membersOpen) {
        this.MembersDrawer()
      }
      if (this.cardVisible) {
        this.CardModal()
      }
      if (this.previewPm !== null) {
        Stack({ alignContent: Alignment.Center }) {
          Column()
            .width('100%')
            .height('100%')
            .backgroundColor('#EE000000')
            .onClick(() => {
              this.previewPm = null;
            })
          Image(this.previewPm)
            .width('100%')
            .height('88%')
            .objectFit(ImageFit.Contain)
            .onClick(() => {
              this.previewPm = null;
            })
        }
        .width('100%')
        .height('100%')
      }
    }
    .width('100%')
    .height('100%')
  }
}
