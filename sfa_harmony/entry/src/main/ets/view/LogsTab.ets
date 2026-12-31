import { pasteboard } from '@kit.BasicServicesKit';
import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { LogLine, LogsResponse } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';
import { LogCard } from './LogCard';
import { AppIcon } from './Icons';

/** Gate 24：固定上限环形缓冲（最近 300 条）+ 批量防抖刷新，避免高频 UI 重绘。 */
const MAX_LINES: number = 300;
const FLUSH_DEBOUNCE_MS: number = 300;

@Component
export struct LogsTab {
  @State private lines: LogLine[] = [];
  @State private autoScroll: boolean = true;
  @State private paired: boolean = false;
  @State private note: string = '';
  private api: ApiClient = new ApiClient();
  private cursor: number = 0;
  private timer: number = -1;
  private alive: boolean = true;
  private pending: LogLine[] = [];
  private flushTimer: number = -1;
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
    } else {
      this.stopPolling();
    }
  };

  aboutToAppear(): void {
    this.alive = true;
    AppLifecycle.on(this.lifecycle);
    this.bootstrap();
  }

  aboutToDisappear(): void {
    // 关键：置 alive=false 后所有异步回调都提前返回，
    // 避免组件已销毁时写 @State 触发运行时异常（闪退主因之一）。
    this.alive = false;
    AppLifecycle.off(this.lifecycle);
    this.stopPolling();
    if (this.flushTimer >= 0) {
      clearTimeout(this.flushTimer);
      this.flushTimer = -1;
    }
    this.pending = [];
  }

  private stopPolling(): void {
    if (this.timer >= 0) {
      clearInterval(this.timer);
      this.timer = -1;
    }
  }

  private startPolling(): void {
    this.stopPolling();
    // Gate 24：仅在日志 Tab 激活时轮询（切走即销毁停表）；2s → 3s 降低唤醒频次
    this.timer = setInterval(() => {
      this.pollIncrement();
    }, 3000);
  }

  private async bootstrap(): Promise<void> {
    try {
      this.paired = await Credential.paired();
      if (!this.alive) {
        return;
      }
      if (!this.paired) {
        return;
      }
      const token: string | null = await Credential.token();
      if (!this.alive) {
        return;
      }
      if (token !== null) {
        this.api.setToken(token);
      }
      await this.loadHistory();
      if (!this.alive) {
        return;
      }
      this.startPolling();
    } catch (error) {
      if (this.alive) {
        this.note = '初始化失败：' + Redactor.clean((error as Error).message);
      }
    }
  }

  private async loadHistory(): Promise<void> {
    try {
      const body: LogsResponse = await this.api.logs(0);
      if (!this.alive) {
        return;
      }
      this.cursor = LogsTab.safeCursor(body);
      this.append(LogsTab.safeLines(body));
    } catch (error) {
      // 未启动任务时无日志，属正常态，不打扰用户
    }
  }

  private async pollIncrement(): Promise<void> {
    if (!this.alive) {
      return;
    }
    try {
      const body: LogsResponse = await this.api.logs(this.cursor);
      if (!this.alive) {
        return;
      }
      this.cursor = LogsTab.safeCursor(body);
      const batch: LogLine[] = LogsTab.safeLines(body);
      if (batch.length > 0) {
        this.append(batch);
      }
    } catch (error) {
      // 网络抖动静默重试；不写 @State，避免无谓重绘
    }
  }

  /** 防御：服务端可能返回 null / 非数组，直接 ForEach 会崩。 */
  private static safeLines(body: LogsResponse): LogLine[] {
    if (body === null || body === undefined) {
      return [];
    }
    const raw: LogLine[] = body.lines;
    if (raw === null || raw === undefined || !Array.isArray(raw)) {
      return [];
    }
    const out: LogLine[] = [];
    for (const item of raw) {
      if (item === null || item === undefined) {
        continue;
      }
      const line: LogLine = new LogLine();
      // 后端可能给 ts 或 at，任一有效即可；都为 0 时用当前时间兜底，
      // 避免全部显示成 08:00:00。
      const stamp: number = typeof item.ts === 'number' && item.ts > 0
        ? item.ts
        : (typeof item.at === 'number' && item.at > 0 ? item.at : Math.floor(Date.now() / 1000));
      line.ts = stamp;
      // 优先采用后端东八区 HH:MM:SS（line.time），杜绝按本地时区格式化导致 08:00:00 错位
      line.time = typeof item.time === 'string' && item.time.length > 0 ? item.time : '';
      line.level = typeof item.level === 'string' ? item.level : 'INFO';
      line.text = typeof item.text === 'string' ? item.text : '';
      if (line.text.length === 0) {
        continue;
      }
      out.push(line);
    }
    return out;
  }

  private static safeCursor(body: LogsResponse): number {
    if (body === null || body === undefined) {
      return 0;
    }
    return typeof body.cursor === 'number' && body.cursor >= 0 ? body.cursor : 0;
  }

  /** Gate 10E：一键复制当前日志到系统剪贴板并 Toast 提示条数。 */
  private async copyLogs(): Promise<void> {
    if (this.lines.length === 0) {
      promptAction.showToast({ message: '暂无可复制的日志', duration: 1600, bottom: '18vp' });
      return;
    }
    const parts: string[] = [];
    for (const item of this.lines) {
      const stamp: string = item.time.length > 0 ? item.time : String(item.ts);
      parts.push(stamp + ' ' + item.text);
    }
    const text: string = parts.join('\n');
    try {
      const data: pasteboard.PasteData = pasteboard.createData(pasteboard.MIMETYPE_TEXT_PLAIN, text);
      const board: pasteboard.SystemPasteboard = pasteboard.getSystemPasteboard();
      await board.setData(data);
      promptAction.showToast({
        message: '已复制 ' + this.lines.length + ' 条日志',
        duration: 1800, bottom: '18vp',
      });
    } catch (error) {
      promptAction.showToast({
        message: '复制失败：' + Redactor.clean((error as Error).message),
        duration: 1800, bottom: '18vp',
      });
    }
  }

  /** Gate 24：增量先入待刷缓冲，300ms 防抖后一次性合并到 300 条环形上限。 */
  private append(batch: LogLine[]): void {
    for (const item of batch) {
      const line: LogLine = new LogLine();
      line.ts = item.ts;
      line.time = item.time;
      line.level = item.level;
      line.text = Redactor.clean(item.text);
      this.pending.push(line);
    }
    if (this.pending.length > 0) {
      this.scheduleFlush();
    }
  }

  private scheduleFlush(): void {
    if (this.flushTimer >= 0) {
      return;
    }
    this.flushTimer = setTimeout(() => {
      this.flushTimer = -1;
      if (!this.alive || this.pending.length === 0) {
        this.pending = [];
        return;
      }
      let merged: LogLine[] = this.lines.concat(this.pending);
      this.pending = [];
      if (merged.length > MAX_LINES) {
        merged = merged.slice(merged.length - MAX_LINES);
      }
      this.lines = merged;
    }, FLUSH_DEBOUNCE_MS);
  }

  /** Gate 14G：真正清空日志 —— 调用服务端权威接口，清空后切页 / 刷新 / Web 与 App 均为空。 */
  private async clearLogs(): Promise<void> {
    try {
      const token: string | null = await Credential.token();
      if (!this.alive) {
        return;
      }
      if (token !== null) {
        this.api.setToken(token);
      }
      const body: LogsResponse = await this.api.clearLogs();
      if (!this.alive) {
        return;
      }
      this.lines = [];
      this.pending = [];
      this.cursor = LogsTab.safeCursor(body);
      promptAction.showToast({ message: '已清空全部运行日志', duration: 1600, bottom: '18vp' });
    } catch (error) {
      if (this.alive) {
        this.note = '清空失败：' + Redactor.clean((error as Error).message);
      }
    }
  }

  /** Gate 10G：顶栏圆形图标按钮（与复制完全一致：圆圈内纯 fill SVG）。 */
  @Builder
  CircleTool(kind: string, label: string, active: boolean, onTap: () => void) {
    Button({ type: ButtonType.Circle }) {
      AppIcon({ kind: kind, iconSize: 15, color: active ? Color2.accent : Color2.label })
    }
    .width(32)
    .height(32)
    .backgroundColor(active ? Color2.accentSoft : Color2.raised)
    .borderWidth(1)
    .borderColor(active ? Color2.accent : Color2.hairline)
    .accessibilityText(label)
    .onClick(() => { onTap(); })
  }

  build() {
    Column({ space: Space.x3 }) {
      // Gate 10G：日志标题 + 条数小胶囊 + 右上角三个圆形图标按钮（暂停/继续、复制、清屏）
      Row({ space: 8 }) {
        Text('日志')
          .fontSize(Type.display).fontWeight(FontWeight.Bold).fontColor(Color2.label)
        Text(this.lines.length + ' / ' + MAX_LINES)
          .fontSize(Type.micro)
          .fontColor(Color2.labelSecondary)
          .padding({ left: 8, right: 8, top: 3, bottom: 3 })
          .borderRadius(Radius.field)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })
        Blank()
        Row({ space: 8 }) {
          this.CircleTool(
            this.autoScroll ? 'pause' : 'play',
            this.autoScroll ? '暂停滚动' : '恢复滚动',
            !this.autoScroll,
            () => { this.autoScroll = !this.autoScroll; })
          this.CircleTool('copy', '复制日志', false, () => { this.copyLogs(); })
          this.CircleTool('trash', '清空日志', false, () => { this.clearLogs(); })
        }
      }
      .width('100%')
      .padding({ top: 8, bottom: 12 })

      if (this.note.length > 0) {
        Text(this.note).fontSize(Type.caption).fontColor(Color2.danger).width('100%')
      }

      if (!this.paired) {
        Column({ space: 8 }) {
          Text('请先在「连接」页扫码绑定设备').fontSize(Type.body).fontColor(Color2.label)
          Text('绑定后才能查看云端任务执行记录。').fontSize(Type.caption).fontColor(Color2.labelSecondary)
        }
        .width('100%').padding(24).alignItems(HorizontalAlign.Start)
        .borderRadius(Radius.card).backgroundColor(Color2.surface)
      } else {
        LogCard({
          lines: this.lines,
          autoScroll: this.autoScroll,
        })
          .layoutWeight(1)
      }
    }
    .width('100%')
    .height('100%')
    .padding({ left: Space.x4, right: Space.x4 })
    .alignItems(HorizontalAlign.Start)
  }
}
