import { common } from '@kit.AbilityKit';
import { promptAction } from '@kit.ArkUI';
import { scanBarcode, scanCore } from '@kit.ScanKit';
import { fileIo } from '@kit.CoreFileKit';
import { image } from '@kit.ImageKit';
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
import { StatusCard } from './StatusCard';
import { ProbePanel } from './ProbePanel';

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
  @State private probeResults: ProbeResult[] = [];
  @State private probeVerdict: string = '';
  @State private dialSummary: string = '';
  @State private diagText: string = '';
  @State private probing: boolean = false;
  /** 启动链路的分步错误：任一步失败都原样显示，严禁静默吞掉。 */
  @State private stepError: string = '';
  /** 保活状态对外可见，禁止静默吞错。 */
  @State private keepAliveState: string = 'OFF';
  @State private keepAliveDetail: string = '';
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
    } else {
      this.stopPolling();
    }
  };

  private api: ApiClient = new ApiClient();
  private timer: number = -1;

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

  private async bootstrap(): Promise<void> {
    await SettingsStore.init(this.ctx());
    this.paired = await Credential.paired();
    const token: string | null = await Credential.token();
    if (token !== null) {
      this.api.setToken(token);
    }
    // 回读真实运行态：切 Tab / 重进 App 都不会误显示"未启动"
    this.phase = TunnelBridge.status().phase;
    await this.refreshServer();
    this.startPolling();
  }

  private startPolling(): void {
    if (this.timer >= 0) {
      clearInterval(this.timer);
    }
    // 本地运行但服务端未在线 → 1.5s；已在线 → 10s
    const interval: number = (this.phase === TunnelPhase.RUNNING && !this.serverOnline) ? 1500 : 10000;
    this.timer = setInterval(async () => {
      this.phase = TunnelBridge.status().phase;
      await this.refreshServer();
    }, interval);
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

  private async runProbe(): Promise<void> {
    this.probing = true;
    const port: number = this.localPort();
    const list: ProbeResult[] = [];
    list.push(await PortProbe.probe('127.0.0.1', port));
    const host: string = this.hostIp.trim();
    if (host.length > 0 && host !== '127.0.0.1') {
      list.push(await PortProbe.probe(host, port));
    }
    list.push(await PortProbe.control());
    this.probeResults = list;
    this.probeVerdict = PortProbe.verdict(list);
    this.probing = false;
    this.dialSummary = TunnelBridge.dialSummary(this.ctx().cacheDir);
    this.diagText = TunnelBridge.recentLog(this.ctx().cacheDir, 60);
  }

  private async startTunnel(): Promise<void> {
    this.stepError = '';
    this.detail = '';

    // 步骤 1：读取凭据
    let tunnel: TunnelParams | null = null;
    try {
      tunnel = await Credential.tunnel();
    } catch (error) {
      this.fail('读取凭据异常', error as Error);
      return;
    }
    if (tunnel === null) {
      this.stepError = '[步骤1 读取凭据] 本机没有隧道参数（AssetStore 读出为空），请重新扫码绑定';
      return;
    }
    if (tunnel.server.length === 0 || tunnel.remote_port === 0) {
      this.stepError = '[步骤1 读取凭据] 隧道参数不完整（server 或 remote_port 为空），请重新扫码绑定';
      return;
    }

    this.phase = TunnelPhase.STARTING;

    // 步骤 2：本机探测（失败只记录，不阻断）
    try {
      await this.runProbe();
    } catch (error) {
      this.detail = '本机探测异常（不影响启动）：' + Redactor.clean(String(error));
    }

    // 步骤 3：拼装配置
    let params: TunnelParams = new TunnelParams();
    try {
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
    } catch (error) {
      this.fail('拼装配置异常', error as Error);
      return;
    }

    // 步骤 4：调用原生库（最可能失败的一步，单独 catch）
    let snapshot: TunnelSnapshot = new TunnelSnapshot();
    try {
      snapshot = TunnelBridge.start(params, this.localPort(), this.ctx().cacheDir);
    } catch (error) {
      this.fail('调用 libfrpcbridge.start 异常', error as Error);
      return;
    }
    this.phase = snapshot.phase;
    if (snapshot.phase === TunnelPhase.FAILED) {
      this.stepError = '[步骤4 frpc 启动] ' + (snapshot.error.length > 0 ? snapshot.error : '未返回具体原因');
      this.refreshDiag();
      return;
    }

    // 步骤 5：保活（独立 try-catch，失败绝不阻断隧道）
    if (this.keepAlive) {
      try {
        const status = await KeepAlive.start(this.ctx());
        this.keepAliveState = status.state;
        this.keepAliveDetail = status.detail;
      } catch (error) {
        this.keepAliveState = KeepAliveState.FAILED;
        this.keepAliveDetail = Redactor.clean((error as Error).message);
      }
    } else {
      this.keepAliveState = KeepAliveState.OFF;
      this.keepAliveDetail = '已在设置中关闭';
    }

    // 步骤 6：回读服务端状态
    try {
      await this.refreshServer();
    } catch (error) {
      this.detail = '服务端状态查询失败：' + Redactor.clean(String(error));
    }
    this.refreshDiag();
    this.startPolling();
  }

  private fail(step: string, error: Error): void {
    this.phase = TunnelPhase.FAILED;
    this.stepError = '[' + step + '] ' + Redactor.clean(error.message);
    this.refreshDiag();
  }

  private refreshDiag(): void {
    try {
      this.diagText = TunnelBridge.recentLog(this.ctx().cacheDir, 60);
      this.dialSummary = TunnelBridge.dialSummary(this.ctx().cacheDir);
    } catch (error) {
      this.diagText = '读取诊断日志失败：' + Redactor.clean(String(error));
    }
  }

  private async stopTunnel(): Promise<void> {
    TunnelBridge.stop();
    await KeepAlive.stop(this.ctx());
    this.phase = TunnelPhase.STOPPED;
    this.serverOnline = false;
    this.detail = '隧道已停止';
    this.startPolling();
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
      this.detail = '绑定失败：' + Redactor.clean(String(error));
    }
  }

  private async scanByCamera(): Promise<void> {
    try {
      const options: scanBarcode.ScanOptions = {
        scanTypes: [scanCore.ScanType.ALL],
        enableMultiMode: false,
        enableAlbum: false,
      };
      const result: scanBarcode.ScanResult = await scanBarcode.startScanForResult(this.ctx(), options);
      if (result.originalValue !== undefined && result.originalValue.length > 0) {
        await this.bindFromTicket(result.originalValue);
      }
    } catch (error) {
      this.detail = '扫码取消或失败：' + Redactor.clean(String(error));
    }
  }

  private async scanByAlbum(): Promise<void> {
    try {
      const options: scanBarcode.ScanOptions = {
        scanTypes: [scanCore.ScanType.ALL],
        enableMultiMode: false,
        enableAlbum: true,
      };
      const result: scanBarcode.ScanResult = await scanBarcode.startScanForResult(this.ctx(), options);
      if (result.originalValue !== undefined && result.originalValue.length > 0) {
        await this.bindFromTicket(result.originalValue);
      }
    } catch (error) {
      this.detail = '相册识别取消或失败：' + Redactor.clean(String(error));
    }
  }

  build() {
    Column({ space: Dimens.gap }) {
      Row() {
        Text('连接')
          .fontSize(22)
          .fontWeight(FontWeight.Bold)
          .fontColor(Sky.text)
          .layoutWeight(1)
        Row({ space: 4 }) {
          Button('扫码')
            .fontSize(12).height(32).backgroundColor(Color.Transparent)
            .fontColor(Sky.text).borderWidth(1).borderColor(Sky.outline).borderRadius(10)
            .onClick(() => { this.scanByCamera(); })
          Button('相册')
            .fontSize(12).height(32).backgroundColor(Color.Transparent)
            .fontColor(Sky.text).borderWidth(1).borderColor(Sky.outline).borderRadius(10)
            .onClick(() => { this.scanByAlbum(); })
          Button('设置')
            .fontSize(12).height(32).backgroundColor(Color.Transparent)
            .fontColor(Sky.text).borderWidth(1).borderColor(Sky.outline).borderRadius(10)
            .onClick(() => { this.onOpenSettings(); })
        }
      }
      .width('100%')

      StatusCard({
        healthy: this.paired && this.phase === TunnelPhase.RUNNING && this.serverOnline,
        paired: this.paired,
        phase: this.phase,
        serverOnline: this.serverOnline,
      })

      if (this.keepAliveState !== 'OFF' && this.keepAliveState !== '') {
        Row({ space: 6 }) {
          Text(this.keepAliveState === 'ACTIVE' ? '后台保活：已激活' : ('后台保活：' + this.keepAliveState))
            .fontSize(12)
            .fontColor(this.keepAliveState === 'ACTIVE' ? Sky.aurora : Sky.alert)
          if (this.keepAliveDetail.length > 0) {
            Text('· ' + this.keepAliveDetail)
              .fontSize(12)
              .fontColor(Sky.textDim)
              .layoutWeight(1)
          }
        }
        .width('100%')
      }

      if (this.detail.length > 0) {
        Text(this.detail).fontSize(12).fontColor(Sky.textDim).width('100%')
      }

      Button(this.phase === TunnelPhase.RUNNING ? '停止隧道' : '启动隧道')
        .width('100%')
        .height(46)
        .fontSize(15)
        .fontColor(this.phase === TunnelPhase.RUNNING ? Sky.text : Sky.void)
        .backgroundColor(this.phase === TunnelPhase.RUNNING ? Sky.surfaceAlt : Sky.star)
        .borderRadius(14)
        .onClick(async () => {
          if (this.phase === TunnelPhase.RUNNING) {
            await this.stopTunnel();
          } else {
            await this.startTunnel();
          }
        })

      if (this.stepError.length > 0) {
        Text(this.stepError)
          .fontSize(12)
          .fontFamily('monospace')
          .fontColor(Sky.alert)
          .width('100%')
          .padding(Dimens.radiusSm)
          .borderRadius(Dimens.radiusSm)
          .backgroundColor('#33FF7B72')
      }

      ProbePanel({
        results: this.probeResults,
        verdict: this.probeVerdict,
        dialSummary: this.dialSummary,
        diagText: this.diagText,
        probing: this.probing,
        onTest: () => { this.runProbe(); },
        onRefreshDiag: () => {
          this.diagText = TunnelBridge.recentLog(this.ctx().cacheDir, 60);
          this.dialSummary = TunnelBridge.dialSummary(this.ctx().cacheDir);
        },
      })
    }
    .width('100%')
    .padding(Dimens.page)
    .alignItems(HorizontalAlign.Start)
  }
}
