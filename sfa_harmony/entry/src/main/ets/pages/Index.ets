import { common } from '@kit.AbilityKit';
import { Sky, Dimens } from '../common/Theme';
import { SettingsStore } from '../service/Storage';
import { NetworkWatcher } from '../service/NetworkWatcher';
import { Credential } from '../service/Credential';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive } from '../service/KeepAlive';
import { AppLifecycle } from '../service/AppLifecycle';
import { TunnelParams, TunnelPhase } from '../model/Models';
import { ConnectTab } from '../view/ConnectTab';
import { ControlTab } from '../view/ControlTab';
import { LogsTab } from '../view/LogsTab';
import { SettingsPage } from '../view/SettingsPage';
import { AppIcon } from '../view/Icons';

/**
 * 三段式布局：顶栏（固定） + 中部（Scroll.layoutWeight(1)） + 底栏（固定）。
 *
 * 关键约束：中部区域必须自己承担滚动，绝不能让内容溢出到导航栏下方。
 * 底栏用 expandSafeArea 适配手势条，顶栏适配状态栏。
 */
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
    NetworkWatcher.start(() => {
      this.onNetworkChanged();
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

  private async onNetworkChanged(): Promise<void> {
    if (!this.autoReconnect) {
      return;
    }
    const snapshot = TunnelBridge.status();
    if (snapshot.phase !== TunnelPhase.RUNNING) {
      return;
    }
    const tunnel = await Credential.tunnel();
    if (tunnel === null) {
      return;
    }
    TunnelBridge.stop();
    const params: TunnelParams = new TunnelParams();
    params.server = tunnel.server;
    params.server_port = tunnel.server_port;
    params.user = tunnel.user;
    params.secret = tunnel.secret;
    params.token = tunnel.token;
    params.tls = tunnel.tls;
    params.remote_port = tunnel.remote_port;
    params.local_ip = this.hostIp.trim().length > 0 ? this.hostIp.trim() : '127.0.0.1';
    const portValue: number = Number.parseInt(this.port, 10);
    const localPort: number = Number.isNaN(portValue) ? 42555 : portValue;
    params.hdc_port = localPort;
    params.proxy_metadatas = tunnel.proxy_metadatas;
    const ctx = getContext(this) as common.UIAbilityContext;
    TunnelBridge.start(params, localPort, ctx.cacheDir);
    this.reloadKey += 1;
  }

  private async persist(): Promise<void> {
    await SettingsStore.put('host_ip', this.hostIp);
    await SettingsStore.put('hdc_port', this.port);
    await SettingsStore.put('keep_alive', this.keepAlive);
    await SettingsStore.put('auto_reconnect', this.autoReconnect);
  }

  private async handleSettingsBack(): Promise<void> {
    const hostChanged: boolean = this.hostIp !== SettingsStore.getString('host_ip', '');
    const portChanged: boolean = this.port !== SettingsStore.getString('hdc_port', '42555');
    await this.persist();
    this.showSettings = false;
    if ((hostChanged || portChanged) && TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      await this.onNetworkChanged();
    }
  }

  private async handleUnbind(): Promise<void> {
    await KeepAlive.stop(getContext(this) as common.UIAbilityContext);
    this.showSettings = false;
    this.reloadKey += 1;
  }

  build() {
    Stack() {
      // 深空底
      Column()
        .width('100%')
        .height('100%')
        .linearGradient({
          angle: 180,
          colors: [[Sky.void, 0.0], [Sky.deep, 0.5], ['#0A0F1E', 1.0]],
        })

      if (this.showSettings) {
        // 设置二级页：独立满屏，自带返回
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
          // ---------- 中部内容区：自己滚动，绝不影响底栏 ----------
          Stack() {
            if (this.tab === 0) {
              ConnectTab({
                hostIp: this.hostIp,
                port: this.port,
                keepAlive: this.keepAlive,
                autoReconnect: this.autoReconnect,
                reloadKey: this.reloadKey,
                onOpenSettings: () => { this.showSettings = true; },
              })
            } else if (this.tab === 1) {
              ControlTab()
            } else {
              LogsTab()
            }
          }
          .width('100%')
          .layoutWeight(1)
          .clip(true)

          // ---------- 底部导航栏：固定高度 + 手势条安全区 ----------
          Row() {
            this.TabItem(0, 'connect', '连接')
            this.TabItem(1, 'control', '控制')
            this.TabItem(2, 'logs', '日志')
          }
          .width('100%')
          .height(58)
          .padding({ left: 12, right: 12 })
          .backgroundColor('#E60B1224')
          .border({ width: { top: 1 }, color: Sky.outline })
          .expandSafeArea([SafeAreaType.SYSTEM], [SafeAreaEdge.BOTTOM])
        }
        .width('100%')
        .height('100%')
      }
    }
    .width('100%')
    .height('100%')
  }

  @Builder
  TabItem(index: number, kind: string, label: string) {
    Column({ space: 3 }) {
      AppIcon({
        kind: kind,
        iconSize: 22,
        color: this.tab === index ? Sky.star : Sky.textDim,
        active: this.tab === index,
      })
      Text(label)
        .fontSize(10)
        .fontColor(this.tab === index ? Sky.star : Sky.textDim)
        .fontWeight(this.tab === index ? FontWeight.Medium : FontWeight.Normal)
    }
    .layoutWeight(1)
    .height(50)
    .justifyContent(FlexAlign.Center)
    .borderRadius(14)
    .backgroundColor(this.tab === index ? '#1F6C8CFF' : Color.Transparent)
    .onClick(() => {
      if (this.tab !== index) {
        this.tab = index;
      }
    })
  }
}
