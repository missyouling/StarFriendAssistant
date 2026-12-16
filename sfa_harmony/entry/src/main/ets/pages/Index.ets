import { common } from '@kit.AbilityKit';
import { Sky, Dimens } from '../common/Theme';
import { SettingsStore } from '../service/Storage';
import { NetworkWatcher } from '../service/NetworkWatcher';
import { Credential } from '../service/Credential';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive } from '../service/KeepAlive';
import { ConnectTab } from '../view/ConnectTab';
import { ControlTab } from '../view/ControlTab';
import { LogsTab } from '../view/LogsTab';
import { SettingsPage } from '../view/SettingsPage';
import { TunnelParams, TunnelPhase } from '../model/Models';

@Entry
@Component
struct Index {
  @State private tab: number = 0;
  @State private showSettings: boolean = false;
  @State private hostIp: string = '';
  @State private port: string = '42555';
  @State private keepAlive: boolean = true;
  @State private autoReconnect: boolean = true;
  @State private reloadKey: number = 0;

  aboutToAppear(): void {
    this.loadSettings();
    // 网络切换后按需自动重连：仅在开启自动重连且隧道处于运行意图时触发
    NetworkWatcher.start(async () => {
      if (!this.autoReconnect) {
        return;
      }
      const snapshot = TunnelBridge.status();
      if (snapshot.phase === TunnelPhase.RUNNING) {
        await this.reconnectTunnel();
      }
    });
  }

  aboutToDisappear(): void {
    NetworkWatcher.stop();
  }

  private async loadSettings(): Promise<void> {
    await SettingsStore.init(getContext(this));
    this.hostIp = SettingsStore.getString('host_ip', '');
    this.port = SettingsStore.getString('hdc_port', '42555');
    this.keepAlive = SettingsStore.getBool('keep_alive', true);
    this.autoReconnect = SettingsStore.getBool('auto_reconnect', true);
  }

  private async reconnectTunnel(): Promise<void> {
    const tunnel = await Credential.tunnel();
    if (tunnel === null) {
      return;
    }
    TunnelBridge.stop();
    const portValue: number = Number.parseInt(this.port, 10);
    const localPort: number = Number.isNaN(portValue) ? 42555 : portValue;
    const params: TunnelParams = new TunnelParams();
    params.server = tunnel.server;
    params.server_port = tunnel.server_port;
    params.user = tunnel.user;
    params.secret = tunnel.secret;
    params.token = tunnel.token;
    params.tls = tunnel.tls;
    params.remote_port = tunnel.remote_port;
    params.local_ip = this.hostIp.trim().length > 0 ? this.hostIp.trim() : '127.0.0.1';
    params.hdc_port = localPort;
    params.proxy_metadatas = tunnel.proxy_metadatas;
    const ctx = getContext(this) as common.UIAbilityContext;
    TunnelBridge.start(params, localPort, ctx.cacheDir);
    this.reloadKey += 1;
  }

  private async handleSettingsBack(): Promise<void> {
    const hostChanged: boolean = this.hostIp !== SettingsStore.getString('host_ip', '');
    const portChanged: boolean = this.port !== SettingsStore.getString('hdc_port', '42555');
    await this.persist();
    this.showSettings = false;
    if ((hostChanged || portChanged) && TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      await this.reconnectTunnel();
    }
  }

  private async handleUnbind(): Promise<void> {
    await KeepAlive.stop(getContext(this) as common.UIAbilityContext);
    this.showSettings = false;
    this.reloadKey += 1;
  }

  private async persist(): Promise<void> {
    await SettingsStore.put('host_ip', this.hostIp);
    await SettingsStore.put('hdc_port', this.port);
    await SettingsStore.put('keep_alive', this.keepAlive);
    await SettingsStore.put('auto_reconnect', this.autoReconnect);
  }

  build() {
    Stack() {
      // 深空底：垂直渐变模拟夜空
      Column()
        .width('100%')
        .height('100%')
        .linearGradient({
          angle: 180,
          colors: [[Sky.void, 0.0], [Sky.deep, 0.55], ['#0A0F1E', 1.0]],
        })

      if (this.showSettings) {
        SettingsPage({
          hostIp: this.hostIp,
          port: this.port,
          keepAlive: this.keepAlive,
          autoReconnect: this.autoReconnect,
          onBack: () => { this.handleSettingsBack(); },
          onUnbind: () => { this.handleUnbind(); },
        })
      } else {
        Column() {
          if (this.tab === 0) {
            ConnectTab({
              hostIp: this.hostIp,
              port: this.port,
              keepAlive: this.keepAlive,
              autoReconnect: this.autoReconnect,
              reloadKey: this.reloadKey,
              onOpenSettings: () => { this.showSettings = true; },
            })
              .layoutWeight(1)
          } else if (this.tab === 1) {
            ControlTab().layoutWeight(1)
          } else {
            LogsTab().layoutWeight(1)
          }

          Row() {
            this.TabItem(0, '连接')
            this.TabItem(1, '控制')
            this.TabItem(2, '日志')
          }
          .width('100%')
          .height(60)
          .justifyContent(FlexAlign.SpaceAround)
          .backgroundColor('#CC0B1224')
        }
        .width('100%')
        .height('100%')
      }
    }
    .width('100%')
    .height('100%')
  }

  @Builder
  TabItem(index: number, label: string) {
    Column({ space: 4 }) {
      Text(label)
        .fontSize(13)
        .fontColor(this.tab === index ? Sky.star : Sky.textDim)
        .fontWeight(this.tab === index ? FontWeight.Medium : FontWeight.Normal)
    }
    .height(60)
    .justifyContent(FlexAlign.Center)
    .onClick(() => {
      this.tab = index;
      this.reloadKey += 1;
    })
  }
}
