/**
 * Gate 15A：聊天本地通知（@kit.NotificationKit notificationManager）。
 *
 * - 首次进入聊天 Tab 时温和申请通知权限（拒绝不阻塞聊天 / 隧道）；
 * - 新消息到达且 App 在后台或未停留在该会话时发布系统通知（标题：群名/发送者，正文：摘要或 [图片]）；
 * - 点击通知通过 WantAgent 拉起 EntryAbility 并携带 sfa_chat_room，由 Index/ChatTab 跳到对应会话；
 * - 全部失败静默忽略并写 hilog，绝不影响聊天与隧道保活。
 */
import { notificationManager } from '@kit.NotificationKit';
import { common, Want, WantAgent, wantAgent } from '@kit.AbilityKit';
import { hilog } from '@kit.PerformanceAnalysisKit';

const TAG: string = 'SfaChatNotify';
const DOMAIN: number = 0x0001;
const BUNDLE: string = 'com.mozuiapp.sfa';
export const KEY_CHAT_OPEN_ROOM: string = 'sfa_chat_open_room';

export class ChatNotifier {
  private static ctx: common.UIAbilityContext | null = null;
  private static asked: boolean = false;
  private static seq: number = 1000;
  /** 同一会话通知节流（毫秒）：避免刷屏式连续震动打扰。 */
  private static lastAt: Map<string, number> = new Map<string, number>();

  static attach(ctx: common.UIAbilityContext): void {
    ChatNotifier.ctx = ctx;
  }

  /** 首次进入聊天 Tab 温和申请通知权限；用户拒绝或系统异常都不抛出。 */
  static async ensurePermission(): Promise<void> {
    if (ChatNotifier.asked) {
      return;
    }
    ChatNotifier.asked = true;
    const ctx: common.UIAbilityContext | null = ChatNotifier.ctx;
    if (ctx === null) {
      return;
    }
    try {
      await notificationManager.requestEnableNotification(ctx);
    } catch (error) {
      // 用户拒绝或系统不支持：静默忽略，聊天与隧道不受影响
      hilog.info(DOMAIN, TAG, 'notification permission not granted');
    }
  }

  static enabled(): boolean {
    return ChatNotifier.ctx !== null;
  }

  /**
   * 发布一条聊天本地通知；点击后拉起 App 并携带 sfa_chat_room 参数。
   * @param title 通知标题（群名或发送者昵称）
   * @param text 正文摘要（文本内容或 [图片]）
   * @param roomKey 会话 room_key（点击跳转目标）
   * @param roomName 会话名称
   */
  static async notifyMessage(title: string, text: string, roomKey: string,
    roomName: string): Promise<void> {
    const ctx: common.UIAbilityContext | null = ChatNotifier.ctx;
    if (ctx === null) {
      return;
    }
    const now: number = Date.now();
    const prev: number = ChatNotifier.lastAt.get(roomKey) ?? 0;
    if (now - prev < 1200) {
      return;
    }
    ChatNotifier.lastAt.set(roomKey, now);
    try {
      ChatNotifier.seq += 1;
      const want: Want = {
        bundleName: BUNDLE,
        abilityName: 'EntryAbility',
        parameters: {
          'sfa_chat_room': roomKey,
          'sfa_chat_room_name': roomName,
        } as Record<string, Object>,
      };
      const agentInfo: wantAgent.WantAgentInfo = {
        wants: [want],
        actionType: wantAgent.OperationType.START_ABILITY,
        requestCode: ChatNotifier.seq,
        actionFlags: [wantAgent.WantAgentFlags.UPDATE_PRESENT_FLAG],
      };
      const agent: WantAgent = await wantAgent.getWantAgent(agentInfo);
      const safeTitle: string = title.length > 0 ? title : '新消息';
      const safeText: string = text.length > 0 ? text : '你收到一条新消息';
      const request: notificationManager.NotificationRequest = {
        id: ChatNotifier.seq,
        content: {
          notificationContentType: notificationManager.ContentType.NOTIFICATION_CONTENT_BASIC_TEXT,
          normal: {
            title: safeTitle,
            text: safeText,
          },
        },
        wantAgent: agent,
      };
      await notificationManager.publish(request);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'publish notification failed: %{public}s', String(error));
    }
  }

  /** 从 Want 参数里读取通知点击带来的会话 room_key（无则返回空串）。 */
  static roomFromWant(want: Want): string {
    try {
      const params: Record<string, Object> | undefined = want.parameters;
      if (params === undefined || params === null) {
        return '';
      }
      const raw: Object | undefined = params[KEY_CHAT_OPEN_ROOM];
      if (raw === undefined || raw === null) {
        // 兼容 WantAgent 可能使用 Want 里的其它 key 传递
        const alt: Object | undefined = params['room_key'];
        return alt === undefined || alt === null ? '' : String(alt);
      }
      return String(raw);
    } catch (error) {
      return '';
    }
  }

  /** 把点击通知的目标会话写入 AppStorage，由 Index/ChatTab 消费。 */
  static dispatchWant(want: Want): void {
    const room: string = ChatNotifier.roomFromWant(want);
    if (room.length > 0) {
      AppStorage.setOrCreate(KEY_CHAT_OPEN_ROOM, room);
    }
  }
}
