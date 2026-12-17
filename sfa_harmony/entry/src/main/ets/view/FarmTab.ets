import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { CropChoice, FarmConfig, FarmSchema, Metrics, ModuleConfig } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';

/**
 * 功能页：自动种植 + 花园订单（与 Web 端 Gate 4A 最终保留项 100% 对齐）。
 *
 * 字段：crop / minutes / click_interval_ms / seedbar_scroll_speed / custom_name
 *      / order_scroll_speed / order_interval_ms / order_auto_submit
 *      / device_batch / auto_open / auto_recover / close_star_after_planting / slow_mode
 * 作物清单来自 /api/v1/farm/schema（真实 13 种 + 自定义），选作物自动回填成熟时间。
 * 已清理弃用项：本地模型、地块视觉补识别、模型诊断、防烧屏、续跑旧开关。
 * 同步纪律：仅乐观锁 revision 保存 + 409 刷新 + 回前台按需同步，绝不后台轮询/SSE。
 */
@Component
export struct FarmTab {
  @State private config: FarmConfig = new FarmConfig();
  @State private crops: CropChoice[] = [];
  @State private customLabel: string = '自定义作物';
  @State private revision: number = 0;
  @State private metrics: Metrics = new Metrics();
  @State private busy: boolean = false;
  @State private note: string = '';
  @State private cropPickerOpen: boolean = false;
  @State private paired: boolean = false;

  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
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
      await this.loadSchema();
      await this.loadConfig();
      await this.refreshMetrics();
      this.startPolling();
    } catch (error) {
      this.note = '加载失败：' + Redactor.clean((error as Error).message);
    }
  }

  private async loadSchema(): Promise<void> {
    const schema: FarmSchema = await this.api.farmSchema();
    this.crops = schema.crops;
    this.customLabel = schema.custom;
  }

  private async loadConfig(): Promise<void> {
    const record: ModuleConfig = await this.api.moduleConfig('farm');
    this.revision = record.revision;
    this.config = record.value;
  }

  /** 按需同步：只比对 revision，不维持 SSE（App 端省电）。 */
  private async syncNow(): Promise<void> {
    try {
      const latest: ModuleConfig = await this.api.moduleConfig('farm');
      if (latest.revision > this.revision) {
        this.revision = latest.revision;
        this.config = latest.value;
      }
    } catch (error) {
      // 静默
    }
  }

  private async refreshMetrics(): Promise<void> {
    try {
      const m: Metrics = await this.api.metrics();
      this.metrics = m;
      if (m.farm_revision > this.revision) {
        await this.syncNow();
      }
    } catch (error) {
      // 保留上次展示
    }
  }

  private async save(): Promise<void> {
    this.busy = true;
    try {
      const saved: ModuleConfig =
        await this.api.saveModuleConfig('farm', this.config, this.revision);
      this.revision = saved.revision;
      this.note = '已保存';
      promptAction.showToast({ message: '配置已保存', duration: 1400, bottom: '18vp' });
    } catch (error) {
      const text: string = Redactor.clean((error as Error).message);
      if (text.includes('409')) {
        this.note = '已被其它端修改，已刷新';
        await this.loadConfig();
      } else {
        this.note = '保存失败：' + text;
      }
    }
    this.busy = false;
  }

  /** 手动清点花园订单：运行中的任务会在等待期临时唤醒执行，只读不提交。 */
  private async countOrders(): Promise<void> {
    this.busy = true;
    try {
      await this.api.countOrders();
      this.note = '已请求清点花园订单，结果见日志';
      promptAction.showToast({ message: '已请求清点订单', duration: 1400, bottom: '18vp' });
      await this.refreshMetrics();
    } catch (error) {
      const text: string = Redactor.clean((error as Error).message);
      this.note = '清点失败：' + text;
      promptAction.showToast({ message: '请先启动种植任务再清点', duration: 1800, bottom: '18vp' });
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
      promptAction.showToast({ message: label + '已下发', duration: 1400, bottom: '18vp' });
      await this.refreshMetrics();
    } catch (error) {
      this.note = label + '失败：' + Redactor.clean((error as Error).message);
    }
    this.busy = false;
  }

  private cropLabel(): string {
    if (this.config.crop === this.customLabel) {
      return this.config.custom_name.length > 0 ? this.config.custom_name : this.customLabel;
    }
    return this.config.crop.length > 0 ? this.config.crop : '请选择作物';
  }

  private pickCrop(name: string): void {
    this.config.crop = name;
    this.cropPickerOpen = false;
    // 选内置作物时自动回填成熟时间（与 Web/桌面端联动一致）
    for (const item of this.crops) {
      if (item.name === name) {
        this.config.minutes = item.minutes;
        break;
      }
    }
    this.save();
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
          // 顶部：模块标题 + 开关
          Row({ space: Space.x2 }) {
            Text('自动种植')
              .fontSize(Type.title).fontWeight(FontWeight.Medium).fontColor(Color2.label)
            Blank()
            Toggle({ type: ToggleType.Switch, isOn: this.config.running })
              .selectedColor(Color2.ok)
              .onChange((value: boolean) => {
                this.config.running = value;
                this.taskAction(value ? 'start' : 'stop', value ? '开始种植' : '停止种植');
              })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 核心动作
          Row({ space: Space.x2 }) {
            this.ActionButton('重新检测地块', this.metrics.tunnel_online, () => {
              this.taskAction('restart', '重新检测');
            })
            this.ActionButton('按当前花园状态继续', this.metrics.tunnel_online, () => {
              // 上游 v0.2.55 用 farm_pending.json 自动续跑，只需保存当前配置即可
              this.save();
              promptAction.showToast({ message: '已保存；存在待确认批次时下次启动自动续跑',
                duration: 1800, bottom: '18vp' });
            })
          }
          .width('100%')

          // 种植参数
          Column({ space: Space.x3 }) {
            Text('种植参数')
              .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')

            Row({ space: Space.x3 }) {
              Text('循环作物').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              Row({ space: Space.x2 }) {
                Text(this.cropLabel())
                  .fontSize(Type.caption)
                  .fontColor(this.config.crop.length > 0 ? Color2.label : Color2.labelTertiary)
                  .layoutWeight(1)
                Text('▾').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .layoutWeight(1)
              .height(38)
              .padding({ left: 10, right: 10 })
              .borderRadius(Radius.field)
              .backgroundColor(Color2.raised)
              .onClick(() => { this.cropPickerOpen = !this.cropPickerOpen; })
            }
            .width('100%')

            if (this.cropPickerOpen) {
              Column({ space: 2 }) {
                ForEach(this.crops, (item: CropChoice) => {
                  Row() {
                    Text(item.name).fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
                    Text(item.minutes + ' 分')
                      .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  }
                  .width('100%')
                  .padding({ left: 10, right: 10, top: 8, bottom: 8 })
                  .borderRadius(8)
                  .backgroundColor(this.config.crop === item.name ? Color2.accentSoft : Color.Transparent)
                  .onClick(() => { this.pickCrop(item.name); })
                }, (item: CropChoice) => item.name)

                Row() {
                  Text(this.customLabel).fontSize(Type.caption).fontColor(Color2.label)
                }
                .width('100%')
                .padding({ left: 10, right: 10, top: 8, bottom: 8 })
                .borderRadius(8)
                .backgroundColor(this.config.crop === this.customLabel ? Color2.accentSoft : Color.Transparent)
                .onClick(() => { this.pickCrop(this.customLabel); })
              }
              .width('100%')
              .padding(6)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.surface)
              .border({ width: 1, color: Color2.hairline })
            }

            if (this.config.crop === this.customLabel) {
              this.FieldRow('自定义作物名称', this.config.custom_name, (v: string) => {
                this.config.custom_name = v.slice(0, 30);
              })
            }

            this.NumberRow('成熟时间（分钟）', this.config.minutes, (v: number) => {
              this.config.minutes = v;
            })
            this.NumberRow('点击间隔（毫秒）', this.config.click_interval_ms, (v: number) => {
              this.config.click_interval_ms = Math.max(50, Math.min(3000, v));
            })
            this.NumberRow('作物栏滑动速度', this.config.seedbar_scroll_speed, (v: number) => {
              this.config.seedbar_scroll_speed = Math.max(100, Math.min(2000, v));
            })

            Divider().color(Color2.separator)

            Row() {
              Text('花园订单')
                .fontSize(Type.caption).fontColor(Color2.labelSecondary).layoutWeight(1)
              this.ActionButton('清点订单', this.metrics.tunnel_online, () => {
                this.countOrders();
              })
            }
            .width('100%')

            this.NumberRow('订单滑动速度', this.config.order_scroll_speed, (v: number) => {
              this.config.order_scroll_speed = Math.max(100, Math.min(2000, v));
            })
            this.NumberRow('订单点击间隔', this.config.order_interval_ms, (v: number) => {
              this.config.order_interval_ms = Math.max(50, Math.min(3000, v));
            })
            this.ToggleRow('自动提交订单', this.config.order_auto_submit, (v: boolean) => {
              this.config.order_auto_submit = v; this.save();
            })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 运行选项
          Column({ space: Space.x2 }) {
            Text('运行选项')
              .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')
            this.ToggleRow('设备端批量点击', this.config.device_batch, (v: boolean) => {
              this.config.device_batch = v; this.save();
            })
            this.ToggleRow('自动打开鸿蒙星空', this.config.auto_open, (v: boolean) => {
              this.config.auto_open = v; this.save();
            })
            this.ToggleRow('异常后自动恢复', this.config.auto_recover, (v: boolean) => {
              this.config.auto_recover = v; this.save();
            })
            this.ToggleRow('等待时关闭星空', this.config.close_star_after_planting, (v: boolean) => {
              this.config.close_star_after_planting = v; this.save();
            })
            this.ToggleRow('慢速兼容模式', this.config.slow_mode, (v: boolean) => {
              this.config.slow_mode = v; this.save();
            })
            Row() {
              Text('好友采集').fontSize(Type.caption).fontColor(Color2.labelTertiary)
              Blank()
              Text('P2 启用').fontSize(Type.micro).fontColor(Color2.labelTertiary)
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })
            Row() {
              Text('好友添加').fontSize(Type.caption).fontColor(Color2.labelTertiary)
              Blank()
              Text('P2 启用').fontSize(Type.micro).fontColor(Color2.labelTertiary)
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          if (this.note.length > 0) {
            Text(this.note).fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')
          }
          if (!this.metrics.tunnel_online) {
            Text('隧道未在线，请先在「连接」页启动隧道。')
              .fontSize(Type.micro).fontColor(Color2.warn).width('100%')
          }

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
  FieldRow(label: string, value: string, onChange: (v: string) => void) {
    Row({ space: Space.x3 }) {
      Text(label).fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
      TextInput({ text: value })
        .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
        .backgroundColor(Color2.raised).borderRadius(Radius.field)
        .onChange(onChange)
    }
    .width('100%')
  }

  @Builder
  NumberRow(label: string, value: number, onChange: (v: number) => void) {
    Row({ space: Space.x3 }) {
      Text(label).fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
      TextInput({ text: String(value) })
        .type(InputType.Number)
        .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
        .backgroundColor(Color2.raised).borderRadius(Radius.field)
        .onChange((v: string) => {
          const n: number = Number.parseInt(v, 10);
          if (!Number.isNaN(n)) {
            onChange(n);
          }
        })
    }
    .width('100%')
  }

  @Builder
  ToggleRow(label: string, checked: boolean, onChange: (v: boolean) => void) {
    Row() {
      Text(label).fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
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
}
