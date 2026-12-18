import { common } from '@kit.AbilityKit';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { SettingsStore } from '../service/Storage';
import { NetworkWatcher } from '../service/NetworkWatcher';
import { Credential } from '../service/Credential';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive } from '../service/KeepAlive';
import { TunnelParams, TunnelPhase } from '../model/Models';
import { ConnectTab } from '../view/ConnectTab';
import { FarmTab } from '../view/FarmTab';
import { CollectTab } from '../view/CollectTab';
import { LogsTab } from '../view/LogsTab';
import { SettingsPage } from '../view/SettingsPage';
import { AppIcon } from '../view/Icons';

/**
 * 三段式外壳：顶栏（各页自带） + 内容（layoutWeight 1） + 底部 Tab。
 *
 * 依据 appllama 技能：
 *  - Tab 切换每天 100+ 次 → 用平台默认，不加自定义过渡动画
 *  - 底栏用 hairlines 分割，选中态为 accentSoft 胶囊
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
    if (TunnelBridge.status().phase !== TunnelPhase.RUNNING) {
      return;
    }
    const tunnel = await Credential.tunnel();
    if (tunnel === null) {
      return;
    }
    TunnelBridge.stop();
    // Gate 7C：断网重连同样先归一化旧版凭据，补齐 tunnel_token/metadatas，
    // 否则重启隧道会因缺字段直接失败。
    const safe: TunnelParams = TunnelParams.normalize(tunnel);
    const params: TunnelParams = new TunnelParams();
    params.server = safe.server;
    params.server_port = safe.server_port;
    params.user = safe.user;
    params.secret = safe.secret;
    params.token = safe.token;
    params.tls = safe.tls;
    params.remote_port = safe.remote_port;
    params.local_ip = this.hostIp.trim().length > 0 ? this.hostIp.trim() : '127.0.0.1';
    const value: number = Number.parseInt(this.port, 10);
    const localPort: number = Number.isNaN(value) ? 42555 : value;
    params.hdc_port = localPort;
    params.proxy_metadatas = safe.proxy_metadatas;
    params.tunnel_token = safe.tunnel_token;
    params.metadatas = safe.metadatas;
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
      Column()
        .width('100%')
        .height('100%')
        .linearGradient({
          angle: 180,
          colors: [[Color2.canvas, 0.0], [Color2.canvasDeep, 1.0]],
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
          Stack() {
            if (this.tab === 0) {
              // 每次回到连接页都重建组件，但状态从 RuntimeState 恢复，
              // 这是验证"状态不分裂"的关键路径。
              ConnectTab({
                hostIp: this.hostIp,
                port: this.port,
                keepAlive: this.keepAlive,
                autoReconnect: this.autoReconnect,
                reloadKey: this.reloadKey,
                onOpenSettings: () => { this.showSettings = true; },
              })
            } else if (this.tab === 1) {
              FarmTab()
            } else if (this.tab === 2) {
              CollectTab()
            } else {
              LogsTab()
            }
          }
          .width('100%')
          .layoutWeight(1)
          .clip(true)

          // 底栏：hairline 顶线 + 选中胶囊
          Row() {
            this.TabItem(0, 'link', '连接')
            this.TabItem(1, 'play', '种植')
            this.TabItem(2, 'collect', '采集')
            this.TabItem(3, 'logs', '日志')
          }
          .width('100%')
          .height(56)
          .padding({ left: Space.x2, right: Space.x2 })
          .backgroundColor('#F20A1020')
          .border({ width: { top: 1 }, color: Color2.hairline })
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
        iconSize: 21,
        color: this.tab === index ? Color2.accent : Color2.labelSecondary,
      })
      Text(label)
        .fontSize(10)
        .fontColor(this.tab === index ? Color2.accent : Color2.labelSecondary)
        .fontWeight(this.tab === index ? FontWeight.Medium : FontWeight.Normal)
    }
    .layoutWeight(1)
    .height(48)
    .justifyContent(FlexAlign.Center)
    .borderRadius(Radius.field)
    .backgroundColor(this.tab === index ? Color2.accentSoft : Color.Transparent)
    .onClick(() => {
      if (this.tab !== index) {
        this.tab = index;
      }
    })
  }
}
