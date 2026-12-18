import { common } from '@kit.AbilityKit';
import { window } from '@kit.ArkUI';
import { Color2, Type, Radius, Space, ThemeStore } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { SettingsStore } from '../service/Storage';
import { NetworkWatcher } from '../service/NetworkWatcher';
import { Credential } from '../service/Credential';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive, KeepAliveState } from '../service/KeepAlive';
import { RuntimeState } from '../service/RuntimeState';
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
 *
 * Gate 8A：
 *  - 已绑定状态下每次打开 App 默认自动开启隧道（无需用户再点电源）；
 *  - 双主题切换（星穹温室 / 鸿蒙晴昼），本地持久化并全局生效；
 *  - 设置页打开时接管系统返回键，返回一定回到连接页。
 */
@Entry
@Component
struct Index {
  @State private tab: number = 0;
  @State private showSettings: boolean = false;
  @State private hostIp: string = '';
  @State private port: string = '42555';
  @State private keepAlive: boolean = true;
  @State private keepAliveMode: string = 'audio';
  @State private autoReconnect: boolean = true;
  @State private reloadKey: number = 0;
  /** 主题键：themeKey 变化触发整棵子树重建，使所有 Color2 取值重新计算。 */
  @State private themeKey: string = 'orbital';

  aboutToAppear(): void {
    this.loadSettings();
    NetworkWatcher.start(() => {
      this.onNetworkChanged();
    });
  }

  aboutToDisappear(): void {
    NetworkWatcher.stop();
  }

  /** 系统返回键：设置页优先返回连接页；其他情况交给系统默认处理。 */
  onBackPress(): boolean {
    if (this.showSettings) {
      this.handleSettingsBack();
      return true;
    }
    return false;
  }

  private async loadSettings(): Promise<void> {
    await SettingsStore.init(getContext(this));
    this.hostIp = SettingsStore.getString('host_ip', '');
    this.port = SettingsStore.getString('hdc_port', '42555');
    this.keepAlive = SettingsStore.getBool('keep_alive', true);
    this.keepAliveMode = SettingsStore.getString('keep_alive_mode', 'audio') === 'location'
      ? 'location' : 'audio';
    KeepAlive.setMode(this.keepAliveMode);
    this.autoReconnect = SettingsStore.getBool('auto_reconnect', true);
    const savedTheme: string = SettingsStore.getString('theme', 'orbital');
    ThemeStore.set(savedTheme);
    this.themeKey = ThemeStore.currentName();
    await this.syncWindowChrome();
    // Gate 8A：已绑定状态下，每次打开 App 默认自动开启隧道
    await this.autoStartTunnel();
  }

  /** 已绑定且隧道未运行时自动拉起隧道（失败不打断界面，由连接页展示原因）。 */
  private async autoStartTunnel(): Promise<void> {
    let paired: boolean = false;
    try {
      paired = await Credential.paired();
    } catch (error) {
      paired = false;
    }
    if (!paired) {
      return;
    }
    if (TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      return;
    }
    await this.startTunnelFromSettings();
  }

  /** 用本地凭据启动隧道（自动启动 / 设置页改地址后重启共用）。 */
  private async startTunnelFromSettings(): Promise<void> {
    const tunnel: TunnelParams | null = await Credential.tunnel();
    if (tunnel === null) {
      return;
    }
    const safe: TunnelParams = TunnelParams.normalize(tunnel);
    if (safe.server.length === 0 || safe.remote_port === 0) {
      return;
    }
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
    try {
      TunnelBridge.start(params, localPort, ctx.cacheDir);
    } catch (error) {
      // 隧道启动失败由连接页展示具体原因，不在此处弹窗
    }
    this.reloadKey += 1;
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
    await this.startTunnelFromSettings();
  }

  private async persist(): Promise<void> {
    await SettingsStore.put('host_ip', this.hostIp);
    await SettingsStore.put('hdc_port', this.port);
    await SettingsStore.put('keep_alive', this.keepAlive);
    await SettingsStore.put('keep_alive_mode', this.keepAliveMode);
    await SettingsStore.put('auto_reconnect', this.autoReconnect);
  }

  private async handleSettingsBack(): Promise<void> {
    const hostChanged: boolean = this.hostIp !== SettingsStore.getString('host_ip', '');
    const portChanged: boolean = this.port !== SettingsStore.getString('hdc_port', '42555');
    const keepAliveChanged: boolean = this.keepAlive !== SettingsStore.getBool('keep_alive', true);
    const keepAliveModeChanged: boolean = this.keepAliveMode
      !== SettingsStore.getString('keep_alive_mode', 'audio');
    await this.persist();
    this.showSettings = false;
    const ctx = getContext(this) as common.UIAbilityContext;
    if (keepAliveChanged || keepAliveModeChanged) {
      const runtime: RuntimeState = RuntimeState.get();
      if (this.keepAlive) {
        try {
          const status = await KeepAlive.start(ctx, this.keepAliveMode);
          runtime.keepAlive = status.state;
          runtime.keepAliveDetail = status.state === KeepAliveState.ACTIVE ? '' : status.detail;
        } catch (error) {
          runtime.keepAlive = KeepAliveState.FAILED;
          runtime.keepAliveDetail = Redactor.clean((error as Error).message);
        }
      } else {
        try {
          await KeepAlive.stop(ctx);
        } catch (error) {
          // 忽略
        }
        runtime.keepAlive = KeepAliveState.OFF;
        runtime.keepAliveDetail = '';
      }
    }
    if ((hostChanged || portChanged) && TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      await this.onNetworkChanged();
    }
    this.reloadKey += 1;
  }

  /** Gate 8C：同步系统窗口底色（状态栏/导航栏/重建瞬间），消除浅色主题的深色底残留。 */
  private async syncWindowChrome(): Promise<void> {
    try {
      const ctx = getContext(this) as common.UIAbilityContext;
      const win = await window.getLastWindow(ctx);
      await win.setWindowBackgroundColor(Color2.canvas);
    } catch (error) {
      // 旧系统或非窗口环境忽略，页面内根容器已显式铺底色
    }
  }

  /** 设置页切换主题：写全局态 + 持久化 + 同步窗口底色 + 改 themeKey 触发全局重建。 */
  private async applyTheme(name: string): Promise<void> {
    ThemeStore.set(name);
    this.themeKey = ThemeStore.currentName();
    await SettingsStore.put('theme', this.themeKey);
    await this.syncWindowChrome();
    this.reloadKey += 1;
  }

  build() {
    Stack() {
      // Gate 8C：themeKey 条件分支让整棵子树在切主题时真正销毁重建。
      // 仅靠 .id() 变化只会更新 id 属性，ArkUI 局部更新不会重算子树里的
      // Color2 getter，导致根渐变、顶部图标底色与任务条残留深色。
      if (this.themeKey === 'daylight') {
        this.ShellContent()
      } else {
        this.ShellContent()
      }
    }
    .width('100%')
    .height('100%')
    .backgroundColor(Color2.canvas)
    .id('index-' + this.themeKey + '-' + this.reloadKey)
  }

  @Builder
  ShellContent() {
    Stack() {
      Column()
        .width('100%')
        .height('100%')
        .backgroundColor(Color2.canvas)
        .linearGradient({
          angle: 180,
          colors: [[Color2.canvas, 0.0], [Color2.canvasDeep, 1.0]],
        })

      if (this.showSettings) {
        SettingsPage({
          hostIp: this.hostIp,
          port: this.port,
          keepAlive: this.keepAlive,
          keepAliveMode: this.keepAliveMode,
          autoReconnect: this.autoReconnect,
          onBack: () => { this.handleSettingsBack(); },
          onThemeChange: (name: string) => { this.applyTheme(name); },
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
          .backgroundColor(Color2.bar)
          .border({ width: { top: 1 }, color: Color2.hairline })
          .expandSafeArea([SafeAreaType.SYSTEM], [SafeAreaEdge.BOTTOM])
        }
        .width('100%')
        .height('100%')
        .backgroundColor(Color2.canvas)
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
