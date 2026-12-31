import { common } from '@kit.AbilityKit';
import { promptAction, window } from '@kit.ArkUI';
import { Color2, Type, Radius, Space, ThemeStore } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { SettingsStore } from '../service/Storage';
import { NetworkWatcher } from '../service/NetworkWatcher';
import { Credential } from '../service/Credential';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive, KeepAliveState, KeepAliveStatus } from '../service/KeepAlive';
import { RuntimeState } from '../service/RuntimeState';
import { ApiClient, ApiGuard } from '../service/ApiClient';
import { TunnelWatchdog } from '../service/TunnelWatchdog';
import { AppState, GATE_BANNED, GATE_MAINTENANCE, GATE_NONE, KEY_GATE_KIND, KEY_GATE_MESSAGE, KEY_GATE_RESUME_TS } from '../service/AppState';
import { AppLifecycle } from '../service/AppLifecycle';
import { Metrics, TunnelParams, TunnelPhase } from '../model/Models';
import { ConnectTab } from '../view/ConnectTab';
import { FarmTab } from '../view/FarmTab';
import { ChatTab, KEY_CHAT_ACTIVE_ROOM } from '../view/ChatTab';
import { LogsTab } from '../view/LogsTab';
import { SettingsPage } from '../view/SettingsPage';
import { AppIcon } from '../view/Icons';
import { ChatService, KEY_CHAT_UNREAD, KEY_CHAT_OPEN_ROOM } from '../service/ChatService';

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
 *
 * Gate 10D：
 *  - 隧道「期望在线」持久化到 desired_tunnel_on，由 TunnelWatchdog 永生看门狗托管
 *    （5G 僵尸重启、网络切换防抖重连、401/TOKEN_REVOKED/KICKED_OUT 熔断）；
 *  - 设置页底部「解除绑定」二次确认后调用服务端解绑并清空本地凭据；
 *  - 凭证失效由看门狗统一回调弹窗并恢复未绑定态（扫码图标重新出现）。
 */
@Entry
@Component
struct Index {
  @State private tab: number = 0;
  @State private showSettings: boolean = false;
  @State private hostIp: string = '';
  @State private port: string = '42555';
  @State private keepAliveAudio: boolean = true;
  @State private keepAliveLocation: boolean = false;
  @State private autoReconnect: boolean = true;
  @State private bound: boolean = false;
  @State private reloadKey: number = 0;
  /** 主题键：themeKey 变化触发整棵子树重建，使所有 Color2 取值重新计算。 */
  @State private themeKey: string = 'orbital';
  /** Gate 12B：主题偏好三态（daylight / orbital / auto），与 Web user_settings.theme 双向同步。 */
  @State private themePref: string = 'orbital';
  private unbinding: boolean = false;
  /** Gate 12B：自动日夜检测定时器（每 60 秒检查是否跨 06:00 / 19:00 分界点）。 */
  private autoThemeTimer: number = -1;
  /** Gate 12B：App 级共享状态唯一轮询（ConnectTab / FarmTab 都读 AppStorage，切页不复位）。 */
  private stateTimer: number = -1;
  private stateApi: ApiClient = new ApiClient();
  private statePolling: boolean = false;
  /** Gate 13D：门禁态（系统维护 / 账号封禁）—— 与 AppState 同步，用于全页替换为主卡片。 */
  @StorageProp(KEY_GATE_KIND) private gateKind: string = GATE_NONE;
  @StorageProp(KEY_GATE_MESSAGE) private gateMessage: string = '';
  @StorageProp(KEY_GATE_RESUME_TS) private gateResumeTs: number = 0;
  @State private gateBusy: boolean = false;
  /** Gate 15A：聊天总未读（底部「聊天」Tab 红点角标，由 ChatService 写入 AppStorage）。 */
  @StorageProp(KEY_CHAT_UNREAD) private chatUnread: number = 0;
  /** Gate 15A：点击通知待打开的会话（通知点击 → 切到聊天 Tab 并打开对应会话）。 */
  @StorageProp(KEY_CHAT_OPEN_ROOM) @Watch('onChatOpenRequested') private chatOpenRoom: string = '';
  /** Gate 15B：当前打开的聊天会话（非空时进入沉浸式详情页，隐藏底部主导航栏）。 */
  @StorageProp(KEY_CHAT_ACTIVE_ROOM) private chatActiveRoom: string = '';

  /** Gate 24：4 Tab 固定架构 —— 0 连接 / 1 种植 / 2 聊天 / 3 日志（采集等重型模块已移交 Web 端）。 */
  private readonly TAB_CONNECT: number = 0;
  private readonly TAB_FARM: number = 1;
  private readonly TAB_CHAT: number = 2;
  private readonly TAB_LOGS: number = 3;

  private authRevokedListener: (code: string, message: string) => void =
    (code: string, message: string) => {
      this.onAuthRevoked(code, message);
    };

  private lifecycleListener: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      // Gate 24：回前台才恢复自动主题检测与共享状态轮询（且仅当激活 Tab 需要）
      this.startAutoThemeTick();
      this.syncStatePolling(true);
    } else {
      // Gate 24：退后台/熄屏立即冻结全部 UI 定时刷新（仅保留隧道 + 保活通道）
      this.stopAutoThemeTick();
      this.stopStatePolling();
    }
  };

  aboutToAppear(): void {
    AppState.ensureDefaults();
    // Gate 15A：聊天服务（独立文件，不触碰保活 / 隧道核心）；预先初始化 AppStorage 默认值
    AppStorage.setOrCreate(KEY_CHAT_ACTIVE_ROOM, AppStorage.get<string>(KEY_CHAT_ACTIVE_ROOM) ?? '');
    AppStorage.setOrCreate(KEY_CHAT_UNREAD, AppStorage.get<number>(KEY_CHAT_UNREAD) ?? 0);
    ChatService.attach(getContext(this) as common.UIAbilityContext);
    this.loadSettings();
    TunnelWatchdog.onAuthRevoked(this.authRevokedListener);
    NetworkWatcher.start((available: boolean) => {
      this.onNetworkChanged(available);
    });
    AppLifecycle.on(this.lifecycleListener);
    this.startAutoThemeTick();
    // Gate 24：共享状态轮询按激活 Tab 按需启动（初始 Tab=连接，需要）
    this.syncStatePolling(false);
  }

  aboutToDisappear(): void {
    NetworkWatcher.stop();
    TunnelWatchdog.offAuthRevoked(this.authRevokedListener);
    AppLifecycle.off(this.lifecycleListener);
    this.stopAutoThemeTick();
    this.stopStatePolling();
  }

  /** Gate 12B：自动主题定时检测（每分钟检查一次是否跨日夜分界点）。 */
  private startAutoThemeTick(): void {
    this.stopAutoThemeTick();
    this.autoThemeTimer = setInterval(async () => {
      if (ThemeStore.refreshAuto()) {
        this.themeKey = ThemeStore.currentName();
        await this.syncWindowChrome();
        this.reloadKey += 1;
      }
    }, 60000);
  }

  private stopAutoThemeTick(): void {
    if (this.autoThemeTimer >= 0) {
      clearInterval(this.autoThemeTimer);
      this.autoThemeTimer = -1;
    }
  }

  /**
   * Gate 24：共享状态轮询仅在需要它的激活 Tab（连接/种植）且前台时运行；
   * 聊天/日志 Tab 立即停止，退后台由 lifecycle 冻结（仅保留隧道 + 保活）。
   */
  private tabNeedsSharedPolling(): boolean {
    return this.tab === this.TAB_CONNECT || this.tab === this.TAB_FARM;
  }

  private syncStatePolling(immediate: boolean): void {
    if (AppLifecycle.isForeground() && this.tabNeedsSharedPolling()) {
      if (immediate) {
        this.pollSharedState();
      }
      this.startStatePolling();
    } else {
      this.stopStatePolling();
    }
  }

  private onTabChanged(): void {
    this.syncStatePolling(true);
  }

  /** Gate 12B：唯一轮询者 —— 每 5 秒拉一次 metrics 写入 AppStorage，所有页面共享。 */
  private startStatePolling(): void {
    this.stopStatePolling();
    this.stateTimer = setInterval(() => {
      this.pollSharedState();
    }, 5000);
  }

  private stopStatePolling(): void {
    if (this.stateTimer >= 0) {
      clearInterval(this.stateTimer);
      this.stateTimer = -1;
    }
  }

  private async pollSharedState(): Promise<void> {
    if (this.statePolling) {
      return;
    }
    this.statePolling = true;
    try {
      const token: string | null = await Credential.token();
      if (token === null || token.length === 0) {
        return;
      }
      this.stateApi.setToken(token);
      const metrics: Metrics = await this.stateApi.metrics();
      AppState.publishMetrics(metrics);
      // Gate 13D：接口恢复正常 → 清除门禁态并触发子树重建（恢复计时器与轮询）
      if (AppState.clearGate()) {
        this.reloadKey += 1;
      }
    } catch (error) {
      // 轮询失败保留上次快照，不打断界面；维护 / 封禁按门禁卡片展示，不再弹错误提示
      const text: string = (error as Error).message;
      if (ApiGuard.isMaintenance(text)) {
        AppState.setGate(GATE_MAINTENANCE, ApiGuard.maintenanceMessage(text),
          ApiGuard.maintenanceResumeTs(text));
      } else if (ApiGuard.isBanned(text)) {
        AppState.setGate(GATE_BANNED, ApiGuard.bannedMessage(text), 0);
      }
    } finally {
      this.statePolling = false;
    }
  }

  /** Gate 13D：门禁卡片「重新检查」——立即拉一次共享状态，恢复后自动回到正常页面。 */
  private async retryGate(): Promise<void> {
    if (this.gateBusy) {
      return;
    }
    this.gateBusy = true;
    await this.pollSharedState();
    this.gateBusy = false;
  }

  /** 把预计恢复时间戳格式化为北京时间 `YYYY-MM-DD HH:MM`。 */
  private gateResumeText(): string {
    if (this.gateResumeTs <= 0) {
      return '以维护完成时间为准';
    }
    const d: Date = new Date(this.gateResumeTs * 1000);
    const pad = (n: number): string => n.toString().padStart(2, '0');
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
      + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  /** 系统返回键：设置页优先返回连接页；其他情况交给系统默认处理。 */
  onBackPress(): boolean {
    if (this.showSettings) {
      this.handleSettingsBack();
      return true;
    }
    // Gate 15A：聊天详情页打开时，系统返回键先回到会话列表
    if (this.tab === this.TAB_CHAT) {
      const active: string = AppStorage.get<string>(KEY_CHAT_ACTIVE_ROOM) ?? '';
      if (active.length > 0) {
        ChatService.setActiveRoom('');
        AppStorage.setOrCreate(KEY_CHAT_ACTIVE_ROOM, '');
        return true;
      }
    }
    return false;
  }

  private async loadSettings(): Promise<void> {
    await SettingsStore.init(getContext(this));
    this.hostIp = SettingsStore.getString('host_ip', '');
    this.port = SettingsStore.getString('hdc_port', '42555');
    // Gate 8E：旧版「总开关 keep_alive + 二选一 keep_alive_mode」一次性平滑迁移到双独立开关
    if (SettingsStore.getString('keep_alive_schema', '') !== 'dual') {
      const legacyOn: boolean = SettingsStore.getBool('keep_alive', true);
      const legacyMode: string = SettingsStore.getString('keep_alive_mode', 'audio');
      this.keepAliveAudio = legacyOn && legacyMode !== 'location';
      this.keepAliveLocation = legacyOn && legacyMode === 'location';
      await SettingsStore.put('keep_alive_audio', this.keepAliveAudio);
      await SettingsStore.put('keep_alive_location', this.keepAliveLocation);
      await SettingsStore.put('keep_alive_schema', 'dual');
    } else {
      this.keepAliveAudio = SettingsStore.getBool('keep_alive_audio', true);
      this.keepAliveLocation = SettingsStore.getBool('keep_alive_location', false);
    }
    this.autoReconnect = SettingsStore.getBool('auto_reconnect', true);
    // Gate 10D：desired_tunnel_on 一次性迁移——升级前从未手动关闭过隧道的老用户默认期望在线
    if (SettingsStore.getString('desired_tunnel_schema', '') !== 'v1') {
      let legacyPaired: boolean = false;
      try {
        legacyPaired = await Credential.paired();
      } catch (error) {
        legacyPaired = false;
      }
      await SettingsStore.put('desired_tunnel_on', legacyPaired);
      await SettingsStore.put('desired_tunnel_schema', 'v1');
    }
    const savedTheme: string = SettingsStore.getString('theme', 'orbital');
    ThemeStore.set(savedTheme);
    this.themePref = ThemeStore.prefName();
    this.themeKey = ThemeStore.currentName();
    await this.syncWindowChrome();
    this.bound = await Credential.paired();
    this.syncWatchdogConfig();
    // Gate 8A/10D：已绑定且期望在线时，自动拉起隧道与已勾选的保活模式
    await this.autoStartTunnel();
    // Gate 15A：已绑定则启动聊天 WebSocket（后台常驻、断线自动重连；与隧道 / 保活完全独立）
    if (this.bound) {
      ChatService.start().catch((error: Object) => {
        // 未登录或网络异常：静默等待下一次进入聊天 Tab 再试
      });
    }
  }

  /** Gate 15A：通知点击 → 切到「聊天」Tab（会话打开由 ChatTab 消费 sfa_chat_open_room）。 */
  private onChatOpenRequested(): void {
    if (this.chatOpenRoom !== undefined && this.chatOpenRoom !== null && this.chatOpenRoom.length > 0) {
      this.tab = this.TAB_CHAT;
      this.onTabChanged();
    }
  }

  private syncWatchdogConfig(): void {
    const ctx = getContext(this) as common.UIAbilityContext;
    TunnelWatchdog.configure(ctx, this.hostIp, this.port,
      this.keepAliveAudio, this.keepAliveLocation, this.autoReconnect);
  }

  /** 已绑定且期望在线时自动拉起隧道（失败不打断界面，由连接页展示原因）。 */
  private async autoStartTunnel(): Promise<void> {
    let paired: boolean = false;
    try {
      paired = await Credential.paired();
    } catch (error) {
      paired = false;
    }
    this.bound = paired;
    if (!paired) {
      await TunnelWatchdog.ensureStarted();
      return;
    }
    // Gate 10H：已绑定但本地隧道参数缺失时，启动前先向服务端自愈拉取一次
    if (!(await Credential.hasValidTunnel())) {
      await TunnelWatchdog.healTunnelParams();
    }
    await TunnelWatchdog.ensureStarted();
    if (TunnelWatchdog.desired() && TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      this.reloadKey += 1;
    }
  }

  /** 用本地凭据启动隧道（设置页改地址后重启共用）。 */
  private async startTunnelFromSettings(): Promise<void> {
    // Gate 10H：设置变更重启前同样先自愈缺失的隧道参数
    if (!(await Credential.hasValidTunnel())) {
      await TunnelWatchdog.healTunnelParams();
    }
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

  /** 网络切换（Wi-Fi ↔ 5G）：交给看门狗做 2 秒防抖静默重连。 */
  private onNetworkChanged(available: boolean): void {
    if (!this.autoReconnect) {
      return;
    }
    this.syncWatchdogConfig();
    TunnelWatchdog.onNetworkChanged(available);
  }

  /** Gate 10D：凭证失效（401 / TOKEN_REVOKED / KICKED_OUT / 切到通道 B）统一熔断提示。 */
  private onAuthRevoked(code: string, message: string): void {
    this.bound = false;
    // Gate 15A：凭证失效时干净断开聊天 WebSocket 并清理状态
    ChatService.stop();
    AppStorage.setOrCreate(KEY_CHAT_ACTIVE_ROOM, '');
    this.reloadKey += 1;
    const title: string = code === 'KICKED_OUT'
      ? '已在其他设备重新绑定' : '设备已解绑或已切换至其他通道';
    AlertDialog.show({
      title: title,
      message: message,
      autoCancel: false,
      alignment: DialogAlignment.Center,
      confirm: {
        value: '知道了',
        fontColor: Color2.accent,
        action: () => {},
      },
    });
  }

  private async persist(): Promise<void> {
    await SettingsStore.put('host_ip', this.hostIp);
    await SettingsStore.put('hdc_port', this.port);
    await SettingsStore.put('keep_alive_audio', this.keepAliveAudio);
    await SettingsStore.put('keep_alive_location', this.keepAliveLocation);
    await SettingsStore.put('auto_reconnect', this.autoReconnect);
    this.syncWatchdogConfig();
  }

  /** Gate 8E：两个保活开关独立且即时生效；失败模式已由 KeepAlive 回弹并 toast。 */
  private async applyKeepAlive(audioOn: boolean, locationOn: boolean): Promise<void> {
    this.keepAliveAudio = audioOn;
    this.keepAliveLocation = locationOn;
    const ctx = getContext(this) as common.UIAbilityContext;
    const runtime: RuntimeState = RuntimeState.get();
    try {
      const status: KeepAliveStatus = await KeepAlive.apply(ctx, audioOn, locationOn);
      this.keepAliveAudio = status.audioActive;
      this.keepAliveLocation = status.locationActive;
      await SettingsStore.put('keep_alive_audio', this.keepAliveAudio);
      await SettingsStore.put('keep_alive_location', this.keepAliveLocation);
      runtime.keepAlive = status.state;
      runtime.keepAliveDetail = (status.state === KeepAliveState.ACTIVE && status.failedModes.length === 0)
        ? '' : status.detail;
    } catch (error) {
      const message: string = Redactor.clean((error as Error).message);
      this.keepAliveAudio = false;
      this.keepAliveLocation = false;
      await SettingsStore.put('keep_alive_audio', false);
      await SettingsStore.put('keep_alive_location', false);
      runtime.keepAlive = KeepAliveState.FAILED;
      runtime.keepAliveDetail = '后台保活失败：' + message;
      promptAction.showToast({ message: '后台保活失败：' + message, duration: 4000 });
    }
    this.syncWatchdogConfig();
    this.reloadKey += 1;
  }

  /**
   * Gate 10D：设置页「解除绑定」二次确认后执行。
   * 先带旧令牌调用服务端 /api/v1/unbind 吊销设备，再停隧道与保活、置 desired_tunnel_on=false、
   * 清除本地凭据并回到未绑定态（扫码图标重新显示）。
   */
  private async unbindDevice(): Promise<void> {
    if (this.unbinding) {
      return;
    }
    this.unbinding = true;
    try {
      const token: string | null = await Credential.token();
      if (token !== null && token.length > 0) {
        const api: ApiClient = new ApiClient();
        api.setToken(token);
        await api.unbind();
      }
      await TunnelWatchdog.forceStopAndDisable();
      // Gate 15A：解除绑定 → 干净断开聊天并清理状态
      ChatService.stop();
      AppStorage.setOrCreate(KEY_CHAT_ACTIVE_ROOM, '');
      AppStorage.setOrCreate(KEY_CHAT_OPEN_ROOM, '');
      this.bound = false;
      this.showSettings = false;
      this.reloadKey += 1;
      promptAction.showToast({ message: '已解除绑定', duration: 1800, bottom: '18vp' });
    } catch (error) {
      promptAction.showToast({
        message: '解除绑定失败：' + Redactor.clean((error as Error).message),
        duration: 1800, bottom: '18vp',
      });
    }
    this.unbinding = false;
  }

  /**
   * Gate 10E：设置页返回连接页。
   * 先同步关闭设置页（点击即响应，不等待落盘/重启），再持久化并处理地址变更后的隧道重启。
   */
  private async handleSettingsBack(): Promise<void> {
    const hostChanged: boolean = this.hostIp !== SettingsStore.getString('host_ip', '');
    const portChanged: boolean = this.port !== SettingsStore.getString('hdc_port', '42555');
    this.showSettings = false;
    this.tab = 0;
    this.reloadKey += 1;
    await this.persist();
    if (hostChanged || portChanged) {
      await TunnelWatchdog.restartForSettingsChange();
      this.reloadKey += 1;
    }
  }

  /** Gate 15B：聊天详情页打开时进入沉浸式（隐藏底部 4-Tab 主导航栏）。 */
  private chatDetailOpen(): boolean {
    return this.tab === this.TAB_CHAT && this.chatActiveRoom.length > 0;
  }

  /**
   * Gate 8C / Gate 15B：同步系统窗口底色与系统栏文字反色（状态栏 / 导航条），
   * 消除浅色主题的深色底残留，以及暗夜模式下顶部时间/信号「黑字黑底」看不清的问题。
   */
  private async syncWindowChrome(): Promise<void> {
    try {
      const ctx = getContext(this) as common.UIAbilityContext;
      const win = await window.getLastWindow(ctx);
      await win.setWindowBackgroundColor(Color2.canvas);
      const light: boolean = ThemeStore.isLight();
      await win.setWindowSystemBarProperties({
        statusBarColor: Color2.canvas,
        statusBarContentColor: light ? '#1D1D1F' : '#FFFFFF',
        navigationBarColor: Color2.canvas,
        navigationBarContentColor: light ? '#1D1D1F' : '#FFFFFF',
      });
    } catch (error) {
      // 旧系统或非窗口环境忽略，页面内根容器已显式铺底色
    }
  }

  /**
   * Gate 12B：三态循环切换主题（与 Web 顶栏 100% 一致）：
   *   鸿蒙晴昼（daylight）→ 星穹温室（orbital）→ 自动切换（auto）→ 鸿蒙晴昼 …
   */
  private async toggleTheme(): Promise<void> {
    const pref: string = ThemeStore.prefName();
    let next: string = 'daylight';
    if (pref === 'daylight') {
      next = 'orbital';
    } else if (pref === 'orbital') {
      next = 'auto';
    } else {
      next = 'daylight';
    }
    await this.applyTheme(next);
  }

  /** 切换主题：写全局态 + 持久化偏好原值 + 同步窗口底色 + 改 themeKey 触发全局重建。 */
  private async applyTheme(name: string): Promise<void> {
    ThemeStore.set(name);
    this.themePref = ThemeStore.prefName();
    this.themeKey = ThemeStore.currentName();
    await SettingsStore.put('theme', this.themePref);
    await this.syncWindowChrome();
    this.reloadKey += 1;
    // Gate 12B：与 Web 端 user_settings.theme 双向同步（失败不阻断本地主题切换）
    try {
      const token: string | null = await Credential.token();
      if (token !== null && token.length > 0) {
        this.stateApi.setToken(token);
        await this.stateApi.patchUserTheme(this.themePref);
      }
    } catch (error) {
      // 离线或未绑定：仅本地生效
    }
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

      // Gate 13D：维护模式 / 账号封禁门禁卡片（全页替换，不弹 Toast、不触发异常重连风暴）
      if (this.gateKind === GATE_MAINTENANCE) {
        this.GateCard('maintenance')
      } else if (this.gateKind === GATE_BANNED) {
        this.GateCard('banned')
      } else if (this.showSettings) {
        SettingsPage({
          hostIp: this.hostIp,
          port: this.port,
          keepAliveAudio: this.keepAliveAudio,
          keepAliveLocation: this.keepAliveLocation,
          autoReconnect: this.autoReconnect,
          bound: this.bound,
          onBack: () => { this.handleSettingsBack(); },
          onKeepAliveChange: (audioOn: boolean, locationOn: boolean) => {
            this.applyKeepAlive(audioOn, locationOn);
          },
          onUnbind: () => { this.unbindDevice(); },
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
                keepAliveAudio: this.keepAliveAudio,
                keepAliveLocation: this.keepAliveLocation,
                autoReconnect: this.autoReconnect,
                reloadKey: this.reloadKey,
                themeKey: this.themeKey,
                themePref: this.themePref,
                onToggleTheme: () => { this.toggleTheme(); },
                onOpenSettings: () => { this.showSettings = true; },
                onKeepAliveState: (audioOn: boolean, locationOn: boolean) => {
                  this.keepAliveAudio = audioOn;
                  this.keepAliveLocation = locationOn;
                },
                onBoundChange: (bound: boolean) => {
                  this.bound = bound;
                },
              })
            } else if (this.tab === this.TAB_FARM) {
              FarmTab()
            } else if (this.tab === this.TAB_CHAT) {
              ChatTab()
            } else {
              LogsTab()
            }
          }
          .width('100%')
          .layoutWeight(1)
          .clip(false)

          // Gate 15B：Apple iOS 极简毛玻璃通栏底栏（无选中底块；0.5vp 极细分隔线；延伸覆盖底部安全区）
          // 聊天详情页打开时隐藏底部主导航栏，详情页占满全屏高度。
          if (!this.chatDetailOpen()) {
            Row() {
              this.TabItem(this.TAB_CONNECT, 'link', '连接')
              this.TabItem(this.TAB_FARM, 'sprout', '种植')
              this.TabItem(this.TAB_CHAT, 'chat', '聊天')
              this.TabItem(this.TAB_LOGS, 'logs', '日志')
            }
            .width('100%')
            .height(56)
            .padding({ left: Space.x2, right: Space.x2 })
            .alignItems(VerticalAlign.Center)
            // Gate 16B：移除跟随系统浅色导致暗夜发灰的 BlurStyle，改为严格跟随 App 主题的半透明底色
            // 暗夜 #F5141416 + 顶部 0.5vp #2C2C2E；晴昼 #F5FFFFFF + 顶部 0.5vp #E5E5EA
            .backgroundColor(Color2.tabBarBg)
            .border({ width: { top: 0.5 }, color: Color2.barLine })
            .expandSafeArea([SafeAreaType.SYSTEM], [SafeAreaEdge.BOTTOM])
          }
        }
        .width('100%')
        .height('100%')
        .backgroundColor(Color2.canvas)
      }
    }
    .width('100%')
    .height('100%')
  }

  /** Gate 13D：维护 / 封禁门禁卡片（Apple 令牌；浅深双主题自适应）。 */
  @Builder
  GateCard(kind: string) {
    Column() {
      Column({ space: Space.x4 }) {
        Row({ space: Space.x2 }) {
          Circle()
            .width(8)
            .height(8)
            .fill(kind === 'maintenance' ? Color2.accentFill : Color2.danger)
          Text(kind === 'maintenance' ? '系统维护中' : '账号受限')
            .fontSize(Type.caption)
            .fontWeight(FontWeight.Medium)
            .fontColor(kind === 'maintenance' ? Color2.accent : Color2.danger)
        }
        .width('100%')

        Text(kind === 'maintenance' ? '系统维护中' : '当前账号无法继续使用')
          .fontSize(Type.title)
          .fontWeight(FontWeight.Medium)
          .fontColor(Color2.label)
          .width('100%')

        Text(this.gateMessage.length > 0
          ? this.gateMessage
          : (kind === 'maintenance'
            ? '系统正在进行升级与维护，完成后将自动恢复服务。'
            : '当前账号已被限制使用，请查看邮件通知或联系管理员核实。'))
          .fontSize(Type.body)
          .fontColor(Color2.labelSecondary)
          .lineHeight(22)
          .width('100%')

        if (kind === 'maintenance') {
          Column({ space: 4 }) {
            Text('预计恢复时间')
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
              .width('100%')
            Text(this.gateResumeText())
              .fontSize(Type.body)
              .fontWeight(FontWeight.Medium)
              .fontColor(Color2.label)
              .fontFeature('"tnum" on')
              .width('100%')
          }
          .width('100%')
          .padding(Space.x3)
          .borderRadius(Radius.field)
          .backgroundColor(Color2.raised)
          .border({ width: 1, color: Color2.hairline })
        }

        Text(kind === 'maintenance'
          ? '维护结束后隧道与种植任务会自动恢复，无需手动重新开启；期间不会反复提示错误。'
          : '如有异议请联系管理员；解封后可点击下方按钮重新检查。')
          .fontSize(Type.micro)
          .fontColor(Color2.labelTertiary)
          .lineHeight(18)
          .width('100%')

        Button({ type: ButtonType.Capsule }) {
          Text(this.gateBusy ? '正在检查…' : '重新检查')
            .fontSize(Type.body)
            .fontWeight(FontWeight.Medium)
            .fontColor('#FFFFFF')
        }
        .width('100%')
        .height(44)
        .backgroundColor(Color2.accentFill)
        .enabled(!this.gateBusy)
        .accessibilityText('重新检查服务状态')
        .onClick(() => { this.retryGate(); })
      }
      .width('100%')
      .padding(Space.x6)
      .borderRadius(Radius.card)
      .backgroundColor(Color2.surface)
      .border({ width: 1, color: Color2.hairline })
    }
    .width('100%')
    .height('100%')
    .padding({ left: Space.x4, right: Space.x4 })
    .justifyContent(FlexAlign.Center)
    .backgroundColor(Color2.canvas)
  }

  @Builder
  TabItem(index: number, kind: string, label: string) {
    // Gate 24：4 个 Tab（连接/种植/聊天/日志）等宽 layoutWeight(1)，内部严格水平 + 垂直居中；
    // 图标固定 24vp×24vp 居中，红点角标叠层定位在右上角，绝不挤偏图标位置。
    Column({ space: 4 }) {
      Stack({ alignContent: Alignment.TopEnd }) {
        Row() {
          AppIcon({
            kind: kind,
            iconSize: 24,
            color: this.tab === index ? Color2.accent : Color2.tabIdle,
          })
        }
        .width(24)
        .height(24)
        .justifyContent(FlexAlign.Center)
        .alignItems(VerticalAlign.Center)

        if (index === this.TAB_CHAT && this.chatUnread > 0) {
          Text(this.chatUnread > 99 ? '99+' : this.chatUnread.toString())
            .fontSize(9)
            .fontWeight(FontWeight.Medium)
            .fontColor('#FFFFFF')
            .textAlign(TextAlign.Center)
            .constraintSize({ minWidth: 14 })
            .height(14)
            .padding({ left: 3, right: 3 })
            .borderRadius(7)
            .backgroundColor(Color2.danger)
            .offset({ x: 9, y: -5 })
        }
      }
      .width(24)
      .height(24)

      Text(label)
        .fontSize(11)
        .fontColor(this.tab === index ? Color2.accent : Color2.tabIdle)
        .fontWeight(this.tab === index ? FontWeight.Medium : FontWeight.Normal)
    }
    .layoutWeight(1)
    .height(52)
    .alignItems(HorizontalAlign.Center)
    .justifyContent(FlexAlign.Center)
    .backgroundColor(Color.Transparent)
    .onClick(() => {
      if (this.tab !== index) {
        this.tab = index;
        this.onTabChanged();
      }
    })
  }
}
