import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { ErrorBody, Metrics } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';
import { TunnelWatchdog } from '../service/TunnelWatchdog';
import {
  AppState, KEY_METRICS_REV, KEY_TASK_RUNNING, KEY_TUNNEL_ONLINE,
} from '../service/AppState';

/**
 * Gate 24：种植 Tab 轻量概览（4 Tab 瘦身后的 App 端职责）。
 *
 * App 只保留「核心状态概览 + 一键启停主控」：
 *  - 运行状态 / 当前生效策略与作物 / 下次唤醒倒计时 / 今日收获 · 订单简要汇总；
 *  - 复杂策略配置、24 格数字孪生、花式种植画板、18 种作物保底明细、
 *    好友采集与底层高级参数一律由 Web 端 /app/farm 与 /app/collect 承载（底部一行引导提示）。
 * 省电：本页不再自建 metrics 轮询与 events 长轮询，只消费 Index 共享轮询写入 AppState 的快照；
 * 倒计时 ticker 仅在「有任务且存在 wake_at」时运行，退后台立即停止。
 *
 * 注意（Gate 24 真机回归）：状态卡 5 行必须内联直写 Row/Text —— ArkUI 按值传参的
 * @Builder 不会随状态变量变化刷新（曾导致生效策略/倒计时停留在切页首帧旧值），
 * 与 Gate 8A「禁止按值传参 Builder」结论一致。
 */
function pad2(n: number): string {
  return n.toString().padStart(2, '0');
}

@Component
export struct FarmTab {
  @State private metrics: Metrics = new Metrics();
  @State private running: boolean = false;
  @State private busy: boolean = false;
  @State private countdownText: string = '';
  /** Gate 24：共享快照版本号（Index 每 5 秒前台轮询写入）触发本页重算；本页零独立轮询。 */
  @StorageProp(KEY_METRICS_REV) @Watch('onMetricsChanged') private metricsRev: number = 0;
  @StorageProp(KEY_TUNNEL_ONLINE) private sharedTunnelOnline: boolean = false;
  @StorageProp(KEY_TASK_RUNNING) private sharedTaskRunning: boolean = false;

  private api: ApiClient = new ApiClient();
  private countdownTimer: number = -1;
  /** 启停操作短防抖锁：避免乐观更新被在途共享轮询结果覆盖造成闪跳。 */
  private toggleLockUntil: number = 0;
  private alive: boolean = true;

  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.syncFromShared();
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
  }

  aboutToDisappear(): void {
    this.alive = false;
    AppLifecycle.off(this.lifecycle);
    this.stopCountdown();
  }

  private onMetricsChanged(): void {
    this.syncFromShared();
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

  /** 一次性拉取最新指标（仅启停动作后调用，不构成周期轮询）。 */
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

          // 核心状态概览（只读）
          Column({ space: 2 }) {
            Text('当前状态')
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

          // 轻量引导：App 只做概览与启停，复杂管理交给 Web（无弹窗打扰）
          Text('策略配置、数字孪生、好友采集与保底明细请在网页端 /app/farm · /app/collect 管理。')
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
