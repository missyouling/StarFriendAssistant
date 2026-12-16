import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { FarmConfig, Metrics, ModuleConfig, Plot } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';

/**
 * 功能页（P1：自动种植）。
 *
 * 设计依据（appllama-app-design-skill）：
 *  - 一屏一个焦点：4×6 地块矩阵是主体，参数表单次之
 *  - 数字用等宽，成熟地块用向日葵金高亮
 *  - 与 Web 端同一份配置，revision 做乐观锁
 */
@Component
export struct FarmTab {
  @State private config: FarmConfig = new FarmConfig();
  @State private revision: number = 0;
  @State private plots: Plot[] = [];
  @State private phaseLabel: string = '待机';
  @State private metrics: Metrics = new Metrics();
  @State private busy: boolean = false;
  @State private note: string = '';
  @State private conflict: string = '';
  @State private paired: boolean = false;

  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      // 回前台按需同步一次（App 端不维持 SSE）
      this.syncNow();
      this.startPolling();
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
      this.refreshMetrics();
    }, 6000);
  }

  private async bootstrap(): Promise<void> {
    try {
      this.paired = await Credential.paired();
      const token: string | null = await Credential.token();
      if (token !== null) {
        this.api.setToken(token);
      }
      await this.loadConfig();
      await this.refreshMetrics();
      this.startPolling();
    } catch (error) {
      this.note = '加载失败：' + Redactor.clean((error as Error).message);
    }
  }

  /** 切回前台或进页面时按需同步：只比对 revision，不做长连接。 */
  private async syncNow(): Promise<void> {
    try {
      const latest: ModuleConfig = await this.api.moduleConfig('farm');
      if (latest.revision > this.revision) {
        this.revision = latest.revision;
        this.config = latest.value;
      }
    } catch (error) {
      // 同步失败不打扰
    }
  }

  private async loadConfig(): Promise<void> {
    const record: ModuleConfig = await this.api.moduleConfig('farm');
    this.revision = record.revision;
    this.config = record.value;
  }

  private async refreshMetrics(): Promise<void> {
    try {
      const m: Metrics = await this.api.metrics();
      this.metrics = m;
      if (m.plots !== undefined && m.plots.length > 0) {
        this.plots = m.plots;
      }
      if (m.farm_revision > this.revision) {
        // 另一端改了配置：按需拉取保持一致
        await this.syncNow();
      }
    } catch (error) {
      // 保留上次展示
    }
  }

  private async save(): Promise<void> {
    this.busy = true;
    this.conflict = '';
    try {
      const saved: ModuleConfig =
        await this.api.saveModuleConfig('farm', this.config, this.revision);
      this.revision = saved.revision;
      this.note = '已保存';
      promptAction.showToast({ message: '配置已保存', duration: 1400, bottom: '18vp' });
    } catch (error) {
      const text: string = Redactor.clean((error as Error).message);
      if (text.includes('409')) {
        this.conflict = '已被其它端修改，正在刷新';
        await this.loadConfig();
      } else {
        this.note = '保存失败：' + text;
      }
    }
    this.busy = false;
  }

  private async taskAction(action: string, label: string): Promise<void> {
    this.busy = true;
    try {
      if (action === 'start') {
        await this.api.startTask();
      } else if (action === 'stop') {
        await this.api.stopTask();
      } else {
        await this.api.restartTask();
      }
      promptAction.showToast({ message: label + '请求已下发', duration: 1400, bottom: '18vp' });
      await this.refreshMetrics();
    } catch (error) {
      this.note = label + '失败：' + Redactor.clean((error as Error).message);
    }
    this.busy = false;
  }

  private fmtCountdown(seconds: number): string {
    if (seconds <= 0) {
      return '—';
    }
    const h: number = Math.floor(seconds / 3600);
    const m: number = Math.floor((seconds % 3600) / 60);
    if (h > 0) {
      return h + 'h ' + m.toString().padStart(2, '0') + 'm';
    }
    if (m > 0) {
      return m + 'm ' + (seconds % 60).toString().padStart(2, '0') + 's';
    }
    return seconds + 's';
  }

  private placeholderPlots(): Plot[] {
    const out: Plot[] = [];
    for (let i = 1; i <= 24; i++) {
      const p: Plot = new Plot();
      p.index = i;
      p.row = Math.floor((i - 1) / 6);
      p.column = (i - 1) % 6;
      p.empty = true;
      out.push(p);
    }
    return out;
  }

  build() {
    Column() {
      Row() {
        Text('功能')
          .fontSize(Type.display)
          .fontWeight(FontWeight.Bold)
          .fontColor(Color2.label)
          .layoutWeight(1)
        Text('rev ' + this.revision)
          .fontSize(Type.micro)
          .fontColor(Color2.labelTertiary)
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

      Scroll() {
        Column({ space: Space.x3 }) {
          // 模块标题行
          Row({ space: Space.x2 }) {
            Text('自动种植')
              .fontSize(Type.title)
              .fontWeight(FontWeight.Medium)
              .fontColor(Color2.label)
            Text(this.phaseLabel)
              .fontSize(Type.micro)
              .fontColor(Color2.accent)
              .padding({ left: 6, right: 6, top: 2, bottom: 2 })
              .borderRadius(Radius.badge)
              .backgroundColor(Color2.accentSoft)
            Blank()
            Toggle({ type: ToggleType.Switch, isOn: this.config.enabled })
              .selectedColor(Color2.accent)
              .onChange((value: boolean) => {
                this.config.enabled = value;
                this.save();
              })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 4×6 地块矩阵
          Column({ space: Space.x2 }) {
            Row() {
              Text('花园地块')
                .fontSize(Type.caption)
                .fontColor(Color2.labelSecondary)
              Blank()
              Text('4 × 6 · 24 块')
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
            }
            .width('100%')

            Grid() {
              ForEach(this.plots.length > 0 ? this.plots : this.placeholderPlots(),
                (item: Plot) => {
                  GridItem() {
                    this.PlotCell(item)
                  }
                }, (item: Plot) => String(item.index))
            }
            .columnsTemplate('1fr 1fr 1fr 1fr 1fr 1fr')
            .columnsGap(6)
            .rowsGap(6)
            .height(220)
            .width('100%')
          }
          .width('100%')
          .padding(Space.x3)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 参数配置
          Column({ space: Space.x3 }) {
            Text('参数配置')
              .fontSize(Type.caption)
              .fontColor(Color2.labelSecondary)
              .width('100%')

            this.FieldRow('作物', this.config.crop, (v: string) => {
              this.config.crop = v.slice(0, 24);
            })
            this.FieldRow('成熟时间（分钟）', String(this.config.maturity_minutes), (v: string) => {
              const n: number = Number.parseInt(v, 10);
              this.config.maturity_minutes = Number.isNaN(n) ? 120 : Math.max(1, Math.min(1440, n));
            })
            this.FieldRow('单批上限（≤24）', String(this.config.batch_size), (v: string) => {
              const n: number = Number.parseInt(v, 10);
              this.config.batch_size = Number.isNaN(n) ? 24 : Math.max(1, Math.min(24, n));
            })

            Divider().color(Color2.separator)

            this.ToggleRow('自动收获', this.config.auto_harvest, (v: boolean) => {
              this.config.auto_harvest = v;
            })
            this.ToggleRow('自动播种', this.config.auto_sow, (v: boolean) => {
              this.config.auto_sow = v;
            })
            this.ToggleRow('轮次内保持亮屏', this.config.keep_screen_awake, (v: boolean) => {
              this.config.keep_screen_awake = v;
            })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          if (this.conflict.length > 0) {
            Text(this.conflict)
              .fontSize(Type.caption).fontColor(Color2.warn).width('100%')
          }
          if (this.note.length > 0) {
            Text(this.note).fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')
          }

          // 操作按钮
          Button('保存配置')
            .width('100%').height(48).fontSize(Type.body).fontWeight(FontWeight.Medium)
            .fontColor('#FFFFFF').backgroundColor(Color2.accent)
            .borderRadius(Radius.pill)
            .enabled(!this.busy)
            .onClick(() => { this.save(); })

          Row({ space: Space.x3 }) {
            this.ActionButton('启动', this.metrics.tunnel_online, () => {
              this.taskAction('start', '启动');
            })
            this.ActionButton('停止', true, () => {
              this.taskAction('stop', '停止');
            })
            this.ActionButton('重启', this.metrics.tunnel_online, () => {
              this.taskAction('restart', '重启');
            })
          }
          .width('100%')

          if (!this.metrics.tunnel_online) {
            Text('隧道未在线，请先在「连接」页启动隧道。')
              .fontSize(Type.micro).fontColor(Color2.warn).width('100%')
          }

          // P2–P5 占位
          Column({ space: Space.x2 }) {
            Text('后续模块')
              .fontSize(Type.micro).fontColor(Color2.labelTertiary).width('100%')
            this.PlannedRow('好友互动', 'P2')
            this.PlannedRow('花园订单', 'P3')
            this.PlannedRow('桌面自动化', 'P4')
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          Blank().height(Space.x4)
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
  PlotCell(item: Plot) {
    Column({ space: 2 }) {
      Text('#' + item.index.toString().padStart(2, '0'))
        .fontSize(9)
        .fontColor(Color2.labelTertiary)
        .fontFamily('monospace')
      Text(item.empty ? '空地' : item.crop)
        .fontSize(10)
        .fontColor(item.mature ? Color2.warn : Color2.labelSecondary)
        .maxLines(1)
        .textOverflow({ overflow: TextOverflow.Ellipsis })
      Text(item.mature ? '可收获' : this.fmtCountdown(item.countdown_seconds))
        .fontSize(9)
        .fontColor(item.mature ? Color2.warn : Color2.labelTertiary)
        .fontFamily('monospace')
    }
    .width('100%')
    .height('100%')
    .justifyContent(FlexAlign.Center)
    .padding(4)
    .borderRadius(8)
    .backgroundColor(item.mature ? '#26F5A524' : Color2.raised)
    .border({
      width: 1,
      color: item.mature ? '#66F5A524' : Color2.separator,
    })
  }

  @Builder
  FieldRow(label: string, value: string, onChange: (v: string) => void) {
    Row({ space: Space.x3 }) {
      Text(label)
        .fontSize(Type.caption)
        .fontColor(Color2.labelSecondary)
        .width(120)
      TextInput({ text: value })
        .layoutWeight(1)
        .height(38)
        .fontSize(Type.caption)
        .fontColor(Color2.label)
        .backgroundColor(Color2.raised)
        .borderRadius(Radius.field)
        .onChange(onChange)
    }
    .width('100%')
  }

  @Builder
  ToggleRow(label: string, checked: boolean, onChange: (v: boolean) => void) {
    Row() {
      Text(label)
        .fontSize(Type.caption)
        .fontColor(Color2.label)
        .layoutWeight(1)
      Toggle({ type: ToggleType.Switch, isOn: checked })
        .selectedColor(Color2.accent)
        .onChange(onChange)
    }
    .width('100%')
    .padding({ top: 4, bottom: 4 })
  }

  @Builder
  ActionButton(label: string, enabled: boolean, action: () => void) {
    Text(label)
      .layoutWeight(1)
      .height(44)
      .textAlign(TextAlign.Center)
      .fontSize(Type.caption)
      .fontColor(Color2.label)
      .borderRadius(Radius.field)
      .backgroundColor(Color2.raised)
      .opacity(enabled ? 1 : 0.4)
      .enabled(enabled && !this.busy)
      .onClick(action)
  }

  @Builder
  PlannedRow(name: string, phase: string) {
    Row() {
      Text(name).fontSize(Type.caption).fontColor(Color2.labelTertiary).layoutWeight(1)
      Text(phase + ' 规划中')
        .fontSize(Type.micro)
        .fontColor(Color2.labelTertiary)
    }
    .width('100%')
    .padding({ top: 5, bottom: 5 })
  }
}
