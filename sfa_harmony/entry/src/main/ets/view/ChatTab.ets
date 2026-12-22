/**
 * Gate 15A：聊天 Tab（微信风格会话列表 + Apple 视觉规范，双主题 Token）。
 *
 * - 顶部栏：标题「聊天」+ 右侧轻量化连接状态点（绿=已连接 / 橙=重连中）；圆角搜索框实时过滤；
 * - 群聊分区（置顶）：星空交流总群 / 裂变小群；花友列表（私聊）：在线优先、离线靠后并显示绿点；
 * - 支持下拉刷新；点击群聊 / 花友进入 ChatRoomPage；底部 Tab 未读角标由 ChatService 写入 AppStorage。
 * - 首次进入时温和申请通知权限（拒绝不阻塞聊天与隧道）。
 */
import { Color2, Type, Radius, Space } from '../common/Theme';
import { ChatMe, ChatRoom } from '../model/ChatModels';
import { ChatListener, ChatService, KEY_CHAT_OPEN_ROOM } from '../service/ChatService';
import { ChatNotifier } from '../service/ChatNotifier';
import { AppLifecycle } from '../service/AppLifecycle';
import { ChatAvatar, ChatSectionHint, UnreadBadge } from './ChatAvatar';
import { AppIcon } from './Icons';
import { ChatRoomPage } from './ChatRoomPage';

/** AppStorage key：当前打开的会话（Index 系统返回键据此关闭详情页）。 */
export const KEY_CHAT_ACTIVE_ROOM: string = 'sfa_chat_active_room';

function pad2(n: number): string {
  return n < 10 ? '0' + n.toString() : n.toString();
}

function fmtRoomTime(ts: number): string {
  if (ts <= 0) {
    return '';
  }
  const now: Date = new Date();
  const d: Date = new Date(ts * 1000);
  const sameDay: boolean = now.getFullYear() === d.getFullYear()
    && now.getMonth() === d.getMonth() && now.getDate() === d.getDate();
  if (sameDay) {
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  const yest: Date = new Date(now.getTime() - 86400000);
  if (yest.getFullYear() === d.getFullYear() && yest.getMonth() === d.getMonth()
    && yest.getDate() === d.getDate()) {
    return '昨天';
  }
  if (now.getFullYear() === d.getFullYear()) {
    return (d.getMonth() + 1).toString() + '/' + d.getDate().toString();
  }
  return d.getFullYear().toString() + '/' + (d.getMonth() + 1).toString() + '/'
    + d.getDate().toString();
}

@Component
export struct ChatTab {
  @StorageProp(KEY_CHAT_ACTIVE_ROOM) @Watch('onActiveRoomChanged') activeRoomKey: string = '';
  @StorageProp(KEY_CHAT_OPEN_ROOM) @Watch('onOpenRoomRequested') openRoomKey: string = '';
  @State private rooms: ChatRoom[] = [];
  @State private me: ChatMe = new ChatMe();
  @State private wsState: string = 'off';
  @State private search: string = '';
  @State private refreshing: boolean = false;
  @State private booted: boolean = false;

  private alive: boolean = true;
  private listener: ChatListener = {
    onRooms: (): void => { this.refreshView(); },
    onState: (): void => { this.wsState = ChatService.getWsState(); },
    onMute: (): void => { this.refreshView(); },
    onPresence: (): void => { this.refreshView(); },
  };
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground && this.alive && ChatService.isStarted()) {
      ChatService.refreshRooms().then(() => { this.refreshView(); }).catch((error: Object) => {
        // 回前台刷新失败保持现状
      });
    }
  };

  aboutToAppear(): void {
    this.alive = true;
    ChatService.addListener(this.listener);
    AppLifecycle.on(this.lifecycle);
    this.refreshView();
    // 首次进入聊天 Tab：温和申请通知权限（用户拒绝不影响聊天与隧道）
    ChatNotifier.ensurePermission();
    ChatService.start().then(() => {
      if (this.alive) {
        this.refreshView();
      }
    }).catch((error: Object) => {
      // 未绑定 / 离线：保持空列表，待绑定后由 Index 唤醒
    });
    const pending: string = AppStorage.get<string>(KEY_CHAT_OPEN_ROOM) ?? '';
    if (pending.length > 0) {
      this.openRoom(pending);
    }
  }

  aboutToDisappear(): void {
    this.alive = false;
    ChatService.removeListener(this.listener);
    AppLifecycle.off(this.lifecycle);
  }

  private refreshView(): void {
    if (!this.alive) {
      return;
    }
    this.rooms = ChatService.getRooms();
    this.me = ChatService.getMe();
    this.wsState = ChatService.getWsState();
    this.booted = true;
  }

  private onOpenRoomRequested(): void {
    const key: string = this.openRoomKey;
    if (key.length > 0) {
      this.openRoom(key);
      AppStorage.setOrCreate(KEY_CHAT_OPEN_ROOM, '');
    }
  }

  private onActiveRoomChanged(): void {
    // 由外部（通知跳转 / 系统返回）改变当前会话时保持服务层同步
    ChatService.setActiveRoom(this.activeRoomKey);
  }

  private openRoom(roomKey: string): void {
    if (roomKey.length === 0) {
      return;
    }
    ChatService.setActiveRoom(roomKey);
    AppStorage.setOrCreate(KEY_CHAT_ACTIVE_ROOM, roomKey);
  }

  private closeRoom(): void {
    ChatService.setActiveRoom('');
    AppStorage.setOrCreate(KEY_CHAT_ACTIVE_ROOM, '');
  }

  /** 会话列表：群聊分区在前（保持服务端置顶顺序），花友私聊在线优先、离线靠后。 */
  private visibleRooms(): ChatRoom[] {
    const kw: string = this.search.trim().toLowerCase();
    const all: ChatRoom[] = this.rooms;
    const groups: ChatRoom[] = [];
    const dms: ChatRoom[] = [];
    for (const room of all) {
      if (room.peer_banned) {
        continue;
      }
      if (kw.length > 0) {
        const hay: string = (room.name + ' ' + room.peer_nickname).toLowerCase();
        if (hay.indexOf(kw) < 0) {
          continue;
        }
      }
      if (room.isDm()) {
        dms.push(room);
      } else {
        groups.push(room);
      }
    }
    dms.sort((a: ChatRoom, b: ChatRoom): number => {
      const ao: number = a.online ? 0 : 1;
      const bo: number = b.online ? 0 : 1;
      if (ao !== bo) {
        return ao - bo;
      }
      return b.last_at - a.last_at;
    });
    const out: ChatRoom[] = [];
    for (const g of groups) {
      out.push(g);
    }
    for (const d of dms) {
      out.push(d);
    }
    return out;
  }

  private groupRooms(): ChatRoom[] {
    const out: ChatRoom[] = [];
    for (const r of this.visibleRooms()) {
      if (!r.isDm()) {
        out.push(r);
      }
    }
    return out;
  }

  private dmRooms(): ChatRoom[] {
    const out: ChatRoom[] = [];
    for (const r of this.visibleRooms()) {
      if (r.isDm()) {
        out.push(r);
      }
    }
    return out;
  }

  private onRefresh(): void {
    ChatService.refreshRooms().then(() => {
      if (this.alive) {
        this.refreshView();
        this.refreshing = false;
      }
    }).catch((error: Object) => {
      if (this.alive) {
        this.refreshing = false;
      }
    });
  }

  private activeRoom(): ChatRoom | null {
    return ChatService.findRoom(this.activeRoomKey);
  }

  private activeName(): string {
    const room: ChatRoom | null = this.activeRoom();
    if (room !== null) {
      return room.name;
    }
    if (this.activeRoomKey.indexOf('dm:') === 0) {
      return '私聊';
    }
    return '会话';
  }

  private activeKind(): string {
    const room: ChatRoom | null = this.activeRoom();
    return room !== null ? room.kind : (this.activeRoomKey.indexOf('dm:') === 0 ? 'dm' : '');
  }

  @Builder
  RoomRow(room: ChatRoom, last: boolean) {
    Column() {
      Row({ space: 12 }) {
        ChatAvatar({
          seed: room.avatar_seed,
          name: room.name,
          avatarSize: 44,
          showOnline: room.isDm(),
          online: room.online,
        })
        Column({ space: 3 }) {
          Row({ space: 6 }) {
            Text(room.name)
              .fontSize(Type.body)
              .fontWeight(FontWeight.Medium)
              .fontColor(room.isDm() && !room.online ? Color2.labelSecondary : Color2.label)
              .maxLines(1)
              .textOverflow({ overflow: TextOverflow.Ellipsis })
              .layoutWeight(1)
            Text(fmtRoomTime(room.last_at))
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
              .fontFeature('"tnum" on')
          }
          .width('100%')
          .alignItems(VerticalAlign.Center)

          Row({ space: 6 }) {
            if (room.last_message.length > 0) {
              Text(room.last_message)
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .layoutWeight(1)
            } else if (room.isDm()) {
              // Gate 15B：无历史消息的花友不再重复「点击开始私聊」，改为轻量在线/离线状态标签
              Row() {
                Text(room.online ? '在线' : '离线')
                  .fontSize(10)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(room.online ? Color2.ok : Color2.labelTertiary)
                  .padding({ left: 6, right: 6, top: 2, bottom: 2 })
                  .borderRadius(4)
                  .backgroundColor(room.online ? Color2.okSoft : Color2.raised)
              }
              .layoutWeight(1)
              .alignItems(VerticalAlign.Center)
            } else {
              Text(room.kind === 'global' ? '全员交流群' : '裂变层级群')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .layoutWeight(1)
            }
            if (room.has_mention && room.unread > 0) {
              Text('[@我]')
                .fontSize(Type.micro)
                .fontColor(Color2.danger)
            }
            UnreadBadge({ count: room.unread })
          }
          .width('100%')
          .alignItems(VerticalAlign.Center)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
      }
      .width('100%')
      .height(64)
      .padding({ left: Space.x3, right: Space.x3 })
      .alignItems(VerticalAlign.Center)
      .onClick(() => {
        this.openRoom(room.room_key);
      })
      .accessibilityText(room.name + (room.unread > 0 ? '，' + room.unread.toString() + ' 条未读' : ''))

      if (!last) {
        Divider()
          .strokeWidth(0.5)
          .color(Color2.separator)
          .margin({ left: 56, right: Space.x3 })
      }
    }
    .width('100%')
    .backgroundColor(Color2.surface)
  }

  @Builder
  ConnectionDot() {
    Row({ space: 5 }) {
      Circle()
        .width(8)
        .height(8)
        .fill(this.wsState === 'connected' ? Color2.ok
          : (this.wsState === 'connecting' ? Color2.warn : Color2.labelTertiary))
      Text(this.wsState === 'connected' ? '已连接'
        : (this.wsState === 'connecting' ? '重连中' : '未连接'))
        .fontSize(Type.micro)
        .fontColor(Color2.labelTertiary)
    }
    .padding({ left: 8, right: 10, top: 4, bottom: 4 })
    .borderRadius(Radius.pill)
    .backgroundColor(Color2.raised)
  }

  @Builder
  RoomList() {
    Column() {
      Row() {
        Text('聊天')
          .fontSize(Type.title)
          .fontWeight(FontWeight.Medium)
          .fontColor(Color2.label)
          .layoutWeight(1)
        this.ConnectionDot()
      }
      .width('100%')
      .padding({ left: Space.x1, right: Space.x1, top: Space.x2, bottom: Space.x3 })

      // 圆角搜索框（Gate 15B：单色线性矢量放大镜图标，告别系统 Emoji）
      Row({ space: Space.x2 }) {
        AppIcon({ kind: 'search', iconSize: 16, color: Color2.labelTertiary })
        TextInput({ text: this.search, placeholder: '搜索花友 / 群名' })
          .fontSize(Type.caption)
          .fontColor(Color2.label)
          .placeholderColor(Color2.labelTertiary)
          .backgroundColor(Color.Transparent)
          .borderRadius(0)
          .height(34)
          .padding({ left: 0, right: 0 })
          .layoutWeight(1)
          .onChange((value: string) => {
            this.search = value;
          })
      }
      .width('100%')
      .height(38)
      .padding({ left: Space.x3, right: Space.x3 })
      .borderRadius(Radius.pill)
      .backgroundColor(Color2.surface)
      .border({ width: 1, color: Color2.hairline })
      .margin({ bottom: Space.x2 })

      Refresh({ refreshing: $$this.refreshing }) {
        List({ space: 0 }) {
          if (this.rooms.length === 0) {
            ListItem() {
              Column({ space: Space.x2 }) {
                Text(this.booted ? '暂无会话' : '正在读取会话…')
                  .fontSize(Type.caption)
                  .fontColor(Color2.labelTertiary)
                Text('绑定设备并连接后，可在这里与管理员和花友聊天。')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                  .textAlign(TextAlign.Center)
              }
              .width('100%')
              .padding({ top: Space.x8, bottom: Space.x8, left: Space.x6, right: Space.x6 })
            }
          } else {
            if (this.groupRooms().length > 0) {
              ListItem() {
                Column() {
                  ChatSectionHint({ text: '群聊' })
                  Column() {
                    ForEach(this.groupRooms(), (room: ChatRoom, index: number) => {
                      this.RoomRow(room, index === this.groupRooms().length - 1)
                    }, (room: ChatRoom) => 'g-' + room.room_key + '-' + room.last_at.toString() + '-'
                      + room.unread.toString() + '-' + (room.online ? '1' : '0'))
                  }
                  .width('100%')
                  .borderRadius(14)
                  .backgroundColor(Color2.surface)
                  .border({ width: 1, color: Color2.hairline })
                  .clip(true)
                }
                .width('100%')
              }
            }
            ListItem() {
              Column() {
                ChatSectionHint({ text: '花友' })
                if (this.dmRooms().length === 0) {
                  Text(this.search.trim().length > 0 ? '没有匹配的花友' : '暂无花友会话')
                    .fontSize(Type.caption)
                    .fontColor(Color2.labelTertiary)
                    .width('100%')
                    .padding({ top: Space.x3, bottom: Space.x3, left: Space.x3 })
                    .borderRadius(14)
                    .backgroundColor(Color2.surface)
                    .border({ width: 1, color: Color2.hairline })
                } else {
                  Column() {
                    ForEach(this.dmRooms(), (room: ChatRoom, index: number) => {
                      this.RoomRow(room, index === this.dmRooms().length - 1)
                    }, (room: ChatRoom) => 'd-' + room.room_key + '-' + room.last_at.toString() + '-'
                      + room.unread.toString() + '-' + (room.online ? '1' : '0'))
                  }
                  .width('100%')
                  .borderRadius(14)
                  .backgroundColor(Color2.surface)
                  .border({ width: 1, color: Color2.hairline })
                  .clip(true)
                }
              }
              .width('100%')
            }
          }
          ListItem() {
            Row()
              .width('100%')
              .height(Space.x6)
          }
        }
        .width('100%')
        .height('100%')
        .scrollBar(BarState.Off)
        .padding({ left: 0, right: 0 })
      }
      .layoutWeight(1)
      .width('100%')
      .onRefreshing(() => {
        this.refreshing = true;
        this.onRefresh();
      })
    }
    .width('100%')
    .height('100%')
    .padding({ left: Space.x4, right: Space.x4 })
    .alignItems(HorizontalAlign.Start)
  }

  build() {
    Stack() {
      if (this.activeRoomKey.length > 0) {
        ChatRoomPage({
          roomKey: this.activeRoomKey,
          roomName: this.activeName(),
          roomKind: this.activeKind(),
          memberCount: this.activeRoom() !== null ? this.activeRoom()!.member_count : 0,
          peerOnline: this.activeRoom() !== null ? this.activeRoom()!.online : false,
          peerNickname: this.activeRoom() !== null ? this.activeRoom()!.peer_nickname : '',
          onBack: () => {
            this.closeRoom();
          },
          onOpenRoom: (key: string): void => {
            this.openRoom(key);
          },
        })
      } else {
        this.RoomList()
      }
    }
    .width('100%')
    .height('100%')
    .backgroundColor(Color2.canvas)
  }
}
