import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space, Motion } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { TaskSnapshot } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';
import { AppIcon } from './Icons';

const STATUS_LABEL: Record<string, string> = {
  'idle': '未运行',
  'starting': '启动中',
  'running': '运行中',
  'stopping': '停止中',
  'stopped': '已停止',
  'failed': '已失败',
};

@Component
export struct ControlTab {
  @State private online: boolean = false;
  @State private status: string = 'idle';
  @State private message: string = '';
  @State private capacity: string = '';
  @State private note: string = '';
  @State private busy: boolean = false;
  @State private paired: boolean = false;
  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
      this.refresh();
    } else {
      this.stopPolling();
    }
  };

  aboutToAppear(): void {
    AppLifecycle.on(this.lifecycle);
    this.bootstrap();
  }

  aboutToDisappear(): void {
    AppLifecycle.off(this.lifecycle);
    this.stopPolling();
  }

  private stopPolling(): void {
    if (this.timer >= 0) {
      clearInterval(this.timer);
      this.timer = -1;
    }
  }

  private startPolling(): void {
    this.stopPolling();
    this.timer = setInterval(() => {
      this.refresh();
    }, 5000);
  }

  private async bootstrap(): Promise<void> {
    try {
      this.paired = await Credential.paired();
      const token: string | null = await Credential.token();
      if (token !== null) {
        this.api.setToken(token);
      }
      await this.refresh();
      this.startPolling();
    } catch (error) {
      this.note = Redactor.clean((error as Error).message);
    }
  }

  private async refresh(): Promise<void> {
    if (!this.paired) {
      return;
    }
    try {
      const link = await this.api.linkStatus();
      this.online = link.online === true;
      const task = await this.api.task();
      const snapshot: TaskSnapshot | undefined = task.task;
      if (snapshot !== undefined) {
        this.status = snapshot.status;
        this.message = snapshot.message;
      }
      if (task.capacity !== undefined) {
        this.capacity = task.capacity.running + ' / ' + task.capacity.max;
      }
    } catch (error) {
      // 保留上次展示，避免闪烁
    }
  }

  private async act(action: string, okText: string): Promise<void> {
    this.busy = true;
    this.note = '';
    try {
      if (action === 'start') {
        await this.api.startTask();
      } else if (action === 'stop') {
        await this.api.stopTask();
      } else {
        await this.api.restartTask();
      }
      promptAction.showToast({ message: okText, duration: 1500, bottom: '18vp' });
      await this.refresh();
    } catch (error) {
      this.note = '操作失败：' + Redactor.clean((error as Error).message);
    }
    this.busy = false;
  }

  build() {
    Column() {
      Text('控制')
        .fontSize(Type.display)
        .fontWeight(FontWeight.Bold)
        .fontColor(Color2.label)
        .width('100%')
        .padding({ top: Space.x2, bottom: Space.x4 })

      Scroll() {
        Column({ space: Space.x3 }) {
          // 运行态卡片
          Column({ space: Space.x3 }) {
            Row({ space: Space.x2 }) {
              Circle()
                .width(8).height(8)
                .fill(this.status === 'running' ? Color2.ok : Color2.labelTertiary)
              Text(STATUS_LABEL[this.status] ?? this.status)
                .fontSize(Type.title)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .layoutWeight(1)
              if (this.capacity.length > 0) {
                Text('并发 ' + this.capacity)
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelSecondary)
              }
            }
            .width('100%')

            Divider().color(Color2.separator)

            Row() {
              this.InfoCell('隧道', this.online ? '在线' : '离线',
                this.online ? Color2.ok : Color2.labelSecondary)
              this.InfoCell('任务', this.message.length > 0 ? this.message : '—',
                Color2.labelSecondary)
            }
            .width('100%')
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          if (!this.online) {
            Text('隧道未在线，请先在「连接」页启动隧道。')
              .fontSize(Type.caption)
              .fontColor(Color2.warn)
              .width('100%')
              .padding(Space.x3)
              .borderRadius(Radius.field)
              .backgroundColor('#1AF5A524')
          }
          if (this.note.length > 0) {
            Text(this.note).fontSize(Type.caption).fontColor(Color2.danger).width('100%')
          }

          // 主操作
          Button('启动任务')
            .width('100%').height(50).fontSize(Type.body).fontWeight(FontWeight.Medium)
            .fontColor('#FFFFFF').backgroundColor(Color2.accent)
            .borderRadius(Radius.pill)
            .enabled(this.online && !this.busy)
            .opacity(this.online ? 1 : 0.4)
            .onClick(() => { this.act('start', '已发送启动请求'); })

          // 次操作
          Row({ space: Space.x3 }) {
            this.SecondaryButton('stop', '停止任务', true, () => {
              this.act('stop', '已发送停止请求');
            })
            this.SecondaryButton('restart', '重启任务', this.online, () => {
              this.act('restart', '已发送重启请求');
            })
          }
          .width('100%')

          Text('重启会先干净停止再启动，用于任务卡住时恢复。')
            .fontSize(Type.micro).fontColor(Color2.labelTertiary).width('100%')
        }
        .width('100%')
        .padding({ bottom: Space.x4 })
      }
      .layoutWeight(1)
      .width('100%')
      .scrollBar(BarState.Off)
      .align(Alignment.Top)
    }
    .width('100%')
    .height('100%')
    .padding({ left: Space.x4, right: Space.x4 })
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  InfoCell(title: string, value: string, valueColor: string) {
    Column({ space: 3 }) {
      Text(title).fontSize(Type.micro).fontColor(Color2.labelTertiary)
      Text(value).fontSize(Type.caption).fontColor(valueColor)
    }
    .layoutWeight(1)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  SecondaryButton(kind: string, label: string, enabled: boolean, action: () => void) {
    Row({ space: Space.x2 }) {
      AppIcon({ kind: kind, iconSize: 16, color: Color2.label })
      Text(label).fontSize(Type.caption).fontColor(Color2.label)
    }
    .layoutWeight(1)
    .height(46)
    .justifyContent(FlexAlign.Center)
    .borderRadius(Radius.field)
    .backgroundColor(Color2.raised)
    .opacity(enabled ? 1 : 0.4)
    .enabled(enabled && !this.busy)
    .onClick(action)
  }
}
