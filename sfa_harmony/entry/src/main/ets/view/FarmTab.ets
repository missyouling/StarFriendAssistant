import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import {
  CropChoice, ErrorBody, FarmPatchOptions, FarmSchema, Metrics,
} from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';
import { TunnelWatchdog } from '../service/TunnelWatchdog';
import {
  AppState, KEY_METRICS_REV, KEY_TASK_RUNNING, KEY_TUNNEL_ONLINE,
} from '../service/AppState';

/**
 * Gate 24B：种植 Tab —— 轻量概览 + 简化版种植控制区（App ↔ Web 双向实时同步）。
 *
 * App 只保留高频核心控制：
 *  - 核心状态概览：运行状态 / 生效策略与循环作物 / 下次唤醒倒计时 / 今日收获·播种 / 花园订单；
 *  - 种植策略切换（极速冲级 / 昼夜分时 / 长效省电 / 单作物循环 + 已解锁花种选择）；
 *  - 快捷开关：自动提交花园订单（farm.order_auto_submit）、自动好友采集（collect.enabled）
 *    与好友采集只读摘要（时段 + 今日配额 X/200）；
 *  - 数字孪生画板 / 保底明细大表 / 底层滑速等重型模块仍由 Web 端 /app/farm · /app/collect 承载。
 *
 * 数据来源：Index 共享轮询写入 AppState 的 metrics 快照（5s，仅本 Tab 激活且前台时运行）；
 * 写操作全部走与 Web 同一接口（PUT /api/v1/twin/policy、PUT /api/v1/config/farm 字段级合并、
 * PATCH /api/v1/collect/config），保存后立即 refreshOnce 拉最新快照，双端互不覆盖。
 *
 * ArkUI 铁律（Gate 8A / 24 / 24B）：动态文案一律内联直写 Row/Text，严禁使用按值传参的 Builder 渲染动态状态。
 */
class StrategyOption {
  mode: string = '';
  label: string = '';

  constructor(mode: string, label: string) {
    this.mode = mode;
    this.label = label;
  }
}

const STRATEGY_OPTIONS: StrategyOption[] = [
  new StrategyOption('fast_leveling', '极速冲级'),
  new StrategyOption('day_night', '昼夜分时'),
  new StrategyOption('long_cycle', '长效省电'),
  new StrategyOption('single_crop', '单作物循环'),
];

function pad2(n: number): string {
  return n.toString().padStart(2, '0');
}

@Component
export struct FarmTab {
  @State private metrics: Metrics = new Metrics();
  @State private running: boolean = false;
  @State private busy: boolean = false;
  @State private countdownText: string = '';
  /** 简化控制区：策略 / 订单自动提交 / 自动好友采集 / 已解锁花种列表。 */
  @State private policyMode: string = '';
  @State private policyBusy: boolean = false;
  @State private orderAutoOn: boolean = false;
  @State private orderBusy: boolean = false;
  @State private collectOn: boolean = false;
  @State private collectBusy: boolean = false;
  @State private cropBusy: boolean = false;
  @State private cropChoices: CropChoice[] = [];
  @State private cropChoicesLoaded: boolean = false;
  /** Gate 24B：共享快照版本号（Index 每 5 秒前台轮询写入）触发本页重算；本页零独立轮询。 */
  @StorageProp(KEY_METRICS_REV) @Watch('onMetricsChanged') private metricsRev: number = 0;
  @StorageProp(KEY_TUNNEL_ONLINE) private sharedTunnelOnline: boolean = false;
  @StorageProp(KEY_TASK_RUNNING) @Watch('onSharedRunningChanged') private sharedTaskRunning: boolean = false;

  private api: ApiClient = new ApiClient();
  private countdownTimer: number = -1;
  /** 启停操作短防抖锁：避免乐观更新被在途共享轮询结果覆盖造成闪跳。 */
  private toggleLockUntil: number = 0;
  private alive: boolean = true;

  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.syncFromShared();
      this.loadCropChoices();
      this.startCountdownIfNeeded();
    } else {
      // 退后台/熄屏：停止倒计时 UI 刷新（任务本身由服务端与隧道保活托管）
      this.stopCountdown();
    }
  };

  aboutToAppear(): void {
    this.alive = true;
    AppLifecycle.on(this.lifecycle);
    AppState.ensureDefaults();
    this.refreshToken();
    this.syncFromShared();
    this.loadCropChoices();
  }

  aboutToDisappear(): void {
    this.alive = false;
    AppLifecycle.off(this.lifecycle);
    this.stopCountdown();
  }

  private onMetricsChanged(): void {
    this.syncFromShared();
  }

  /** 连接 Tab 顶栏 ⏻ 切换自动种植后立即联动本页运行态徽标/主控按钮。 */
  private onSharedRunningChanged(): void {
    if (Date.now() >= this.toggleLockUntil) {
      this.running = this.sharedTaskRunning;
    }
  }

  private async refreshToken(): Promise<void> {
    try {
      const token: string | null = await Credential.token();
      if (token !== null && token.length > 0) {
        this.api.setToken(token);
      }
    } catch (error) {
      // 未绑定/读取失败：操作时再试
    }
  }

  /** 从 AppState 共享快照投影本页 @State（切 Tab 重建后首帧即正确）。 */
  private syncFromShared(): void {
    const latest: Metrics | null = AppState.latestMetrics();
    if (latest !== null) {
      this.metrics = latest;
      if (!this.policyBusy) {
        this.policyMode = latest.farm_policy_mode;
      }
      if (!this.orderBusy) {
        this.orderAutoOn = latest.order_auto_submit;
      }
      if (!this.collectBusy) {
        this.collectOn = latest.collect_enabled;
      }
    }
    if (Date.now() >= this.toggleLockUntil) {
      this.running = this.sharedTaskRunning;
    }
    this.paintCountdown();
    this.startCountdownIfNeeded();
  }

  private tunnelOnline(): boolean {
    return this.sharedTunnelOnline || this.metrics.tunnel_online === true;
  }

  private wakeLeftSeconds(): number {
    const wakeAt: number = Number(this.metrics.wake_at || 0);
    if (!Number.isFinite(wakeAt) || wakeAt <= 0) {
      return -1;
    }
    return Math.floor(wakeAt) - Math.floor(Date.now() / 1000);
  }

  private paintCountdown(): void {
    if (this.metrics.resume_waiting) {
      this.countdownText = '等待隧道恢复后自动继续…';
      return;
    }
    const left: number = this.wakeLeftSeconds();
    if (left < 0) {
      this.countdownText = '';
      return;
    }
    if (left <= 0) {
      this.countdownText = '即将唤醒';
      return;
    }
    const hhmmss: string = pad2(Math.floor(left / 3600)) + ':'
      + pad2(Math.floor((left % 3600) / 60)) + ':' + pad2(left % 60);
    this.countdownText = '约 ' + hhmmss + ' 后';
  }

  /** Gate 24：倒计时 ticker 仅在 wake_at>0 且前台时运行，其余时间 0 定时器。 */
  private startCountdownIfNeeded(): void {
    if (!this.alive) {
      return;
    }
    const need: boolean = this.wakeLeftSeconds() >= 0 && AppLifecycle.isForeground();
    if (need) {
      if (this.countdownTimer < 0) {
        this.countdownTimer = setInterval(() => {
          this.paintCountdown();
          if (this.wakeLeftSeconds() < 0) {
            this.stopCountdown();
          }
        }, 1000);
      }
    } else {
      this.stopCountdown();
    }
  }

  private stopCountdown(): void {
    if (this.countdownTimer >= 0) {
      clearInterval(this.countdownTimer);
      this.countdownTimer = -1;
    }
  }

  /** 把服务端错误文本解析成可读中文：优先取 JSON 的 msg 字段，绝不把整段 JSON 直接展示。 */
  private friendlyError(raw: string): string {
    try {
      const start: number = raw.indexOf('{');
      if (start >= 0) {
        const obj: ErrorBody = JSON.parse(raw.substring(start)) as ErrorBody;
        if (obj.msg !== undefined && obj.msg.length > 0) {
          return obj.msg;
        }
        if (obj.detail !== undefined && obj.detail.length > 0) {
          return obj.detail;
        }
      }
    } catch (error) {
      // 非 JSON，退回清理后的原文
    }
    return Redactor.clean(raw).slice(0, 120);
  }

  /** 被其他设备顶号 / 被解绑 / 切通道：交给看门狗统一熔断并清凭据。返回 true 表示已处理。 */
  private handleKickedOut(error: Object): boolean {
    const text: string = (error as Error).message;
    if (text.indexOf('STALE_AUTH') >= 0) {
      return false;
    }
    const code: string = TunnelWatchdog.authRevokeCode(text);
    if (code.length === 0) {
      return false;
    }
    TunnelWatchdog.onDetectedRevoke(code);
    promptAction.showToast({ message: TunnelWatchdog.revokeMessage(code),
      duration: 3000, bottom: '18vp' });
    return true;
  }

  /** 一次性拉取最新指标（仅启停/保存动作后调用，不构成周期轮询）。 */
  private async refreshOnce(): Promise<void> {
    try {
      await this.refreshToken();
      const m: Metrics = await this.api.metrics();
      if (this.alive) {
        AppState.publishMetrics(m);
        this.syncFromShared();
      }
    } catch (error) {
      // 保留上次快照，下一次共享轮询自动校正
    }
  }

  /** 拉取已解锁作物列表（单作物循环选择器数据源；失败静默，下次进出本页再试）。 */
  private async loadCropChoices(): Promise<void> {
    if (this.cropChoicesLoaded) {
      return;
    }
    try {
      await this.refreshToken();
      const schema: FarmSchema = await this.api.farmSchema();
      const unlocked: CropChoice[] = [];
      for (const item of schema.crops) {
        if (item.unlocked) {
          unlocked.push(item);
        }
      }
      if (this.alive) {
        this.cropChoices = unlocked;
        this.cropChoicesLoaded = true;
      }
    } catch (error) {
      // 未绑定/网络异常：保留空列表，下次进入种植 Tab 再试
    }
  }

  /** 一键启动 / 停止主控（带 in-flight 防连点与乐观更新回滚）。 */
  private async toggleTask(): Promise<void> {
    if (this.busy) {
      return;
    }
    const wantRun: boolean = !this.running;
    if (wantRun && !this.tunnelOnline()) {
      promptAction.showToast({ message: '请先在「连接」页启动隧道，在线后才能开始种植',
        duration: 1800, bottom: '18vp' });
      return;
    }
    this.busy = true;
    this.running = wantRun;
    this.toggleLockUntil = Date.now() + 4000;
    AppState.optimisticRunning(wantRun);
    try {
      await this.refreshToken();
      if (wantRun) {
        await this.api.startTask();
      } else {
        await this.api.stopTask();
      }
      promptAction.showToast({ message: wantRun ? '开始种植已下发' : '停止种植已下发',
        duration: 1400, bottom: '18vp' });
      await this.refreshOnce();
    } catch (error) {
      if (!this.handleKickedOut(error)) {
        const text: string = Redactor.clean((error as Error).message);
        promptAction.showToast({
          message: (wantRun ? '启动失败：' : '停止失败：') + this.friendlyError(text),
          duration: 1800, bottom: '18vp',
        });
      }
      // 回滚乐观更新；若为「未设置循环作物」等 400，保持停止态
      this.running = !wantRun;
      AppState.optimisticRunning(!wantRun);
      await this.refreshOnce();
    }
    this.toggleLockUntil = 0;
    this.busy = false;
  }

  private strategyLabel(mode: string): string {
    for (const opt of STRATEGY_OPTIONS) {
      if (opt.mode === mode) {
        return opt.label;
      }
    }
    return mode;
  }

  /** 切换种植策略（PUT /api/v1/twin/policy，与 Web /app/farm 同一持久化接口）。 */
  private async selectStrategy(mode: string): Promise<void> {
    if (this.policyBusy || this.policyMode === mode) {
      return;
    }
    this.policyBusy = true;
    const previous: string = this.policyMode;
    this.policyMode = mode;
    try {
      await this.refreshToken();
      await this.api.updatePolicyMode(mode);
      promptAction.showToast({ message: '策略已切换为「' + this.strategyLabel(mode) + '」',
        duration: 1400, bottom: '18vp' });
      await this.refreshOnce();
    } catch (error) {
      this.policyMode = previous;
      if (!this.handleKickedOut(error)) {
        const text: string = Redactor.clean((error as Error).message);
        promptAction.showToast({ message: '策略切换失败：' + this.friendlyError(text),
          duration: 2000, bottom: '18vp' });
      }
      await this.refreshOnce();
    }
    this.policyBusy = false;
  }

  /** 单作物循环：选择目标花种（局部字段补丁仅提交 crop/minutes，不覆盖其他种植参数）。 */
  private async selectCrop(choice: CropChoice): Promise<void> {
    if (this.cropBusy || this.metrics.farm_crop === choice.name) {
      return;
    }
    this.cropBusy = true;
    try {
      await this.refreshToken();
      const patch: FarmPatchOptions = new FarmPatchOptions();
      patch.crop = choice.name;
      patch.minutes = Math.max(1, Math.round(choice.minutes));
      await this.api.patchFarmFields(patch);
      promptAction.showToast({ message: '循环作物已设为「' + choice.name + '」',
        duration: 1400, bottom: '18vp' });
      await this.refreshOnce();
    } catch (error) {
      if (!this.handleKickedOut(error)) {
        const text: string = Redactor.clean((error as Error).message);
        promptAction.showToast({ message: '保存作物失败：' + this.friendlyError(text),
          duration: 2000, bottom: '18vp' });
      }
      await this.refreshOnce();
    }
    this.cropBusy = false;
  }

  /** 自动提交花园订单开关（farm.order_auto_submit，局部补丁字段级合并）。 */
  private async onOrderAutoChange(next: boolean): Promise<void> {
    if (this.orderBusy || this.orderAutoOn === next) {
      return;
    }
    this.orderBusy = true;
    this.orderAutoOn = next;
    try {
      await this.refreshToken();
      const patch: FarmPatchOptions = new FarmPatchOptions();
      patch.order_auto_submit = next;
      await this.api.patchFarmFields(patch);
      promptAction.showToast({ message: next ? '已开启自动提交花园订单' : '已关闭自动提交花园订单',
        duration: 1400, bottom: '18vp' });
      await this.refreshOnce();
    } catch (error) {
      this.orderAutoOn = !next;
      if (!this.handleKickedOut(error)) {
        const text: string = Redactor.clean((error as Error).message);
        promptAction.showToast({ message: '设置失败：' + this.friendlyError(text),
          duration: 2000, bottom: '18vp' });
      }
      await this.refreshOnce();
    }
    this.orderBusy = false;
  }

  /** 自动好友采集开关（PATCH /api/v1/collect/config，与 Web /app/collect 同一接口）。 */
  private async onCollectEnabledChange(next: boolean): Promise<void> {
    if (this.collectBusy || this.collectOn === next) {
      return;
    }
    this.collectBusy = true;
    this.collectOn = next;
    try {
      await this.refreshToken();
      await this.api.patchCollectEnabled(next);
      promptAction.showToast({ message: next ? '已开启自动好友采集' : '已关闭自动好友采集',
        duration: 1400, bottom: '18vp' });
      await this.refreshOnce();
    } catch (error) {
      this.collectOn = !next;
      if (!this.handleKickedOut(error)) {
        const text: string = Redactor.clean((error as Error).message);
        promptAction.showToast({ message: '设置失败：' + this.friendlyError(text),
          duration: 2000, bottom: '18vp' });
      }
      await this.refreshOnce();
    }
    this.collectBusy = false;
  }

  private orderSummaryText(): string {
    const slots: number = Number(this.metrics.order_slots || 0);
    if (slots <= 0) {
      return '—';
    }
    return '待提交 ' + Number(this.metrics.order_ready || 0) + ' / ' + slots + ' 槽位';
  }

  private strategyText(): string {
    return this.metrics.farm_strategy.length > 0 ? this.metrics.farm_strategy : '—';
  }

  private cropText(): string {
    return this.metrics.farm_crop.length > 0 ? this.metrics.farm_crop : '未设置';
  }

  private collectSummaryText(): string {
    const windowText: string = this.metrics.collect_window.length > 0
      ? this.metrics.collect_window
      : (this.metrics.collect_schedule_label.length > 0 ? this.metrics.collect_schedule_label : '—');
    const used: number = Number(this.metrics.collect_quota_used || 0);
    const cap: number = Number(this.metrics.collect_quota_cap || 0) > 0
      ? Number(this.metrics.collect_quota_cap) : 200;
    return '时段 ' + windowText + ' · 今日配额 ' + used + ' / ' + cap;
  }

  build() {
    Column() {
      Scroll() {
        Column({ space: Space.x3 }) {
          // 标题 + 运行态徽标
          Row({ space: Space.x2 }) {
            Text('种植')
              .fontSize(Type.display)
              .fontWeight(FontWeight.Bold)
              .fontColor(Color2.label)
            Blank()
            Text(this.running ? '运行中' : '已停止')
              .fontSize(Type.micro)
              .fontWeight(FontWeight.Medium)
              .fontColor(this.running ? Color2.ok : Color2.labelTertiary)
              .padding({ left: 10, right: 10, top: 4, bottom: 4 })
              .borderRadius(Radius.badge)
              .backgroundColor(this.running ? Color2.okSoft : Color2.raised)
          }
          .width('100%')
          .padding({ top: Space.x2, bottom: Space.x1 })

          // 顶部提示条：等待隧道恢复 / 下次唤醒倒计时
          if (this.metrics.resume_waiting || this.countdownText.length > 0) {
            Row({ space: Space.x2 }) {
              Circle()
                .width(7)
                .height(7)
                .fill(this.metrics.resume_waiting ? Color2.warn : Color2.accent)
              Text(this.metrics.resume_waiting
                ? '等待隧道恢复后自动继续…'
                : ('下次唤醒：' + this.countdownText))
                .fontSize(Type.caption)
                .fontColor(this.metrics.resume_waiting ? Color2.warn : Color2.accent)
                .layoutWeight(1)
                .fontFeature('"tnum" on')
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.field)
            .backgroundColor(this.metrics.resume_waiting ? Color2.dangerSoft : Color2.accentSoft)
            .border({ width: 1, color: Color2.hairline })
          }

          // 主控卡：运行状态 + 一键启动/停止
          Column({ space: Space.x3 }) {
            Row({ space: Space.x2 }) {
              Column({ space: 3 }) {
                Row({ space: Space.x2 }) {
                  Circle()
                    .width(8)
                    .height(8)
                    .fill(this.running ? Color2.ok : Color2.labelTertiary)
                  Text(this.running ? '自动种植运行中' : '自动种植已停止')
                    .fontSize(Type.body)
                    .fontWeight(FontWeight.Medium)
                    .fontColor(Color2.label)
                }
                .alignItems(VerticalAlign.Center)

                Text(this.metrics.current_action.length > 0 && this.metrics.current_action !== '空闲'
                  ? this.metrics.current_action
                  : (this.tunnelOnline() ? '隧道在线，可随时开始' : '隧道未在线，请先在「连接」页启动隧道'))
                  .fontSize(Type.micro)
                  .fontColor(this.tunnelOnline() ? Color2.labelTertiary : Color2.warn)
                  .maxLines(2)
                  .textOverflow({ overflow: TextOverflow.Ellipsis })
              }
              .alignItems(HorizontalAlign.Start)
              .layoutWeight(1)
            }
            .width('100%')

            Button({ type: ButtonType.Capsule }) {
              Text(this.busy ? '正在下发…' : (this.running ? '停止种植' : '开始种植'))
                .fontSize(Type.body)
                .fontWeight(FontWeight.Medium)
                .fontColor(this.running ? Color2.danger : '#FFFFFF')
            }
            .width('100%')
            .height(48)
            .backgroundColor(this.running ? Color2.dangerSoft : Color2.accentFill)
            .enabled(!this.busy && (this.running || this.tunnelOnline()))
            .opacity((!this.busy && (this.running || this.tunnelOnline())) ? 1 : 0.45)
            .accessibilityText(this.running ? '停止种植' : '开始种植')
            .onClick(() => { this.toggleTask(); })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 核心状态概览（只读；全部内联直写保证实时刷新）
          Column({ space: 2 }) {
            Text('核心状态概览')
              .fontSize(Type.caption)
              .fontColor(Color2.labelSecondary)
              .width('100%')
              .padding({ bottom: 2 })

            Row() {
              Text('生效策略')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
              Blank()
              Text(this.strategyText())
                .fontSize(Type.caption)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .fontFeature('"tnum" on')
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .constraintSize({ maxWidth: '62%' })
            }
            .width('100%')
            .padding({ top: 6, bottom: 6 })

            Divider().color(Color2.separator)

            Row() {
              Text('循环作物')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
              Blank()
              Text(this.cropText())
                .fontSize(Type.caption)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .fontFeature('"tnum" on')
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .constraintSize({ maxWidth: '62%' })
            }
            .width('100%')
            .padding({ top: 6, bottom: 6 })

            Divider().color(Color2.separator)

            Row() {
              Text('下次唤醒')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
              Blank()
              Text(this.countdownText.length > 0 ? this.countdownText : '—')
                .fontSize(Type.caption)
                .fontWeight(FontWeight.Normal)
                .fontColor(Color2.labelSecondary)
                .fontFeature('"tnum" on')
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .constraintSize({ maxWidth: '62%' })
            }
            .width('100%')
            .padding({ top: 6, bottom: 6 })

            Divider().color(Color2.separator)

            Row() {
              Text('今日收获 / 播种')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
              Blank()
              Text(Number(this.metrics.today_harvested || 0) + ' 朵 · '
                + Number(this.metrics.today_planted || 0) + ' 块')
                .fontSize(Type.caption)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .fontFeature('"tnum" on')
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .constraintSize({ maxWidth: '62%' })
            }
            .width('100%')
            .padding({ top: 6, bottom: 6 })

            Divider().color(Color2.separator)

            Row() {
              Text('花园订单')
                .fontSize(Type.caption)
                .fontColor(Color2.labelTertiary)
              Blank()
              Text(this.orderSummaryText())
                .fontSize(Type.caption)
                .fontWeight(FontWeight.Normal)
                .fontColor(Color2.labelSecondary)
                .fontFeature('"tnum" on')
                .maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
                .constraintSize({ maxWidth: '62%' })
            }
            .width('100%')
            .padding({ top: 6, bottom: 6 })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 简化版种植控制 · 策略切换（与 Web /app/farm 同源持久化）
          Column({ space: Space.x2 }) {
            Row() {
              Text('种植策略')
                .fontSize(Type.caption)
                .fontColor(Color2.labelSecondary)
              Blank()
              if (this.policyBusy) {
                LoadingProgress()
                  .width(14)
                  .height(14)
                  .color(Color2.accent)
              }
            }
            .width('100%')

            Flex({ wrap: FlexWrap.Wrap }) {
              ForEach(STRATEGY_OPTIONS, (opt: StrategyOption) => {
                Text(opt.label)
                  .fontSize(Type.caption)
                  .fontWeight(this.policyMode === opt.mode ? FontWeight.Medium : FontWeight.Normal)
                  .fontColor(this.policyMode === opt.mode ? Color2.accent : Color2.labelSecondary)
                  .padding({ left: 12, right: 12, top: 7, bottom: 7 })
                  .borderRadius(Radius.badge)
                  .backgroundColor(this.policyMode === opt.mode ? Color2.accentSoft : Color2.raised)
                  .margin({ right: 8, bottom: 8 })
                  .opacity(this.policyBusy ? 0.55 : 1)
                  .onClick(() => { this.selectStrategy(opt.mode); })
              }, (opt: StrategyOption) => opt.mode)
            }
            .width('100%')

            Text(this.policyMode === 'single_crop'
              ? '单作物循环：只种下方选中的一种花（每日按成熟时间循环）。'
              : (this.policyMode === 'fast_leveling'
                ? '极速冲级：优先高星高经验作物，集中资源快速升阶。'
                : (this.policyMode === 'day_night'
                  ? '昼夜分时：白天种高价值短周期作物，夜间切长周期省电。'
                  : (this.policyMode === 'long_cycle'
                    ? '长效省电：只用长周期作物，减少上线次数与电量消耗。'
                    : '策略由 Web 端自定义配田，App 端仅可切换到预设策略。'))))
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
              .width('100%')
              .lineHeight(18)

            if (this.policyMode === 'single_crop') {
              Divider().color(Color2.separator).margin({ top: 4, bottom: 4 })
              Row() {
                Text('循环花种')
                  .fontSize(Type.caption)
                  .fontColor(Color2.labelSecondary)
                Blank()
                if (this.cropBusy) {
                  LoadingProgress()
                    .width(14)
                    .height(14)
                    .color(Color2.accent)
                }
              }
              .width('100%')

              if (!this.cropChoicesLoaded) {
                Text('正在读取已解锁作物…')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                  .width('100%')
              } else if (this.cropChoices.length === 0) {
                Text('暂无已解锁作物，请在网页端 /app/farm 解锁或校准。')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                  .width('100%')
              } else {
                Flex({ wrap: FlexWrap.Wrap }) {
                  ForEach(this.cropChoices, (item: CropChoice) => {
                    Text(item.name)
                      .fontSize(Type.caption)
                      .fontWeight(this.metrics.farm_crop === item.name ? FontWeight.Medium : FontWeight.Normal)
                      .fontColor(this.metrics.farm_crop === item.name ? Color2.accent : Color2.labelSecondary)
                      .padding({ left: 12, right: 12, top: 7, bottom: 7 })
                      .borderRadius(Radius.badge)
                      .backgroundColor(this.metrics.farm_crop === item.name ? Color2.accentSoft : Color2.raised)
                      .margin({ right: 8, bottom: 8 })
                      .opacity(this.cropBusy ? 0.55 : 1)
                      .onClick(() => { this.selectCrop(item); })
                  }, (item: CropChoice) => item.crop_code + ':' + item.name)
                }
                .width('100%')
              }
            }
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 简化版种植控制 · 快捷开关（订单自动提交 / 自动好友采集）
          Column({ space: Space.x2 }) {
            Text('快捷开关')
              .fontSize(Type.caption)
              .fontColor(Color2.labelSecondary)
              .width('100%')

            Row({ space: Space.x2 }) {
              Column({ space: 2 }) {
                Text('自动提交花园订单')
                  .fontSize(Type.body)
                  .fontColor(Color2.label)
                Text('订单气泡出现绿勾时自动提交')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
              }
              .alignItems(HorizontalAlign.Start)
              .layoutWeight(1)

              if (this.orderBusy) {
                LoadingProgress()
                  .width(16)
                  .height(16)
                  .color(Color2.accent)
              }
              Toggle({ type: ToggleType.Switch, isOn: this.orderAutoOn })
                .selectedColor(Color2.accent)
                .enabled(!this.orderBusy)
                .onChange((isOn: boolean) => { this.onOrderAutoChange(isOn); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })

            Divider().color(Color2.separator)

            Row({ space: Space.x2 }) {
              Column({ space: 2 }) {
                Text('自动好友采集')
                  .fontSize(Type.body)
                  .fontColor(Color2.label)
                Text(this.collectSummaryText())
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                  .fontFeature('"tnum" on')
                  .maxLines(2)
                  .textOverflow({ overflow: TextOverflow.Ellipsis })
              }
              .alignItems(HorizontalAlign.Start)
              .layoutWeight(1)

              if (this.collectBusy) {
                LoadingProgress()
                  .width(16)
                  .height(16)
                  .color(Color2.accent)
              }
              Toggle({ type: ToggleType.Switch, isOn: this.collectOn })
                .selectedColor(Color2.accent)
                .enabled(!this.collectBusy)
                .onChange((isOn: boolean) => { this.onCollectEnabledChange(isOn); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })

            if (this.collectOn) {
              Row({ space: Space.x2 }) {
                Text('模式')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                Blank()
                Text((this.metrics.collect_schedule_label.length > 0
                  ? this.metrics.collect_schedule_label : '定时') + ' · ' + this.collectSummaryText())
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
                  .maxLines(1)
                  .textOverflow({ overflow: TextOverflow.Ellipsis })
              }
              .width('100%')
              .padding({ top: 2 })
            }
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 轻量引导：重型配置与明细留给 Web 端（无弹窗打扰）
          Text('数字孪生、保底明细与底层参数请在网页端 /app/farm · /app/collect 管理。')
            .fontSize(Type.micro)
            .fontColor(Color2.labelTertiary)
            .lineHeight(18)
            .width('100%')
            .padding({ top: Space.x1, left: Space.x1, right: Space.x1 })

          Blank().height(Space.x3)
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
}
