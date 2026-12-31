import { common } from '@kit.AbilityKit';
import { connection } from '@kit.NetworkKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';
import { LinkStatus, TunnelParams, TunnelPhase, TunnelSnapshot } from '../model/Models';
import { ApiClient } from './ApiClient';
import { Credential } from './Credential';
import { KeepAlive, KeepAliveState, KeepAliveStatus } from './KeepAlive';
import { RuntimeState } from './RuntimeState';
import { SettingsStore } from './Storage';
import { TunnelBridge } from './TunnelBridge';

const TAG: string = 'SfaWatchdog';
const DOMAIN: number = 0x0001;

/** 持久化键：用户期望隧道在线（Gate 10D 永生看门狗的唯一真相源）。 */
export const DESIRED_TUNNEL_KEY: string = 'desired_tunnel_on';
export const DESIRED_TUNNEL_SCHEMA_KEY: string = 'desired_tunnel_schema';
/** 连续离线达到该秒数即判定 5G 僵尸连接并重启 frpc（30~45 秒窗口）。 */
export const OFFLINE_THRESHOLD_SECONDS: number = 35;
/** 心跳/状态探测连续失败达到该次数即重启 frpc。 */
export const HEARTBEAT_FAIL_LIMIT: number = 3;
/** 重连退避阶梯（秒）：Gate 24 定为 3 → 6 → 12 → 30 → 60（60 封顶，永不放弃）。 */
export const BACKOFF_STEPS: number[] = [3, 6, 12, 30, 60];
/** 网络切换（Wi-Fi ↔ 5G）静默重连防抖（毫秒）。 */
export const NETWORK_DEBOUNCE_MS: number = 2000;
/** 看门狗巡检周期（毫秒）。 */
export const WATCH_INTERVAL_MS: number = 5000;

export type AuthRevokeListener = (code: string, message: string) => void;

/**
 * 隧道「期望在线」永生看门狗（Gate 10D / v0.2.11）。
 *
 * 状态机：
 *  - desired_tunnel_on 持久化在 preferences；开启隧道置 true；
 *  - **仅当** 用户手动关闭隧道、主动解除绑定、或服务端返回 401 / TOKEN_REVOKED /
 *    KICKED_OUT（含网页切换至通道 B）时置 false；
 *  - App 被系统回收重启 / 远程升级拉起后，只要 isBound && desired_tunnel_on 即自动拉起
 *    隧道与已勾选的保活模式；
 *  - desired_tunnel_on && 网络可用时，连续 35 秒服务端离线或探测连续失败 3 次 →
 *    停旧 frpc → 拉起新 frpc，退避 5→15→30→60 秒封顶，重连成功后清零；
 *  - 网络切换（netAvailable / netCapabilitiesChange）2 秒防抖静默重连；
 *  - 凭证失效立即熔断：停隧道与看门狗、desired 置 false、清本地凭据，避免无限撞墙。
 */
export class TunnelWatchdog {
  private static context: common.UIAbilityContext | null = null;
  private static hostIp: string = '';
  private static port: string = '42555';
  private static keepAliveAudio: boolean = true;
  private static keepAliveLocation: boolean = false;
  private static autoReconnect: boolean = true;

  private static desiredOn: boolean = false;
  private static started: boolean = false;
  private static timer: number = -1;
  private static debounceTimer: number = -1;
  private static ticking: boolean = false;
  private static reconnecting: boolean = false;

  private static offlineSince: number = 0;
  private static failCount: number = 0;
  private static backoffIndex: number = 0;
  private static nextReconnectAt: number = 0;
  /** Gate 12A：保活失败后的重试冷却截止时间（避免每 5 秒重复弹失败 toast）。 */
  private static keepAliveRetryAt: number = 0;

  private static api: ApiClient = new ApiClient();
  private static listeners: AuthRevokeListener[] = [];

  /** 注册凭证失效回调（由 Index 弹窗并刷新界面）。 */
  static onAuthRevoked(listener: AuthRevokeListener): void {
    if (!TunnelWatchdog.listeners.includes(listener)) {
      TunnelWatchdog.listeners.push(listener);
    }
  }

  static offAuthRevoked(listener: AuthRevokeListener): void {
    TunnelWatchdog.listeners = TunnelWatchdog.listeners.filter(
      (item: AuthRevokeListener) => item !== listener);
  }

  /** 由 Index 注入上下文与设置；任何设置变更后同步调用。 */
  static configure(context: common.UIAbilityContext, hostIp: string, port: string,
    keepAliveAudio: boolean, keepAliveLocation: boolean, autoReconnect: boolean): void {
    TunnelWatchdog.context = context;
    TunnelWatchdog.hostIp = hostIp;
    TunnelWatchdog.port = port;
    TunnelWatchdog.keepAliveAudio = keepAliveAudio;
    TunnelWatchdog.keepAliveLocation = keepAliveLocation;
    TunnelWatchdog.autoReconnect = autoReconnect;
  }

  static desired(): boolean {
    return TunnelWatchdog.desiredOn;
  }

  static isStarted(): boolean {
    return TunnelWatchdog.started;
  }

  static backoffIndexForTest(): number {
    return TunnelWatchdog.backoffIndex;
  }

  /** 错误文本 → 熔断码（STALE_AUTH 为过期在途请求，静默忽略）。 */
  static authRevokeCode(message: string): string {
    if (message.indexOf('STALE_AUTH') >= 0) {
      return '';
    }
    if (message.indexOf('KICKED_OUT') >= 0) {
      return 'KICKED_OUT';
    }
    if (message.indexOf('TOKEN_REVOKED') >= 0) {
      return 'TOKEN_REVOKED';
    }
    if (message.indexOf('HTTP 401') >= 0) {
      return 'TOKEN_REVOKED';
    }
    return '';
  }

  /** 退避阶梯：索引越界钳制在最后一档（60 秒封顶）。 */
  static backoffSecondsAt(index: number): number {
    const safe: number = Math.max(0, Math.min(index, BACKOFF_STEPS.length - 1));
    return BACKOFF_STEPS[safe];
  }

  /** 是否达到重启阈值：离线 ≥ 35 秒 或 连续失败 ≥ 3 次。 */
  static shouldRestart(offlineSeconds: number, failCount: number): boolean {
    if (offlineSeconds >= OFFLINE_THRESHOLD_SECONDS) {
      return true;
    }
    return failCount >= HEARTBEAT_FAIL_LIMIT;
  }

  static revokeMessage(code: string): string {
    if (code === 'KICKED_OUT') {
      return '您的账号已在其他设备重新绑定，当前连接已退出';
    }
    return '设备已解绑或已切换至其他通道，请重新扫码绑定';
  }

  /**
   * Gate 24B：隧道随 App 启动自动连接（desired_tunnel_on 默认恒开）。
   *
   * 冷启动 / 进程恢复 / 断网恢复后，只要本机仍处于已绑定态即自动拉起隧道并交给看门狗
   * 指数退避维持；界面不再提供手动开关隧道入口（仅解绑/吊销才会清凭据停止）。
   */
  static async ensureStarted(): Promise<void> {
    const paired: boolean = await Credential.paired();
    if (!paired) {
      TunnelWatchdog.desiredOn = false;
      TunnelWatchdog.started = true;
      TunnelWatchdog.ensureTimer();
      return;
    }
    TunnelWatchdog.desiredOn = true;
    await SettingsStore.put(DESIRED_TUNNEL_KEY, true);
    TunnelWatchdog.started = true;
    TunnelWatchdog.ensureTimer();
    if (TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      return;
    }
    await TunnelWatchdog.startTunnelCore();
    TunnelWatchdog.offlineSince = Date.now();
  }

  /** 用户开启隧道（电源按钮 / 首次绑定成功）：置期望在线并确保隧道在跑。 */
  static async startDesired(): Promise<void> {
    TunnelWatchdog.desiredOn = true;
    await SettingsStore.put(DESIRED_TUNNEL_KEY, true);
    TunnelWatchdog.started = true;
    TunnelWatchdog.resetBackoff();
    TunnelWatchdog.ensureTimer();
    if (TunnelBridge.status().phase === TunnelPhase.RUNNING) {
      return;
    }
    await TunnelWatchdog.startTunnelCore();
    TunnelWatchdog.offlineSince = Date.now();
  }

  /** 隧道已由页面拉起（ConnectTab.startTunnel）：只同步期望状态与看门狗计时。 */
  static async onManualStart(): Promise<void> {
    TunnelWatchdog.desiredOn = true;
    await SettingsStore.put(DESIRED_TUNNEL_KEY, true);
    TunnelWatchdog.started = true;
    TunnelWatchdog.resetBackoff();
    TunnelWatchdog.offlineSince = Date.now();
    TunnelWatchdog.ensureTimer();
  }

  /** 用户手动关闭隧道：唯一允许把期望状态置 false 的入口之一。 */
  static async onManualStop(): Promise<void> {
    TunnelWatchdog.desiredOn = false;
    await SettingsStore.put(DESIRED_TUNNEL_KEY, false);
    TunnelWatchdog.started = false;
    TunnelWatchdog.stopTimer();
    TunnelWatchdog.stopDebounce();
    TunnelWatchdog.resetBackoff();
  }

  /** 网络变化（Wi-Fi ↔ 5G）：desired 在线且网络可用时 2 秒防抖静默重连。 */
  static onNetworkChanged(available: boolean): void {
    if (!available) {
      return;
    }
    if (!TunnelWatchdog.started || !TunnelWatchdog.desiredOn) {
      return;
    }
    if (!TunnelWatchdog.autoReconnect) {
      return;
    }
    TunnelWatchdog.stopDebounce();
    TunnelWatchdog.debounceTimer = setTimeout(() => {
      TunnelWatchdog.debounceTimer = -1;
      TunnelWatchdog.silentReconnect();
    }, NETWORK_DEBOUNCE_MS);
  }

  /** 设置页改了宿主地址/端口后立即重启隧道（保留期望状态）。 */
  static async restartForSettingsChange(): Promise<void> {
    if (!TunnelWatchdog.started || !TunnelWatchdog.desiredOn) {
      return;
    }
    const paired: boolean = await Credential.paired();
    if (!paired) {
      return;
    }
    await TunnelWatchdog.restartTunnel('settings');
  }

  /** 外部（ConnectTab / FarmTab 轮询）发现凭证失效：走同一熔断路径。 */
  static async onDetectedRevoke(code: string): Promise<void> {
    await TunnelWatchdog.handleAuthRevoked(code);
  }

  /** 主动解除绑定：停隧道与看门狗、desired 置 false、清本地凭据。 */
  static async forceStopAndDisable(): Promise<void> {
    TunnelWatchdog.desiredOn = false;
    await SettingsStore.put(DESIRED_TUNNEL_KEY, false);
    TunnelWatchdog.started = false;
    TunnelWatchdog.reconnecting = false;
    TunnelWatchdog.stopTimer();
    TunnelWatchdog.stopDebounce();
    TunnelWatchdog.resetBackoff();
    try {
      TunnelBridge.stop();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'stop failed: %{public}s', Redactor.clean(String(error)));
    }
    if (TunnelWatchdog.context !== null) {
      try {
        await KeepAlive.stop(TunnelWatchdog.context);
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'keepalive stop failed: %{public}s',
          Redactor.clean(String(error)));
      }
    }
    await Credential.clear();
    TunnelWatchdog.clearRuntime();
  }

  private static async silentReconnect(): Promise<void> {
    if (!TunnelWatchdog.started || !TunnelWatchdog.desiredOn || TunnelWatchdog.reconnecting) {
      return;
    }
    const paired: boolean = await Credential.paired();
    if (!paired) {
      return;
    }
    TunnelWatchdog.offlineSince = Date.now();
    TunnelWatchdog.failCount = 0;
    await TunnelWatchdog.restartTunnel('network');
  }

  private static async restartTunnel(reason: string): Promise<void> {
    if (TunnelWatchdog.reconnecting) {
      return;
    }
    TunnelWatchdog.reconnecting = true;
    try {
      hilog.info(DOMAIN, TAG, 'restart tunnel reason=%{public}s backoff=%{public}d',
        reason, TunnelWatchdog.backoffIndex);
      TunnelBridge.stop();
      await TunnelWatchdog.startTunnelCore();
      const snapshot: TunnelSnapshot = TunnelBridge.status();
      if (snapshot.phase === TunnelPhase.FAILED) {
        const wait: number = TunnelWatchdog.backoffSecondsAt(TunnelWatchdog.backoffIndex);
        if (TunnelWatchdog.backoffIndex < BACKOFF_STEPS.length - 1) {
          TunnelWatchdog.backoffIndex += 1;
        }
        TunnelWatchdog.nextReconnectAt = Date.now() + wait * 1000;
        TunnelWatchdog.offlineSince = Date.now();
      } else {
        TunnelWatchdog.offlineSince = Date.now();
        TunnelWatchdog.failCount = 0;
      }
    } catch (error) {
      const wait: number = TunnelWatchdog.backoffSecondsAt(TunnelWatchdog.backoffIndex);
      if (TunnelWatchdog.backoffIndex < BACKOFF_STEPS.length - 1) {
        TunnelWatchdog.backoffIndex += 1;
      }
      TunnelWatchdog.nextReconnectAt = Date.now() + wait * 1000;
      hilog.warn(DOMAIN, TAG, 'restart failed: %{public}s',
        Redactor.clean(String(error)));
    } finally {
      TunnelWatchdog.reconnecting = false;
    }
  }

  /**
   * Gate 10H：本地隧道参数缺失/不完整时，用设备令牌向服务端自愈拉取并落盘。
   * 返回 true 表示当前本地已有有效参数（原本有效或拉取成功）。
   */
  static async healTunnelParams(): Promise<boolean> {
    if (await Credential.hasValidTunnel()) {
      return true;
    }
    const token: string | null = await Credential.token();
    if (token === null || token.length === 0) {
      return false;
    }
    TunnelWatchdog.api.setToken(token);
    try {
      const fresh: TunnelParams = await TunnelWatchdog.api.refreshTunnel();
      const safe: TunnelParams = TunnelParams.normalize(fresh);
      if (!Credential.isValidTunnel(safe)) {
        return false;
      }
      await Credential.saveTunnel(safe);
      return true;
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'heal tunnel failed: %{public}s',
        Redactor.clean((error as Error).message));
      return false;
    }
  }

  private static async startTunnelCore(): Promise<void> {
    const ctx: common.UIAbilityContext | null = TunnelWatchdog.context;
    if (ctx === null) {
      return;
    }
    // Gate 12A：自愈拉取只是「参数缺失时的兜底」，绝不能当作启动门禁提前 return。
    // 旧逻辑 `if (!(await healTunnelParams())) return;` 一旦后台自愈失败就直接跳过
    // TunnelBridge.start 与其后的 KeepAlive.apply，形成「隧道没起、保活没拉」的回归。
    if (!(await Credential.hasValidTunnel())) {
      await TunnelWatchdog.healTunnelParams();
    }
    let tunnel: TunnelParams | null = null;
    try {
      tunnel = await Credential.tunnel();
    } catch (error) {
      tunnel = null;
    }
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
    params.local_ip = TunnelWatchdog.hostIp.trim().length > 0
      ? TunnelWatchdog.hostIp.trim() : '127.0.0.1';
    const portValue: number = Number.parseInt(TunnelWatchdog.port, 10);
    const localPort: number = (Number.isNaN(portValue) || portValue < 1 || portValue > 65535)
      ? 42555 : portValue;
    params.hdc_port = localPort;
    params.proxy_metadatas = safe.proxy_metadatas;
    params.tunnel_token = safe.tunnel_token;
    params.metadatas = safe.metadatas;

    const runtime: RuntimeState = RuntimeState.get();
    let snapshot: TunnelSnapshot = new TunnelSnapshot();
    try {
      snapshot = TunnelBridge.start(params, localPort, ctx.cacheDir);
    } catch (error) {
      runtime.localPhase = TunnelPhase.FAILED;
      runtime.error = Redactor.clean((error as Error).message);
      return;
    }
    runtime.localPhase = snapshot.phase;
    if (snapshot.phase !== TunnelPhase.RUNNING) {
      // Gate 12A：隧道启动失败时也不熄灭已开启的保活（保活与隧道启停解耦，
      // 由 ensureActive 幂等托管；隧道重连成功后立即再次确认）。
      await TunnelWatchdog.ensureKeepAlive(ctx);
      return;
    }
    await TunnelWatchdog.ensureKeepAlive(ctx);
  }

  /**
   * Gate 12A：幂等拉起保活（手动启动 / 自愈启动 / 看门狗重连 / 周期巡检共用）。
   * 只要用户开启了音频或定位保活，就确保 AVSession + AUDIO_PLAYBACK +
   * STREAM_USAGE_GAME + CONCURRENCY_MIX_WITH_OTHERS 真实存活。
   */
  private static async ensureKeepAlive(ctx: common.UIAbilityContext): Promise<void> {
    if (!TunnelWatchdog.keepAliveAudio && !TunnelWatchdog.keepAliveLocation) {
      return;
    }
    const runtime: RuntimeState = RuntimeState.get();
    // 冷却期内（上次保活失败后 30 秒）不重复尝试，避免每 5 秒巡检反复弹失败 toast
    const now: number = Date.now();
    if (now < TunnelWatchdog.keepAliveRetryAt) {
      return;
    }
    try {
      // Gate 12A：链路真实存活时走 ensure 零开销直返；已失效则走 apply 完整重建
      // Gate 12C：重建冷却期内绝不拆建（否则回调短暂停摆会让看门狗每 5 秒拆一次长时任务，
      // 反而触发系统取消长时任务并冻结进程）。冷却期直接复用当前状态。
      let status: KeepAliveStatus;
      if (KeepAlive.isAlive()) {
        status = await KeepAlive.ensure(ctx, TunnelWatchdog.keepAliveAudio, TunnelWatchdog.keepAliveLocation);
      } else if (!KeepAlive.rebuildAllowed()) {
        hilog.info(DOMAIN, TAG, '保活重建冷却中，跳过本轮拆建（reason=cooldown）');
        status = KeepAlive.current();
      } else {
        status = await KeepAlive.apply(ctx, TunnelWatchdog.keepAliveAudio, TunnelWatchdog.keepAliveLocation);
      }
      runtime.keepAlive = status.state;
      runtime.keepAliveDetail = (status.state === KeepAliveState.ACTIVE
        && status.failedModes.length === 0) ? '' : status.detail;
      if (status.state === KeepAliveState.FAILED) {
        TunnelWatchdog.keepAliveRetryAt = now + 30000;
      } else {
        TunnelWatchdog.keepAliveRetryAt = 0;
      }
      if (status.state === KeepAliveState.ACTIVE
        && (status.audioActive !== TunnelWatchdog.keepAliveAudio
          || status.locationActive !== TunnelWatchdog.keepAliveLocation)) {
        // 失败回弹后以真实状态为准，避免看门狗每轮重复尝试已失败的开关
        TunnelWatchdog.keepAliveAudio = status.audioActive;
        TunnelWatchdog.keepAliveLocation = status.locationActive;
      }
    } catch (error) {
      TunnelWatchdog.keepAliveRetryAt = now + 30000;
      runtime.keepAlive = KeepAliveState.FAILED;
      runtime.keepAliveDetail = '后台保活失败：' + Redactor.clean((error as Error).message);
    }
  }

  private static ensureTimer(): void {
    if (TunnelWatchdog.timer >= 0) {
      return;
    }
    TunnelWatchdog.timer = setInterval(() => {
      TunnelWatchdog.tick();
    }, WATCH_INTERVAL_MS);
  }

  private static stopTimer(): void {
    if (TunnelWatchdog.timer >= 0) {
      clearInterval(TunnelWatchdog.timer);
      TunnelWatchdog.timer = -1;
    }
  }

  private static stopDebounce(): void {
    if (TunnelWatchdog.debounceTimer >= 0) {
      clearTimeout(TunnelWatchdog.debounceTimer);
      TunnelWatchdog.debounceTimer = -1;
    }
  }

  private static resetBackoff(): void {
    TunnelWatchdog.offlineSince = 0;
    TunnelWatchdog.failCount = 0;
    TunnelWatchdog.backoffIndex = 0;
    TunnelWatchdog.nextReconnectAt = 0;
  }

  private static networkAvailable(): boolean {
    try {
      return connection.hasDefaultNetSync();
    } catch (error) {
      // 查询 API 异常时按可用处理，避免看门狗失效
      return true;
    }
  }

  private static markOnline(): void {
    TunnelWatchdog.offlineSince = 0;
    TunnelWatchdog.failCount = 0;
    TunnelWatchdog.backoffIndex = 0;
    TunnelWatchdog.nextReconnectAt = 0;
    RuntimeState.get().serverOnline = true;
  }

  private static async tick(): Promise<void> {
    if (TunnelWatchdog.ticking) {
      return;
    }
    if (!TunnelWatchdog.started || !TunnelWatchdog.desiredOn || TunnelWatchdog.reconnecting) {
      return;
    }
    const now: number = Date.now();
    if (now < TunnelWatchdog.nextReconnectAt) {
      return;
    }
    if (!TunnelWatchdog.networkAvailable()) {
      return;
    }
    TunnelWatchdog.ticking = true;
    try {
      const paired: boolean = await Credential.paired();
      if (!paired) {
        return;
      }
      const token: string | null = await Credential.token();
      if (token !== null) {
        TunnelWatchdog.api.setToken(token);
      }
      // Gate 12A：这里绝不再周期查询 AssetStore（Credential.hasValidTunnel 已走内存镜像），
      // 且只在内存镜像缺失/无效时才向服务端自愈拉取，避免后台锁屏时反复访问加密存储。
      if (!Credential.isValidTunnel(Credential.cachedTunnel())) {
        await TunnelWatchdog.healTunnelParams();
      }
      // Gate 12A：每轮巡检都确认保活链路真实存活（AVSession + 长时任务 + 渲染器），
      // 系统回收/打断后立即重建，避免息屏掉线。
      const ctx: common.UIAbilityContext | null = TunnelWatchdog.context;
      if (ctx !== null) {
        await TunnelWatchdog.ensureKeepAlive(ctx);
      }
      let status: LinkStatus | null = null;
      try {
        status = await TunnelWatchdog.api.linkStatus();
      } catch (error) {
        const text: string = Redactor.clean((error as Error).message);
        const code: string = TunnelWatchdog.authRevokeCode(text);
        if (code.length > 0) {
          await TunnelWatchdog.handleAuthRevoked(code);
          return;
        }
        TunnelWatchdog.failCount += 1;
      }
      if (status !== null) {
        if (status.channel === 'frp') {
          await TunnelWatchdog.handleAuthRevoked('CHANNEL_SWITCHED');
          return;
        }
        if (status.online) {
          TunnelWatchdog.markOnline();
          return;
        }
        // 服务端明确离线：累计离线起点，心跳失败计数清零
        TunnelWatchdog.failCount = 0;
        if (TunnelWatchdog.offlineSince <= 0) {
          TunnelWatchdog.offlineSince = now;
        }
      }
      const offlineSeconds: number = TunnelWatchdog.offlineSince > 0
        ? (now - TunnelWatchdog.offlineSince) / 1000 : 0;
      if (TunnelWatchdog.shouldRestart(offlineSeconds, TunnelWatchdog.failCount)) {
        await TunnelWatchdog.restartTunnel('watchdog');
      }
    } finally {
      TunnelWatchdog.ticking = false;
    }
  }

  private static async handleAuthRevoked(code: string): Promise<void> {
    TunnelWatchdog.desiredOn = false;
    await SettingsStore.put(DESIRED_TUNNEL_KEY, false);
    TunnelWatchdog.started = false;
    TunnelWatchdog.stopTimer();
    TunnelWatchdog.stopDebounce();
    TunnelWatchdog.resetBackoff();
    try {
      TunnelBridge.stop();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'stop failed: %{public}s', Redactor.clean(String(error)));
    }
    if (TunnelWatchdog.context !== null) {
      try {
        await KeepAlive.stop(TunnelWatchdog.context);
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'keepalive stop failed: %{public}s',
          Redactor.clean(String(error)));
      }
    }
    await Credential.clear();
    const message: string = TunnelWatchdog.revokeMessage(code);
    const runtime: RuntimeState = RuntimeState.get();
    runtime.bound = false;
    runtime.localPhase = TunnelPhase.STOPPED;
    runtime.serverOnline = false;
    runtime.keepAlive = KeepAliveState.OFF;
    runtime.keepAliveDetail = '';
    runtime.notice = message;
    runtime.error = message;
    runtime.revision += 1;
    for (const listener of TunnelWatchdog.listeners) {
      try {
        listener(code, message);
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'listener failed');
      }
    }
  }

  private static clearRuntime(): void {
    const runtime: RuntimeState = RuntimeState.get();
    runtime.bound = false;
    runtime.localPhase = TunnelPhase.STOPPED;
    runtime.serverOnline = false;
    runtime.keepAlive = KeepAliveState.OFF;
    runtime.keepAliveDetail = '';
    runtime.revision += 1;
  }
}
