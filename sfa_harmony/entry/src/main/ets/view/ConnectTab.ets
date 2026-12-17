import { common } from '@kit.AbilityKit';
import { scanBarcode, scanCore } from '@kit.ScanKit';
import { Color2, Type, Radius, Space, Motion } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { Metrics, TunnelParams, TunnelPhase, TunnelSnapshot } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { SettingsStore } from '../service/Storage';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive, KeepAliveState } from '../service/KeepAlive';
import { AppLifecycle } from '../service/AppLifecycle';
import { RuntimeState } from '../service/RuntimeState';
import { AppIcon } from './Icons';

/**
 * 连接页：一屏只讲一件事——隧道是否通。
 *
 * 设计依据（appllama-app-design-skill）：
 *  - 一个焦点：状态卡 + 唯一主按钮；诊断全部收纳到设置
 *  - 状态卡用 surface + hairline，不用渐变（无品牌理由）
 *  - 数字与时间用 tabular 风格，徽章用 Radius.badge
 */
@Component
export struct ConnectTab {
  @Prop hostIp: string;
  @Prop port: string;
  @Prop keepAlive: boolean;
  @Prop autoReconnect: boolean;
  @Prop reloadKey: number;
  // 关键：bound / serverOnline / keepAlive 的真相源在 RuntimeState 单例里。
  // 切 Tab 重建组件时，aboutToAppear 会从全局态立刻恢复，
  // 不会再出现"卡片说正常、三栏说未启动"的分裂。
  @State private phase: TunnelPhase = TunnelPhase.STOPPED;
  @State private serverOnline: boolean = false;
  @State private paired: boolean = false;
  @State private detail: string = '';
  @State private stepError: string = '';
  @State private busy: boolean = false;
  @State private keepAliveActive: boolean = false;
  @State private keepAliveError: string = '';
  @State private pressed: boolean = false;
  @State private metrics: Metrics = new Metrics();
  /** 每次显式刷新 +1：ArkUI 对「多次 await 后批量赋值」不保证立刻重绘，用它强制刷新。 */
  @State private refreshTick: number = 0;
  private runtime: RuntimeState = RuntimeState.get();

  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  /** 绑定/启动后的快速建连追踪剩余次数（每 1.2s 查一次 link/status，直到服务端确认在线）。 */
  private fastRetries: number = 0;
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
      this.tick();
    } else {
      this.stopPolling();
    }
  };

  onOpenSettings: () => void = () => {};

  private ctx(): common.UIAbilityContext {
    return getContext(this) as common.UIAbilityContext;
  }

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
    const waiting: boolean = this.fastRetries > 0
      || (this.phase === TunnelPhase.RUNNING && !this.serverOnline);
    this.timer = setInterval(() => {
      this.tick();
    }, waiting ? 1200 : 10000);
  }

  private async tick(): Promise<void> {
    try {
      this.runtime.syncFromNative(TunnelBridge.status().phase);
      this.phase = this.runtime.localPhase;
      await this.refreshServer();
      await this.refreshMetrics();
      if (this.fastRetries > 0) {
        if (this.serverOnline) {
          this.fastRetries = 0;
          this.startPolling();
        } else {
          this.fastRetries -= 1;
        }
      }
      this.refreshTick += 1;
    } catch (error) {
      // 轮询失败不改 UI，等下一轮
    }
  }

  private async bootstrap(): Promise<void> {
    try {
      await SettingsStore.init(this.ctx());
      // 先用全局态渲染，避免首帧闪"未绑定"
      this.applyRuntime();
      this.paired = await Credential.paired();
      const token: string | null = await Credential.token();
      if (token !== null) {
        this.api.setToken(token);
      }
      this.runtime.bound = this.paired;
      // 再从原生层回读真实相位（组件重建后自愈）
      const phase: TunnelPhase = TunnelBridge.status().phase;
      this.runtime.syncFromNative(phase);
      this.applyRuntime();
      await this.refreshServer();
      await this.refreshMetrics();
      this.startPolling();
    } catch (error) {
      this.stepError = '初始化失败：' + Redactor.clean((error as Error).message);
    }
  }

  /** 把全局态投影到本组件的 @State，保证 UI 与真相源一致。 */
  private applyRuntime(): void {
    this.paired = this.runtime.bound;
    this.phase = this.runtime.localPhase;
    this.serverOnline = this.runtime.serverOnline;
    this.keepAliveActive = this.runtime.keepAlive === KeepAliveState.ACTIVE;
    this.keepAliveError = this.runtime.keepAliveDetail;
    this.refreshTick += 1;
  }

  /** 拉取顶部看板数据；失败保持上次值，不打断用户。 */
  private async refreshMetrics(): Promise<void> {
    try {
      const m: Metrics = await this.api.metrics();
      this.metrics = m;
      // 在线/并行/当前操作全部来自服务端同一真相源
      if (m.tunnel_online) {
        this.runtime.serverOnline = true;
      }
    } catch (error) {
      // 看板失败不影响隧道主流程
    }
  }

  private async refreshServer(): Promise<void> {
    if (!this.paired) {
      this.serverOnline = false;
      return;
    }
    try {
      const status = await this.api.linkStatus();
      this.runtime.serverOnline = status.online === true;
    } catch (error) {
      this.runtime.serverOnline = false;
    }
    this.serverOnline = this.runtime.serverOnline;
  }

  private localPort(): number {
    const value: number = Number.parseInt(this.port, 10);
    return Number.isNaN(value) || value < 1 || value > 65535 ? 42555 : value;
  }

  private async startTunnel(): Promise<void> {
    this.stepError = '';
    this.detail = '';
    this.busy = true;

    let tunnel: TunnelParams | null = null;
    try {
      tunnel = await Credential.tunnel();
    } catch (error) {
      this.fail('读取凭据异常', error as Error);
      this.busy = false;
      return;
    }
    if (tunnel === null || tunnel.server.length === 0 || tunnel.remote_port === 0) {
      this.stepError = '本机没有有效的隧道参数，请重新扫码绑定';
      this.busy = false;
      return;
    }

    this.phase = TunnelPhase.STARTING;
    const params: TunnelParams = new TunnelParams();
    const host: string = this.hostIp.trim();
    params.server = tunnel.server;
    params.server_port = tunnel.server_port;
    params.user = tunnel.user;
    params.secret = tunnel.secret;
    params.token = tunnel.token;
    params.tls = tunnel.tls;
    params.remote_port = tunnel.remote_port;
    params.local_ip = host.length > 0 ? host : '127.0.0.1';
    params.hdc_port = this.localPort();
    params.proxy_metadatas = tunnel.proxy_metadatas;

    let snapshot: TunnelSnapshot = new TunnelSnapshot();
    try {
      snapshot = TunnelBridge.start(params, this.localPort(), this.ctx().cacheDir);
    } catch (error) {
      this.fail('启动隧道失败', error as Error);
      this.busy = false;
      return;
    }
    this.phase = snapshot.phase;
    this.runtime.localPhase = snapshot.phase;
    if (snapshot.phase === TunnelPhase.FAILED) {
      this.stepError = snapshot.error.length > 0 ? snapshot.error : '隧道启动失败，未返回原因';
      this.busy = false;
      return;
    }

    if (this.keepAlive) {
      try {
        const status = await KeepAlive.start(this.ctx());
        this.runtime.keepAlive = status.state;
        this.runtime.keepAliveDetail = status.state === KeepAliveState.ACTIVE ? '' : status.detail;
        this.keepAliveActive = status.state === KeepAliveState.ACTIVE;
        this.keepAliveError = this.runtime.keepAliveDetail;
      } catch (error) {
        this.runtime.keepAlive = KeepAliveState.FAILED;
        this.runtime.keepAliveDetail = Redactor.clean((error as Error).message);
        this.keepAliveActive = false;
        this.keepAliveError = this.runtime.keepAliveDetail;
      }
    }

    await this.refreshServer();
    // 隧道进程刚拉起时 frpc 尚未完成握手：服务端 /link/status 仍可能短暂 offline，
    // 这里显式重投影并开启 12 次 × 1.2s 快速追踪，直到服务端确认在线再恢复 10s 节奏。
    this.applyRuntime();
    if (!this.serverOnline && this.phase === TunnelPhase.RUNNING) {
      this.fastRetries = 12;
    }
    this.startPolling();
    this.refreshTick += 1;
    this.busy = false;
  }

  private fail(step: string, error: Error): void {
    this.phase = TunnelPhase.FAILED;
    this.runtime.localPhase = TunnelPhase.FAILED;
    this.stepError = '[' + step + '] ' + Redactor.clean(error.message);
  }

  private async stopTunnel(): Promise<void> {
    this.busy = true;
    TunnelBridge.stop();
    await KeepAlive.stop(this.ctx());
    this.phase = TunnelPhase.STOPPED;
    this.runtime.localPhase = TunnelPhase.STOPPED;
    this.runtime.serverOnline = false;
    this.runtime.keepAlive = KeepAliveState.OFF;
    this.runtime.keepAliveDetail = '';
    this.serverOnline = false;
    this.keepAliveActive = false;
    this.detail = '隧道已停止';
    this.startPolling();
    this.busy = false;
  }

  private async bindFromTicket(ticket: string): Promise<void> {
    this.detail = '正在兑换配对凭据…';
    try {
      const result = await this.api.claim(ticket);
      await Credential.save(result.device_token, result.tunnel);
      this.api.setToken(result.device_token);
      // 绑定成功后必须立刻刷新全部派生状态：
      // ArkUI 对"多次 await 后再赋值"的 @State 不保证立刻重绘，
      // 这里显式重投影 + 主动拉一次指标，杜绝"要切 Tab 才更新"。
      this.runtime.bound = true;
      this.runtime.localPhase = TunnelPhase.STOPPED;
      this.runtime.serverOnline = false;
      // 先直接写 @State 再 applyRuntime：ArkUI 对「连续 await 后仅改全局对象」不保证立刻重绘，
      // 直接赋值 + refreshTick 自增可确保扫码后「已绑定」立即出现，无需切 Tab。
      this.paired = true;
      this.phase = TunnelPhase.STOPPED;
      this.serverOnline = false;
      this.applyRuntime();
      this.detail = '绑定成功';
      await this.refreshMetrics();
      await this.startTunnel();
      // startTunnel 内部已写全局态；这里再投影一次并强制刷新，确保三栏与主卡片一致
      this.applyRuntime();
      await this.refreshMetrics();
      this.refreshTick += 1;
    } catch (error) {
      this.detail = '绑定失败：' + Redactor.clean((error as Error).message);
    }
  }

  private async scan(): Promise<void> {
    try {
      const options: scanBarcode.ScanOptions = {
        scanTypes: [scanCore.ScanType.ALL],
        enableMultiMode: false,
        enableAlbum: true,
      };
      const result: scanBarcode.ScanResult =
        await scanBarcode.startScanForResult(this.ctx(), options);
      if (result.originalValue !== undefined && result.originalValue.length > 0) {
        await this.bindFromTicket(result.originalValue);
      }
    } catch (error) {
      this.detail = '扫码已取消';
    }
  }

  private healthy(): boolean {
    return this.paired && this.phase === TunnelPhase.RUNNING && this.serverOnline;
  }

  private statusColor(): string {
    if (this.healthy()) {
      return Color2.ok;
    }
    if (this.phase === TunnelPhase.FAILED) {
      return Color2.danger;
    }
    if (this.phase === TunnelPhase.STARTING) {
      return Color2.warn;
    }
    return Color2.labelTertiary;
  }

  private headline(): string {
    if (this.healthy()) {
      return '连接正常';
    }
    if (!this.paired) {
      return '未绑定设备';
    }
    if (this.phase === TunnelPhase.STARTING) {
      return '正在连接';
    }
    if (this.phase === TunnelPhase.FAILED) {
      return '连接失败';
    }
    if (this.phase === TunnelPhase.RUNNING) {
      return '等待服务端确认';
    }
    return '隧道未启动';
  }

  build() {
    Column() {
      // 顶栏：不放大标题，只留右侧两个图标（极简）
      Row() {
        Blank()
        Row({ space: Space.x2 }) {
          this.IconButton('scan', () => { this.scan(); })
          this.IconButton('settings', () => { this.onOpenSettings(); })
        }
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

      Scroll() {
        Column({ space: Space.x3 }) {
          // 状态卡：surface + hairline，无渐变
          Column({ space: Space.x3 }) {
            Row({ space: Space.x2 }) {
              Circle()
                .width(8)
                .height(8)
                .fill(this.statusColor())
              Text(this.headline())
                .fontSize(Type.title)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .layoutWeight(1)
              if (this.keepAliveActive) {
                Text('保活')
                  .fontSize(Type.micro)
                  .fontColor(Color2.ok)
                  .padding({ left: 6, right: 6, top: 2, bottom: 2 })
                  .borderRadius(Radius.badge)
                  .backgroundColor('#263DD68C')
              }
            }
            .width('100%')

            Divider().color(Color2.separator)

            Row() {
              this.StatusCell('绑定', this.paired ? '已绑定' : '未绑定',
                this.paired ? Color2.label : Color2.labelSecondary)
              this.StatusCell('本地', this.phase === TunnelPhase.RUNNING ? '运行中' : '未启动',
                this.phase === TunnelPhase.RUNNING ? Color2.ok : Color2.labelSecondary)
              this.StatusCell('服务端', this.serverOnline ? '在线' : '离线',
                this.serverOnline ? Color2.ok : Color2.labelSecondary)
            }
            .width('100%')
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 实时看板：4 项真实后端数据
          Row({ space: Space.x3 }) {
            this.MetricCell('在线', String(this.metrics.online_devices),
              this.metrics.online_devices > 0 ? Color2.ok : Color2.labelSecondary)
            this.MetricCell('并行',
              this.metrics.parallel + '/' + this.metrics.parallel_max, Color2.label)
            this.MetricCell('业务', this.metrics.farm_enabled ? '开启' : '关闭',
              this.metrics.farm_enabled ? Color2.warn : Color2.labelTertiary)
          }
          .width('100%')
          .padding(Space.x3)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 当前操作（仅在有实际动作时显示，避免常态噪音）
          if (this.metrics.current_action.length > 0 && this.metrics.current_action !== '空闲') {
            Row({ space: Space.x2 }) {
              LoadingProgress().width(13).height(13).color(Color2.accent)
              Text(this.metrics.current_action)
                .fontSize(Type.caption)
                .fontColor(Color2.accent)
                .layoutWeight(1)
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.field)
            .backgroundColor(Color2.accentSoft)
          }

          // 唯一主按钮
          Button(this.phase === TunnelPhase.RUNNING ? '停止隧道' : '启动隧道')
            .width('100%')
            .height(52)
            .fontSize(Type.body)
            .fontWeight(FontWeight.Medium)
            .fontColor(this.phase === TunnelPhase.RUNNING ? Color2.label : '#FFFFFF')
            .backgroundColor(this.phase === TunnelPhase.RUNNING ? Color2.raised : Color2.accent)
            .borderRadius(Radius.pill)
            .enabled(!this.busy)
            .scale({ x: this.pressed ? 0.97 : 1, y: this.pressed ? 0.97 : 1 })
            .animation({ duration: Motion.press, curve: Curve.EaseOut })
            .onTouch((event: TouchEvent) => {
              if (event.type === TouchType.Down) {
                this.pressed = true;
              } else if (event.type === TouchType.Up || event.type === TouchType.Cancel) {
                this.pressed = false;
              }
            })
            .onClick(async () => {
              if (this.busy) {
                return;
              }
              if (this.phase === TunnelPhase.RUNNING) {
                await this.stopTunnel();
              } else {
                await this.startTunnel();
              }
            })

          if (this.busy) {
            Row({ space: Space.x2 }) {
              LoadingProgress().width(14).height(14).color(Color2.accent)
              Text(this.phase === TunnelPhase.RUNNING ? '正在停止…' : '正在启动…')
                .fontSize(Type.caption).fontColor(Color2.labelSecondary)
            }
            .width('100%')
          }

          if (this.stepError.length > 0) {
            Row({ space: Space.x2 }) {
              Text(this.stepError)
                .fontSize(Type.caption)
                .fontColor(Color2.danger)
                .layoutWeight(1)
              Text('查看诊断')
                .fontSize(Type.caption)
                .fontColor(Color2.accent)
                .onClick(() => { this.onOpenSettings(); })
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.field)
            .backgroundColor('#1AF2555A')
          } else if (this.detail.length > 0) {
            Text(this.detail)
              .fontSize(Type.caption)
              .fontColor(Color2.labelSecondary)
              .width('100%')
          }

          if (this.keepAliveError.length > 0) {
            Text('后台保活异常：' + this.keepAliveError)
              .fontSize(Type.micro)
              .fontColor(Color2.warn)
              .width('100%')
          }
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
    .id('connect-tab-' + this.refreshTick)
  }

  @Builder
  IconButton(kind: string, action: () => void) {
    Button({ type: ButtonType.Circle }) {
      AppIcon({ kind: kind, iconSize: 19, color: Color2.label })
    }
    .width(36)
    .height(36)
    .backgroundColor(Color2.raised)
    .onClick(action)
  }

  @Builder
  MetricCell(title: string, value: string, valueColor: string) {
    Column({ space: 3 }) {
      Text(title)
        .fontSize(Type.micro)
        .fontColor(Color2.labelTertiary)
      Text(value)
        .fontSize(Type.title)
        .fontWeight(FontWeight.Medium)
        .fontColor(valueColor)
    }
    .layoutWeight(1)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  StatusCell(title: string, value: string, valueColor: string) {
    Column({ space: 3 }) {
      Text(title)
        .fontSize(Type.micro)
        .fontColor(Color2.labelTertiary)
      Text(value)
        .fontSize(Type.caption)
        .fontWeight(FontWeight.Medium)
        .fontColor(valueColor)
    }
    .layoutWeight(1)
    .alignItems(HorizontalAlign.Start)
  }
}
