import { promptAction } from '@kit.ArkUI';
import { Sky, Dimens } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { TaskSnapshot } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';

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
      // 轮询失败保留上一次展示，避免闪烁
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
        .fontSize(22).fontWeight(FontWeight.Bold).fontColor(Sky.text)
        .width('100%').padding({ top: 8, bottom: 12 })

      Scroll() {
        Column({ space: Dimens.gap }) {
          // 运行态卡片
          Column({ space: 8 }) {
            Row({ space: 8 }) {
              Circle().width(8).height(8)
                .fill(this.status === 'running' ? Sky.aurora : Sky.star)
              Text(STATUS_LABEL[this.status] ?? this.status)
                .fontSize(18).fontWeight(FontWeight.Medium).fontColor(Sky.text)
              Blank()
              Text(this.capacity.length > 0 ? '并发 ' + this.capacity : '')
                .fontSize(11).fontColor(Sky.textDim)
            }
            .width('100%')

            Text('隧道 ' + (this.online ? '在线' : '离线') + '　·　' +
              (this.message.length > 0 ? this.message : '暂无任务消息'))
              .fontSize(12).fontColor(Sky.textDim).width('100%')
          }
          .width('100%')
          .padding(18)
          .borderRadius(18)
          .border({ width: 1, color: '#1FFFFFFF' })
          .linearGradient({
            angle: 135,
            colors: [[ControlTab.alpha(this.status === 'running' ? Sky.aurora : Sky.star, 0.16), 0.0],
              [Sky.surface, 1.0]],
          })

          if (!this.online) {
            Text('隧道未在线，请先在「连接」页启动隧道。')
              .fontSize(12).fontColor(Sky.alert).width('100%')
              .padding(10).borderRadius(10).backgroundColor('#26FF7B72')
          }
          if (this.note.length > 0) {
            Text(this.note).fontSize(12).fontColor(Sky.alert).width('100%')
          }

          // 主操作：启动
          Button('启动任务')
            .width('100%').height(48).fontSize(15).fontWeight(FontWeight.Medium)
            .fontColor(Sky.void).backgroundColor(Sky.star).borderRadius(14)
            .enabled(this.online && !this.busy)
            .opacity(this.online ? 1 : 0.4)
            .onClick(() => { this.act('start', '已发送启动请求'); })

          // 次操作：停止 / 重启
          Row({ space: 10 }) {
            Button('停止任务')
              .layoutWeight(1).height(46).fontSize(14).fontColor(Sky.text)
              .backgroundColor('#12FFFFFF').borderRadius(14)
              .enabled(!this.busy)
              .onClick(() => { this.act('stop', '已发送停止请求'); })
            Button('重启任务')
              .layoutWeight(1).height(46).fontSize(14).fontColor(Sky.text)
              .backgroundColor('#12FFFFFF').borderRadius(14)
              .enabled(this.online && !this.busy)
              .opacity(this.online ? 1 : 0.4)
              .onClick(() => { this.act('restart', '已发送重启请求'); })
          }
          .width('100%')

          Text('重启会先干净停止再启动，用于任务卡住时恢复。')
            .fontSize(11).fontColor(Sky.textDim).width('100%')

          Blank().height(8)
        }
        .width('100%')
        .padding({ bottom: 12 })
      }
      .layoutWeight(1)
      .width('100%')
      .scrollBar(BarState.Off)
      .align(Alignment.Top)
    }
    .width('100%')
    .height('100%')
    .padding({ left: Dimens.page, right: Dimens.page })
    .alignItems(HorizontalAlign.Start)
  }

  private static alpha(hex: string, a: number): string {
    return '#' + Math.round(a * 255).toString(16).padStart(2, '0') + hex.substring(1);
  }
}
