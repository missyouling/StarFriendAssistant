import { Sky, Dimens } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { LogLine, LogsResponse } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { LogCard } from './LogCard';

const MAX_LINES: number = 500;

@Component
export struct LogsTab {
  @State private lines: LogLine[] = [];
  @State private autoScroll: boolean = true;
  @State private paired: boolean = false;
  private api: ApiClient = new ApiClient();
  private cursor: number = 0;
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
    if (!this.paired) {
      return;
    }
    const token: string | null = await Credential.token();
    if (token !== null) {
      this.api.setToken(token);
    }
    await this.loadHistory();
    // SSE 用 http 长连接较复杂，这里用 2 秒增量拉取实现"准实时"，
    // 与 /api/v1/logs?cursor= 完全兼容，且断线自动恢复无需重连逻辑。
    this.timer = setInterval(async () => {
      await this.pollIncrement();
    }, 2000);
  }

  private async loadHistory(): Promise<void> {
    try {
      const body: LogsResponse = await this.api.logs(0);
      this.cursor = body.cursor;
      this.append(body.lines);
    } catch (error) {
      // 未启动任务时无日志，属正常
    }
  }

  private async pollIncrement(): Promise<void> {
    try {
      const body: LogsResponse = await this.api.logs(this.cursor);
      this.cursor = body.cursor;
      if (body.lines.length > 0) {
        this.append(body.lines);
      }
    } catch (error) {
      // 网络抖动时静默重试，不打扰用户
    }
  }

  private append(batch: LogLine[]): void {
    const cleaned: LogLine[] = batch.map((item: LogLine) => {
      const line: LogLine = new LogLine();
      line.ts = item.ts;
      line.level = item.level;
      line.text = Redactor.clean(item.text);
      return line;
    });
    let merged: LogLine[] = this.lines.concat(cleaned);
    if (merged.length > MAX_LINES) {
      merged = merged.slice(merged.length - MAX_LINES);
    }
    this.lines = merged;
  }

  build() {
    Column({ space: Dimens.gap }) {
      Text('日志')
        .fontSize(22).fontWeight(FontWeight.Bold).fontColor(Sky.text).width('100%')

      if (!this.paired) {
        Column({ space: 8 }) {
          Text('请先在「连接」页扫码绑定设备').fontSize(16).fontColor(Sky.text)
          Text('绑定后才能查看云端任务执行记录。').fontSize(12).fontColor(Sky.textDim)
        }
        .width('100%').padding(24).alignItems(HorizontalAlign.Start)
      } else {
        LogCard({
          lines: this.lines,
          autoScroll: this.autoScroll,
          onToggleScroll: () => { this.autoScroll = !this.autoScroll; },
          onClear: () => { this.lines = []; },
        })
          .layoutWeight(1)
      }
    }
    .width('100%')
    .height('100%')
    .padding(Dimens.page)
    .alignItems(HorizontalAlign.Start)
  }
}
