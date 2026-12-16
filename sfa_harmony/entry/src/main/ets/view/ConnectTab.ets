import { common } from '@kit.AbilityKit';
import { scanBarcode, scanCore } from '@kit.ScanKit';
import { Sky, Dimens } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { TunnelParams, TunnelPhase, TunnelSnapshot, ProbeResult } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { SettingsStore } from '../service/Storage';
import { TunnelBridge } from '../service/TunnelBridge';
import { PortProbe } from '../service/PortProbe';
import { KeepAlive, KeepAliveState } from '../service/KeepAlive';
import { AppLifecycle } from '../service/AppLifecycle';
import { AppIcon } from './Icons';

/**
 * 连接页：极简三件套（状态卡 + 主按钮 + 轻提示）。
 * 排障工具全部收纳到「设置 → 连接诊断」，首页不再堆叠。
 */
@Component
export struct ConnectTab {
  @Prop hostIp: string;
  @Prop port: string;
  @Prop keepAlive: boolean;
  @Prop autoReconnect: boolean;
  @Prop reloadKey: number;
  @State private phase: TunnelPhase = TunnelPhase.STOPPED;
  @State private serverOnline: boolean = false;
  @State private paired: boolean = false;
  @State private detail: string = '';
  @State private stepError: string = '';
  @State private busy: boolean = false;
  @State private keepAliveState: string = 'OFF';
  @State private keepAliveDetail: string = '';
  @State private breath: number = 1;

  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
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
    const waiting: boolean = this.phase === TunnelPhase.RUNNING && !this.serverOnline;
    this.timer = setInterval(() => {
      this.tick();
    }, waiting ? 1500 : 10000);
  }

  private async tick(): Promise<void> {
    try {
      this.phase = TunnelBridge.status().phase;
      await this.refreshServer();
    } catch (error) {
      // 轮询失败不改变 UI，等下一轮
    }
  }

  private async bootstrap(): Promise<void> {
    try {
      await SettingsStore.init(this.ctx());
      this.paired = await Credential.paired();
      const token: string | null = await Credential.token();
      if (token !== null) {
        this.api.setToken(token);
      }
      this.phase = TunnelBridge.status().phase;
      await this.refreshServer();
      this.startPolling();
    } catch (error) {
      this.stepError = '初始化失败：' + Redactor.clean((error as Error).message);
    }
  }

  private async refreshServer(): Promise<void> {
    if (!this.paired) {
      this.serverOnline = false;
      return;
    }
    try {
      const status = await this.api.linkStatus();
      this.serverOnline = status.online === true;
    } catch (error) {
      this.serverOnline = false;
    }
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
    if (snapshot.phase === TunnelPhase.FAILED) {
      this.stepError = snapshot.error.length > 0 ? snapshot.error : '隧道启动失败，未返回原因';
      this.busy = false;
      return;
    }

    if (this.keepAlive) {
      try {
        const status = await KeepAlive.start(this.ctx());
        this.keepAliveState = status.state;
        this.keepAliveDetail = status.detail;
      } catch (error) {
        this.keepAliveState = KeepAliveState.FAILED;
        this.keepAliveDetail = Redactor.clean((error as Error).message);
      }
    }

    await this.refreshServer();
    this.startPolling();
    this.busy = false;
  }

  private fail(step: string, error: Error): void {
    this.phase = TunnelPhase.FAILED;
    this.stepError = '[' + step + '] ' + Redactor.clean(error.message);
  }

  private async stopTunnel(): Promise<void> {
    this.busy = true;
    TunnelBridge.stop();
    await KeepAlive.stop(this.ctx());
    this.phase = TunnelPhase.STOPPED;
    this.serverOnline = false;
    this.keepAliveState = KeepAliveState.OFF;
    this.detail = '隧道已停止';
    this.startPolling();
    this.busy = false;
  }

  private async bindFromTicket(ticket: string): Promise<void> {
    this.detail = '正在兑换配对凭据…';
    try {
      const result = await this.api.claim(ticket);
      await Credential.save(result.device_token, result.tunnel);
      this.paired = true;
      this.detail = '绑定成功';
      await this.startTunnel();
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

  private accent(): string {
    if (this.healthy()) {
      return Sky.aurora;
    }
    if (this.phase === TunnelPhase.FAILED) {
      return Sky.alert;
    }
    if (this.phase === TunnelPhase.STARTING) {
      return Sky.comet;
    }
    return Sky.star;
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

  private caption(): string {
    const bound: string = this.paired ? '已绑定' : '未绑定';
    let local: string = '未启动';
    if (this.phase === TunnelPhase.RUNNING) {
      local = '运行中';
    } else if (this.phase === TunnelPhase.STARTING) {
      local = '启动中';
    } else if (this.phase === TunnelPhase.FAILED) {
      local = '失败';
    }
    return bound + '　·　' + local + '　·　' + (this.serverOnline ? '服务端在线' : '服务端离线');
  }

  build() {
    Column() {
      // ---------- 顶栏 ----------
      Row() {
        Text('连接')
          .fontSize(22)
          .fontWeight(FontWeight.Bold)
          .fontColor(Sky.text)
          .layoutWeight(1)

        Row({ space: 8 }) {
          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'scan', iconSize: 20, color: Sky.text })
          }
          .width(38).height(38)
          .backgroundColor('#1AFFFFFF')
          .onClick(() => { this.scan(); })

          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'settings', iconSize: 20, color: Sky.text })
          }
          .width(38).height(38)
          .backgroundColor('#1AFFFFFF')
          .onClick(() => { this.onOpenSettings(); })
        }
      }
      .width('100%')
      .padding({ top: 8, bottom: 12 })

      // ---------- 可滚动内容区 ----------
      Scroll() {
        Column({ space: Dimens.gap }) {
          // 状态主卡片：微透玻璃质感
          Column({ space: 12 }) {
            Row({ space: 9 }) {
              Circle()
                .width(9).height(9)
                .fill(this.accent())
                .opacity(this.healthy() ? 1 : this.breath)
              Text(this.headline())
                .fontSize(19)
                .fontWeight(FontWeight.Medium)
                .fontColor(Sky.text)
              Blank()
              if (this.keepAliveState === KeepAliveState.ACTIVE) {
                // 保活降级为一枚轻量徽章，不再堆行
                Text('保活中')
                  .fontSize(10)
                  .fontColor(Sky.aurora)
                  .padding({ left: 7, right: 7, top: 2, bottom: 2 })
                  .borderRadius(8)
                  .backgroundColor('#2634D399')
              }
            }
            .width('100%')

            Text(this.caption())
              .fontSize(13)
              .fontColor(Sky.textDim)
              .width('100%')
          }
          .width('100%')
          .padding(18)
          .borderRadius(18)
          .border({ width: 1, color: '#1FFFFFFF' })
          .linearGradient({
            angle: 135,
            colors: [[Index.alpha(this.accent(), 0.16), 0.0], [Sky.surface, 1.0]],
          })
          .onAppear(() => {
            if (!this.healthy()) {
              animateTo({
                duration: 1700, iterations: -1, curve: Curve.EaseInOut,
                playMode: PlayMode.Alternate,
              }, () => { this.breath = 0.4; });
            }
          })

          // 唯一主操作按钮
          Button(this.phase === TunnelPhase.RUNNING ? '停止隧道' : '启动隧道')
            .width('100%')
            .height(50)
            .fontSize(16)
            .fontWeight(FontWeight.Medium)
            .fontColor(this.phase === TunnelPhase.RUNNING ? Sky.text : Sky.void)
            .backgroundColor(this.phase === TunnelPhase.RUNNING ? '#1AFFFFFF' : Sky.star)
            .borderRadius(15)
            .enabled(!this.busy)
            .stateEffect(true)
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
            Row({ space: 8 }) {
              LoadingProgress().width(16).height(16).color(Sky.star)
              Text(this.phase === TunnelPhase.RUNNING ? '正在停止…' : '正在启动…')
                .fontSize(12).fontColor(Sky.textDim)
            }
            .width('100%')
          }

          // 仅失败时出现一行轻提示
          if (this.stepError.length > 0) {
            Row({ space: 6 }) {
              Text(this.stepError)
                .fontSize(12)
                .fontColor(Sky.alert)
                .layoutWeight(1)
              Text('查看诊断')
                .fontSize(12)
                .fontColor(Sky.comet)
                .onClick(() => { this.onOpenSettings(); })
            }
            .width('100%')
            .padding(10)
            .borderRadius(10)
            .backgroundColor('#26FF7B72')
          } else if (this.detail.length > 0) {
            Text(this.detail).fontSize(12).fontColor(Sky.textDim).width('100%')
          }

          if (this.keepAliveState === KeepAliveState.FAILED) {
            Text('后台保活失败：' + this.keepAliveDetail)
              .fontSize(12).fontColor(Sky.alert).width('100%')
          }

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

/** 仅用于状态卡片渐变的辅助。 */
class Index {
  static alpha(hex: string, a: number): string {
    return '#' + Math.round(a * 255).toString(16).padStart(2, '0') + hex.substring(1);
  }
}
