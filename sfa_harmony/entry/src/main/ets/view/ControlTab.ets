import { Sky, Dimens } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { TaskSnapshot } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';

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

  aboutToAppear(): void {
    this.bootstrap();
  }

  aboutToDisappear(): void {
    if (this.timer >= 0) {
      clearInterval(this.timer);
      this.timer = -1;
    }
  }

  private async bootstrap(): Promise<void> {
    this.paired = await Credential.paired();
    const token: string | null = await Credential.token();
    if (token !== null) {
      this.api.setToken(token);
    }
    await this.refresh();
    this.timer = setInterval(async () => {
      await this.refresh();
    }, 5000);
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
      this.note = Redactor.clean(String(error));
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
      this.note = okText;
      await this.refresh();
    } catch (error) {
      this.note = '操作失败：' + Redactor.clean(String(error));
    }
    this.busy = false;
  }

  build() {
    Column({ space: Dimens.gap }) {
      Text('控制')
        .fontSize(22).fontWeight(FontWeight.Bold).fontColor(Sky.text).width('100%')

      Column({ space: 6 }) {
        Text('任务：' + (STATUS_LABEL[this.status] ?? this.status))
          .fontSize(16).fontWeight(FontWeight.Medium).fontColor(Sky.text).width('100%')
        Text('隧道：' + (this.online ? '已在线' : '离线') + '　·　并发：' +
          (this.capacity.length > 0 ? this.capacity : '—'))
          .fontSize(12).fontColor(Sky.textDim).width('100%')
        if (this.message.length > 0) {
          Text(this.message).fontSize(12).fontColor(Sky.textDim).width('100%')
        }
      }
      .width('100%')
      .padding(Dimens.card)
      .borderRadius(Dimens.radius)
      .linearGradient({
        angle: 90,
        colors: [[ControlTab.alpha(this.status === 'running' ? Sky.aurora : Sky.star, 0.20), 0.0],
          [Sky.surface, 1.0]],
      })

      if (this.note.length > 0) {
        Text(this.note).fontSize(12).fontColor(Sky.textDim).width('100%')
      }
      if (!this.online) {
        Text('隧道未在线，请先在「连接」页启动隧道。')
          .fontSize(12).fontColor(Sky.alert).width('100%')
      }

      Button('启动任务')
        .width('100%').height(46).fontSize(15).fontColor(Sky.void)
        .backgroundColor(Sky.star).borderRadius(14)
        .enabled(this.online && !this.busy)
        .onClick(() => { this.act('start', '已发送启动请求'); })

      Button('停止任务')
        .width('100%').height(46).fontSize(15).fontColor(Sky.text)
        .backgroundColor(Color.Transparent).borderWidth(1).borderColor(Sky.outline).borderRadius(14)
        .enabled(!this.busy)
        .onClick(() => { this.act('stop', '已发送停止请求'); })

      Button('重启任务')
        .width('100%').height(46).fontSize(15).fontColor(Sky.text)
        .backgroundColor(Color.Transparent).borderWidth(1).borderColor(Sky.outline).borderRadius(14)
        .enabled(this.online && !this.busy)
        .onClick(() => { this.act('restart', '已发送重启请求'); })

      Text('重启会先干净停止再启动，用于任务卡住时恢复；需要隧道在线。')
        .fontSize(12).fontColor(Sky.textDim).width('100%')
    }
    .width('100%')
    .padding(Dimens.page)
    .alignItems(HorizontalAlign.Start)
  }

  private static alpha(hex: string, a: number): string {
    return '#' + Math.round(a * 255).toString(16).padStart(2, '0') + hex.substring(1);
  }
}
