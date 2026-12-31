import { common, bundleManager } from '@kit.AbilityKit';
import { promptAction } from '@kit.ArkUI';
import { scanBarcode, scanCore } from '@kit.ScanKit';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import {
  CfPayload, CfSample, CfSnapshot, Metrics, ServerMetricPoint, TunnelParams,
  TunnelPhase, TunnelSnapshot, cfSamplesOf, cfValue,
} from '../model/Models';
import { ApiClient, ApiGuard } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { SettingsStore } from '../service/Storage';
import { TunnelBridge } from '../service/TunnelBridge';
import { KeepAlive, KeepAliveState, KeepAliveStatus } from '../service/KeepAlive';
import { AppLifecycle } from '../service/AppLifecycle';
import { RuntimeState } from '../service/RuntimeState';
import { TunnelWatchdog } from '../service/TunnelWatchdog';
import { ChatService } from '../service/ChatService';
import { AppState } from '../service/AppState';
import { AppIcon } from './Icons';

/**
 * 连接页：一屏只讲一件事——隧道是否通。
 *
 * 设计依据（appllama-app-design-skill）：
 *  - 一个焦点：状态卡；启停收敛到右上角电源图标（停止前原生确认弹窗）
 *  - 状态卡用 surface + hairline，不用渐变（无品牌理由）
 *  - 数字与时间用 tabular-nums，徽章用 Radius.badge
 *
 * Gate 5 关键修复：
 *  1. 三项实时指标改为在 build() 内直接读 @State（按值传参 @Builder 不随状态刷新）。
 *  2. 右上角电源图标：运行中点击弹原生确认框；未启动时点击一键启动。
 *
 * Gate 6B 调整（对齐截图标注）：
 *  - 右上角按钮顺序：扫码 → 设置 → 电源；
 *  - 三栏卡片文案：「在线人数 / 活动任务 / 业务状态（纯文字无圆点）」；
 *  - Gate 10D：任务状态条移至页面最顶部（与 Web task-strip 对齐），实时监测面板置底；
 *  - 实时监测改为服务端真实 CPU/内存曲线（消费 server_metrics_history）、
 *    本次/累计时长、下行/累计流量、CPU/内存 KPI；
 *  - 心跳 POST /api/v1/link/ping 按增量 delta 上报 online_seconds / down_bytes，仅前台运行。
 *
 * Gate 7A：
 *  - linkPing 附带上报本机 app_version_code / app_version_name（bundleManager 读取真实安装包版本）；
 *  - metrics.has_update 为 true 时展示柔和的新版本提醒条，点击弹确认框后调用
 *    POST /api/v1/app/upgrade/push 由服务端两段式推送安装。
 */
/** Gate 24：连接主控四态有限状态机常量。 */
const CONNECT_TIMEOUT_MS: number = 15000;
const CTRL_BACKOFF_SECONDS: number[] = [3, 6, 12, 30, 60];
const CTRL_IDLE: string = 'idle';
const CTRL_CONNECTING: string = 'connecting';
const CTRL_CONNECTED: string = 'connected';
const CTRL_ERROR: string = 'error';

/** Gate 13D：CF 监控时间窗分段（与 Web 端白名单一致）。 */
class CfHourChip {
  value: string = '';
  label: string = '';

  constructor(value: string, label: string) {
    this.value = value;
    this.label = label;
  }
}

const CF_HOURS: CfHourChip[] = [
  new CfHourChip('0.167', '10分'), new CfHourChip('0.5', '30分'),
  new CfHourChip('1', '1小时'), new CfHourChip('6', '6小时'),
  new CfHourChip('24', '24小时'),
];

/** Gate 10D：两位补零（倒计时 HH:MM:SS 格式化用）。 */
function pad2(n: number): string {
  return n.toString().padStart(2, '0');
}

/** 剩余秒数（按绝对时间戳 wake_at，秒级）；wake_at 无效返回 -1。 */
function remainingSeconds(wakeAt: number): number {
  if (!Number.isFinite(wakeAt) || wakeAt <= 0) {
    return -1;
  }
  return Math.max(0, Math.floor(wakeAt) - Math.floor(Date.now() / 1000));
}

/** 把「约 N 秒后」替换为「约 HH:MM:SS 后」；到点显示「即将开始」（与 Web task-countdown.js 同口径）。 */
function formatTaskCountdown(text: string, wakeAt: number): string {
  if (text.length === 0) {
    return text;
  }
  const left: number = remainingSeconds(wakeAt);
  if (left < 0) {
    return text;
  }
  if (left <= 0) {
    return text.replace(/约\s*\d+\s*秒后/, '即将开始');
  }
  const sec: number = Math.floor(left);
  const hhmmss: string = pad2(Math.floor(sec / 3600)) + ':'
    + pad2(Math.floor((sec % 3600) / 60)) + ':' + pad2(sec % 60);
  if (/约\s*\d+\s*秒后/.test(text)) {
    return text.replace(/约\s*\d+\s*秒后/, '约 ' + hhmmss + ' 后');
  }
  if (/约\s*\d{2}:\d{2}:\d{2}\s*后/.test(text)) {
    return text.replace(/约\s*\d{2}:\d{2}:\d{2}\s*后/, '约 ' + hhmmss + ' 后');
  }
  return text;
}

@Component
export struct ConnectTab {
  @Prop hostIp: string;
  @Prop port: string;
  @Prop keepAliveAudio: boolean;
  @Prop keepAliveLocation: boolean;
  @Prop autoReconnect: boolean;
  @Prop reloadKey: number;
  /** Gate 10E：当前主题名与日月切换回调（浅色显示月亮、深色显示太阳）。 */
  @Prop themeKey: string;
  /** Gate 12B：主题偏好原值（daylight / orbital / auto），用于三态图标与提示。 */
  @Prop themePref: string;
  // 关键：bound / serverOnline / keepAlive 的真相源在 RuntimeState 单例里。
  // 切 Tab 重建组件时，aboutToAppear 会从全局态立刻恢复，
  // 不会再出现"卡片说正常、三栏说未启动"的分裂。
  @State private phase: TunnelPhase = TunnelPhase.STOPPED;
  @State private serverOnline: boolean = false;
  @State private paired: boolean = false;
  @State private detail: string = '';
  @State private stepError: string = '';
  /** Gate 10H：本地隧道参数是否有效（无效时恢复扫码图标，打破已绑定无参数死锁）。 */
  @State private tunnelReady: boolean = true;
  @State private busy: boolean = false;
  @State private keepAliveActive: boolean = false;
  @State private keepAliveError: string = '';
  @State private metrics: Metrics = new Metrics();
  /** 每次显式刷新 +1：ArkUI 对「多次 await 后批量赋值」不保证立刻重绘，用它强制刷新。 */
  @State private refreshTick: number = 0;

  // 实时监测面板（数据来自 Go 隧道字节计数 + 服务端 /api/v1/metrics）
  @State private downTotal: number = 0;          // 本次隧道下行累计（服务端→客户端）
  @State private durationSec: number = 0;        // 本次隧道开启时长
  @State private serverCpuPct: number = 0;
  @State private serverMemUsedMb: number = 0;
  @State private serverMemTotalMb: number = 0;
  @State private totalDownBytes: number = 0;     // 累计下行（含未上报增量）
  @State private totalOnlineSec: number = 0;     // 累计在线（含未上报增量）

  private runtime: RuntimeState = RuntimeState.get();
  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private monTimer: number = -1;
  /** Gate 10D：顶部状态条倒计时（每秒按 wake_at 绝对时间戳重算）。 */
  private countdownTimer: number = -1;
  private taskStripBase: string = '';
  /** 绑定/启动后的快速建连追踪剩余次数（每 1.2s 查一次 link/status，直到服务端确认在线）。 */
  private fastRetries: number = 0;

  // 本机安装包版本（bundleManager 读取，供心跳上报与升级提示）
  private appVersionCode: number = 0;
  private appVersionName: string = '';
  private versionReported: boolean = false;
  @State private upgrading: boolean = false;
  /** Gate 17A：升级执行期间的实时阶段文案（来自服务端 upgrade.status / message）。 */
  @State private upgradeStage: string = '';
  private upgradeWatch: number = -1;
  private kickedNotified: boolean = false;

  // 采样中间量（非渲染状态）
  private connectedSince: number = 0;
  private lastSampleAt: number = 0;
  // 增量上报基线（防止重复累加）
  private reportedDown: number = 0;
  private reportedOnlineSec: number = 0;
  private cpuHist: number[] = [];
  /** Gate 10D：顶部任务状态条每秒倒计时文案（resume_waiting / wake_at 驱动）。 */
  @State private taskStripText: string = '';
  @State private taskStripWarn: boolean = false;
  /** 上一次 linkPing 实测往返耗时（毫秒），随下一次心跳上报。 */
  private lastPingRtt: number = 0;
  private canvasSettings: RenderingContextSettings = new RenderingContextSettings(true);
  private chartCtx: CanvasRenderingContext2D = new CanvasRenderingContext2D(this.canvasSettings);
  private pingSettings: RenderingContextSettings = new RenderingContextSettings(true);
  private pingCtx: CanvasRenderingContext2D = new CanvasRenderingContext2D(this.pingSettings);
  private canvasReady: boolean = false;
  private pingReady: boolean = false;

  // Gate 13D：CF 监控（系统负载 1/5/15 分 + 四网电信/联通/移动/BGP 延迟）交互图表
  @State private cfLoaded: boolean = false;
  @State private cfEnabled: boolean = false;
  @State private cfHours: string = '0.167';
  @State private cfStale: boolean = false;
  @State private cfSamples: CfSample[] = [];
  @State private cfSnap: CfSnapshot = new CfSnapshot();
  @State private cfHasPing: boolean = false;
  @State private cfLoadActive: number = -1;
  @State private cfPingActive: number = -1;
  private cfTimer: number = -1;
  private cfLoading: boolean = false;

  /** Gate 24：连接主控四态（idle / connecting / connected / error）。 */
  @State private ctrlState: string = CTRL_IDLE;
  @State private ctrlMessage: string = '';
  @State private ctrlRetryIn: number = 0;
  private ctrlBusy: boolean = false;
  private connectTimeoutTimer: number = -1;
  private retryCountdownTimer: number = -1;
  private backoffIndex: number = 0;
  private retryAt: number = 0;

  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
      this.startMonitor();
      this.startCountdown();
      this.startCf();
      this.refreshCtrlState();
      if (this.ctrlState === CTRL_ERROR && this.backoffIndex > 0) {
        // Gate 24：回前台恢复退避倒计时（不额外升级退避档位）
        this.scheduleRetry(false);
      }
      this.tick();
    } else {
      // Gate 24：退后台/熄屏冻结全部 UI 定时器与主控退避计时（隧道与保活不受影响）
      this.stopPolling();
      this.stopMonitor();
      this.stopCountdown();
      this.stopCf();
      this.clearCtrlTimers();
    }
  };

  onOpenSettings: () => void = () => {};
  /** Gate 10E：连接页右上角日月图标一键切换双主题。 */
  onToggleTheme: () => void = () => {};
  /** 保活启动失败自动回弹时同步父组件开关状态。 */
  onKeepAliveState: (audio: boolean, location: boolean) => void = () => {};
  /** Gate 10D：绑定态变化同步给 Index（设置页解绑入口与扫码图标显隐依赖）。 */
  onBoundChange: (bound: boolean) => void = () => {};

  private ctx(): common.UIAbilityContext {
    return getContext(this) as common.UIAbilityContext;
  }

  aboutToAppear(): void {
    AppLifecycle.on(this.lifecycle);
    this.bootstrap();
    this.startMonitor();
    this.startCountdown();
    this.startCf();
  }

  aboutToDisappear(): void {
    AppLifecycle.off(this.lifecycle);
    this.stopUpgradeWatch();
    this.stopPolling();
    this.stopMonitor();
    this.stopCountdown();
    this.stopCf();
    this.clearCtrlTimers();
  }

  /* ---------------------------------------------------------------- Gate 24：连接主控四态 FSM */

  private ctrlBackoffSeconds(index: number): number {
    const safe: number = Math.max(0, Math.min(index, CTRL_BACKOFF_SECONDS.length - 1));
    return CTRL_BACKOFF_SECONDS[safe];
  }

  private clearConnectTimeout(): void {
    if (this.connectTimeoutTimer >= 0) {
      clearTimeout(this.connectTimeoutTimer);
      this.connectTimeoutTimer = -1;
    }
  }

  private clearRetryCountdown(): void {
    if (this.retryCountdownTimer >= 0) {
      clearInterval(this.retryCountdownTimer);
      this.retryCountdownTimer = -1;
    }
    this.ctrlRetryIn = 0;
    this.retryAt = 0;
  }

  private clearCtrlTimers(): void {
    this.clearConnectTimeout();
    this.clearRetryCountdown();
  }

  /** 根据真实相位与服务端在线态投影主控按钮状态（唯一状态投影点）。 */
  private refreshCtrlState(): void {
    if (this.ctrlBusy) {
      this.ctrlState = CTRL_CONNECTING;
      return;
    }
    if (this.phase === TunnelPhase.RUNNING && this.serverOnline) {
      this.ctrlState = CTRL_CONNECTED;
      this.ctrlMessage = '';
      this.backoffIndex = 0;
      this.clearConnectTimeout();
      this.clearRetryCountdown();
      return;
    }
    if (this.phase === TunnelPhase.RUNNING || this.phase === TunnelPhase.STARTING) {
      // 本地隧道已拉起，等待服务端确认在线（tick 快速追踪）
      this.ctrlState = CTRL_CONNECTING;
      return;
    }
    if (this.phase === TunnelPhase.FAILED) {
      this.ctrlState = CTRL_ERROR;
      if (this.stepError.length > 0) {
        this.ctrlMessage = this.stepError;
      } else if (this.ctrlMessage.length === 0) {
        this.ctrlMessage = '隧道连接失败，请检查网络后重试';
      }
      return;
    }
    // STOPPED：期望在线（看门狗托管）→ 重连中；否则空闲
    if (this.paired && TunnelWatchdog.desired() && this.tunnelReady) {
      this.ctrlState = CTRL_ERROR;
      if (this.ctrlMessage.length === 0) {
        this.ctrlMessage = '连接已断开，正在自动重连…';
      }
      return;
    }
    this.ctrlState = CTRL_IDLE;
  }

  /** 指数退避重连：3s → 6s → 12s → 30s → 60s 封顶（成功清零，绝无高频死循环）。 */
  private scheduleRetry(escalate: boolean): void {
    this.clearRetryCountdown();
    const wait: number = this.ctrlBackoffSeconds(this.backoffIndex);
    if (escalate && this.backoffIndex < CTRL_BACKOFF_SECONDS.length - 1) {
      this.backoffIndex += 1;
    }
    this.retryAt = Date.now() + wait * 1000;
    this.ctrlRetryIn = wait;
    this.retryCountdownTimer = setInterval(() => {
      if (this.retryAt <= 0) {
        return;
      }
      const left: number = Math.max(0, Math.ceil((this.retryAt - Date.now()) / 1000));
      this.ctrlRetryIn = left;
      if (left <= 0) {
        this.clearRetryCountdown();
        this.attemptConnect();
      }
    }, 1000);
  }

  /** 15 秒内未确认在线 → 异常态并进入指数退避重连。 */
  private onConnectTimeout(): void {
    if (this.ctrlState !== CTRL_CONNECTING) {
      return;
    }
    this.ctrlBusy = false;
    this.ctrlState = CTRL_ERROR;
    this.ctrlMessage = '连接超时（15 秒），请检查网络后重试';
    this.scheduleRetry(true);
  }

  /** 主控：立即连接 / 立即重试（单飞防连点 + 15 秒超时兜底 + 失败退避）。 */
  private async attemptConnect(): Promise<void> {
    if (this.ctrlBusy) {
      return;
    }
    if (!this.paired) {
      this.ctrlState = CTRL_ERROR;
      this.ctrlMessage = '尚未绑定设备，请先点击右上角扫码完成绑定';
      return;
    }
    this.ctrlBusy = true;
    this.ctrlState = CTRL_CONNECTING;
    this.ctrlMessage = '';
    this.stepError = '';
    this.clearRetryCountdown();
    this.armConnectTimeout();
    try {
      await this.startTunnel();
    } finally {
      this.ctrlBusy = false;
    }
    this.refreshCtrlState();
    if (this.ctrlState === CTRL_CONNECTING && this.connectTimeoutTimer < 0) {
      // 超时先于 startTunnel 返回：仍处于连接中 → 重新武装 15 秒兜底，绝不悬死
      this.armConnectTimeout();
    }
    if (this.ctrlState === CTRL_ERROR) {
      this.clearConnectTimeout();
      this.scheduleRetry(true);
    }
  }

  /** 武装 15 秒连接超时兜底（仅 connecting 态有效）。 */
  private armConnectTimeout(): void {
    this.clearConnectTimeout();
    this.connectTimeoutTimer = setTimeout(() => {
      this.connectTimeoutTimer = -1;
      this.onConnectTimeout();
    }, CONNECT_TIMEOUT_MS);
  }

  /** 主控：断开连接（确认后干净释放连接并复位状态机）。 */
  private onCtrlDisconnect(): void {
    if (this.busy || this.ctrlBusy) {
      return;
    }
    AlertDialog.show({
      title: '断开连接',
      message: '将断开隧道与服务端的连接，确认断开吗？',
      autoCancel: true,
      alignment: DialogAlignment.Center,
      primaryButton: {
        value: '取消',
        fontColor: Color2.labelSecondary,
        action: () => {},
      },
      secondaryButton: {
        value: '确认断开',
        fontColor: Color2.danger,
        action: () => {
          this.disconnectClean();
        },
      },
    });
  }

  private async disconnectClean(): Promise<void> {
    this.clearCtrlTimers();
    this.backoffIndex = 0;
    this.ctrlMessage = '';
    await this.stopTunnel();
    this.ctrlState = CTRL_IDLE;
    this.refreshTick += 1;
  }

  private ctrlHeadline(): string {
    if (this.ctrlState === CTRL_CONNECTED) {
      return '已连接';
    }
    if (this.ctrlState === CTRL_CONNECTING) {
      return '连接中…';
    }
    if (this.ctrlState === CTRL_ERROR) {
      return '连接异常';
    }
    return this.paired ? '未连接' : '未绑定设备';
  }

  private ctrlSubText(): string {
    if (this.ctrlState === CTRL_CONNECTED) {
      return this.durationSec > 0
        ? ('隧道在线 · 已连接 ' + this.sessionDurationText()) : '隧道在线';
    }
    if (this.ctrlState === CTRL_CONNECTING) {
      return '正在建立隧道连接，最长等待 15 秒…';
    }
    if (this.ctrlState === CTRL_ERROR) {
      const base: string = this.ctrlMessage.length > 0 ? this.ctrlMessage : '连接失败';
      return this.ctrlRetryIn > 0 ? (base + ' · ' + this.ctrlRetryIn + ' 秒后自动重试') : base;
    }
    return this.paired ? '点击下方按钮建立隧道连接' : '请先点击右上角扫码图标完成设备绑定';
  }

  /* ---------------------------------------------------------------- Gate 13D：CF 监控 */

  private stopCf(): void {
    if (this.cfTimer >= 0) {
      clearInterval(this.cfTimer);
      this.cfTimer = -1;
    }
  }

  /** 仅在前台 / 连接页运行：30 秒拉一次 CF 监控（服务端 30 秒缓存，不制造请求风暴）。 */
  private startCf(): void {
    this.stopCf();
    this.cfTimer = setInterval(() => {
      this.refreshCf();
    }, 30000);
    this.refreshCf();
  }

  private async refreshCf(): Promise<void> {
    if (this.cfLoading) {
      return;
    }
    let token: string | null = null;
    try {
      token = await Credential.token();
    } catch (error) {
      token = null;
    }
    if (token === null || token.length === 0) {
      this.cfLoaded = true;
      this.cfEnabled = false;
      return;
    }
    this.api.setToken(token);
    this.cfLoading = true;
    try {
      const payload: CfPayload = await this.api.cfMonitor(this.cfHours);
      this.cfEnabled = payload.enabled === true;
      this.cfStale = payload.stale === true;
      if (this.cfEnabled) {
        const snap: CfSnapshot | null = payload.snapshot !== undefined ? payload.snapshot : null;
        if (snap !== null && snap !== undefined) {
          this.cfSnap = snap;
        }
        this.cfSamples = cfSamplesOf(payload.history);
        this.cfHasPing = this.hasPingSeries(this.cfSamples);
        this.cfLoaded = true;
        this.drawLoadChart();
        this.drawPingChart();
      } else {
        this.cfSamples = [];
        this.cfHasPing = false;
        this.cfLoaded = true;
      }
    } catch (error) {
      const text: string = (error as Error).message;
      this.cfLoaded = true;
      // 维护 / 封禁由 Index 门禁卡片统一接管；其余失败保留「未启用/降级」文案
      if (ApiGuard.isGate(text)) {
        this.cfEnabled = false;
      }
    }
    this.cfLoading = false;
  }

  private hasPingSeries(list: CfSample[]): boolean {
    for (let i = 0; i < list.length; i++) {
      const s: CfSample = list[i];
      if (s.ct >= 0 || s.cu >= 0 || s.cm >= 0 || s.bd >= 0) {
        return true;
      }
    }
    return false;
  }

  private selectCfHours(value: string): void {
    if (this.cfHours === value) {
      return;
    }
    this.cfHours = value;
    this.cfLoadActive = -1;
    this.cfPingActive = -1;
    this.refreshCf();
  }

  /** 当前负载/四网主值（供 5 卡片展示）。 */
  private loadSnapValue(index: number): number {
    const load: number[] = this.cfSnap.load === undefined ? [] : this.cfSnap.load;
    if (index >= load.length) {
      return -1;
    }
    return cfValue(load[index]);
  }

  /** 单个运营商当前延迟：优先快照 ping（数值型），否则回退到历史序列最近一个有效采样。 */
  private cfPingCurrent(which: number): number {
    const ping = this.cfSnap.ping;
    if (ping !== undefined && ping !== null) {
      let raw: number = -1;
      if (which === 0) { raw = ping.ct; }
      else if (which === 1) { raw = ping.cu; }
      else if (which === 2) { raw = ping.cm; }
      else { raw = ping.bd; }
      const fromSnap: number = cfValue(raw);
      if (fromSnap >= 0) {
        return fromSnap;
      }
    }
    for (let i = this.cfSamples.length - 1; i >= 0; i--) {
      const fromHist: number = this.sampleValue(this.cfSamples[i], which);
      if (fromHist >= 0) {
        return fromHist;
      }
    }
    return -1;
  }

  /** Gate 14I：节点网络卡片主值（与 Web 端 100% 一致：↓ X KB/s ↑ Y KB/s）。 */
  private cfNetRateText(): string {
    if (!this.cfEnabled) {
      return '--';
    }
    const inSpeed: number = this.cfSnap.net_in_speed === undefined
      || this.cfSnap.net_in_speed === null ? 0 : Number(this.cfSnap.net_in_speed);
    const outSpeed: number = this.cfSnap.net_out_speed === undefined
      || this.cfSnap.net_out_speed === null ? 0 : Number(this.cfSnap.net_out_speed);
    return '↓ ' + this.speedText(inSpeed) + ' ↑ ' + this.speedText(outSpeed);
  }

  /** Gate 14I：节点网络卡片副值（累计流量：↓ X GB · ↑ Y GB）。 */
  private cfNetTrafficText(): string {
    if (!this.cfEnabled) {
      return '未启用 CF 监控';
    }
    const rx: number = this.cfSnap.net_rx === undefined || this.cfSnap.net_rx === null
      ? 0 : Number(this.cfSnap.net_rx);
    const tx: number = this.cfSnap.net_tx === undefined || this.cfSnap.net_tx === null
      ? 0 : Number(this.cfSnap.net_tx);
    return '累计 ↓ ' + this.bytesText(rx) + ' · ↑ ' + this.bytesText(tx);
  }

  /** 速率格式化（语义同 Web cf-monitor.js fmtRate）。 */
  private speedText(bytesPerSec: number): string {
    const value: number = Math.max(0, bytesPerSec);
    if (value < 1024) {
      return value.toFixed(1) + ' B/s';
    }
    if (value < 1024 * 1024) {
      return (value / 1024).toFixed(1) + ' KB/s';
    }
    return (value / 1024 / 1024).toFixed(2) + ' MB/s';
  }

  private cfLoadText1(): string {
    const v: number = this.loadSnapValue(0);
    return v < 0 ? '--' : v.toFixed(2);
  }

  private cfLoadText5(): string {
    const v: number = this.loadSnapValue(1);
    return v < 0 ? '--' : v.toFixed(2);
  }

  private cfLoadText15(): string {
    const v: number = this.loadSnapValue(2);
    return v < 0 ? '--' : v.toFixed(2);
  }

  /** 负载曲线配色（浅深双主题，语义同 Web --cf-load1/5/15）。 */
  private loadColor(which: number): string {
    const light: boolean = this.themeKey === 'daylight';
    if (which === 0) {
      return light ? '#0D9488' : '#2DD4BF';
    }
    if (which === 1) {
      return light ? '#DB2777' : '#F472B6';
    }
    return light ? '#7C3AED' : '#A78BFA';
  }

  /** 四网测速配色（语义同 Web --cf-ct/cu/cm/bd）。 */
  private pingColor(which: number): string {
    const light: boolean = this.themeKey === 'daylight';
    if (which === 0) {
      return light ? '#E11D48' : '#FB7185';
    }
    if (which === 1) {
      return light ? '#B45309' : '#FBBF24';
    }
    if (which === 2) {
      return light ? '#0284C7' : '#38BDF8';
    }
    return light ? '#7C3AED' : '#A78BFA';
  }

  private sampleValue(s: CfSample, which: number): number {
    if (which === 0) {
      return s.ct;
    }
    if (which === 1) {
      return s.cu;
    }
    if (which === 2) {
      return s.cm;
    }
    return s.bd;
  }

  private loadSeriesValue(s: CfSample, which: number): number {
    if (which === 0) {
      return s.l1;
    }
    if (which === 1) {
      return s.l5;
    }
    return s.l15;
  }

  private drawGrid(ctx: CanvasRenderingContext2D, w: number, h: number): void {
    ctx.strokeStyle = Color2.gridLine;
    ctx.lineWidth = 1;
    for (let i = 1; i <= 3; i++) {
      const y: number = h * i / 4;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
  }

  /** 绘制一条平滑折线（无效点 <0 断线跳过）。 */
  private drawTrend(ctx: CanvasRenderingContext2D, list: CfSample[], which: number,
    useLoad: boolean, max: number, color: string, w: number, h: number): void {
    const n: number = list.length;
    if (n < 2 || max <= 0) {
      return;
    }
    const padX: number = 4;
    const padT: number = 8;
    const padB: number = 8;
    const plotW: number = Math.max(1, w - padX * 2);
    const plotH: number = Math.max(1, h - padT - padB);
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    let started: boolean = false;
    let px: number = 0;
    let py: number = 0;
    for (let i = 0; i < n; i++) {
      const raw: number = useLoad ? this.loadSeriesValue(list[i], which)
        : this.sampleValue(list[i], which);
      if (raw < 0) {
        started = false;
        continue;
      }
      const x: number = padX + plotW * (i / (n - 1));
      const y: number = h - padB - (Math.min(raw, max) / max) * plotH;
      if (!started) {
        ctx.beginPath();
        ctx.moveTo(x, y);
        started = true;
      } else {
        const mx: number = (px + x) / 2;
        ctx.quadraticCurveTo(px, py, mx, (py + y) / 2);
        ctx.lineTo(x, y);
      }
      px = x;
      py = y;
    }
    if (started) {
      ctx.stroke();
    }
  }

  private drawLoadChart(): void {
    if (!this.canvasReady) {
      return;
    }
    const ctx: CanvasRenderingContext2D = this.chartCtx;
    const w: number = ctx.width;
    const h: number = ctx.height;
    if (w <= 0 || h <= 0) {
      return;
    }
    ctx.clearRect(0, 0, w, h);
    if (!this.cfEnabled || this.cfSamples.length < 2) {
      return;
    }
    this.drawGrid(ctx, w, h);
    let max: number = 1;
    for (let i = 0; i < this.cfSamples.length; i++) {
      const s: CfSample = this.cfSamples[i];
      const vals: number[] = [s.l1, s.l5, s.l15];
      for (let k = 0; k < vals.length; k++) {
        if (vals[k] > max) {
          max = vals[k];
        }
      }
    }
    max = max * 1.15;
    for (let k = 0; k < 3; k++) {
      this.drawTrend(ctx, this.cfSamples, k, true, max, this.loadColor(k), w, h);
    }
  }

  private drawPingChart(): void {
    if (!this.pingReady) {
      return;
    }
    const ctx: CanvasRenderingContext2D = this.pingCtx;
    const w: number = ctx.width;
    const h: number = ctx.height;
    if (w <= 0 || h <= 0) {
      return;
    }
    ctx.clearRect(0, 0, w, h);
    if (!this.cfEnabled || this.cfSamples.length < 2 || !this.cfHasPing) {
      return;
    }
    this.drawGrid(ctx, w, h);
    let max: number = 50;
    for (let i = 0; i < this.cfSamples.length; i++) {
      for (let k = 0; k < 4; k++) {
        const v: number = this.sampleValue(this.cfSamples[i], k);
        if (v > max) {
          max = v;
        }
      }
    }
    max = max * 1.15;
    for (let k = 0; k < 4; k++) {
      this.drawTrend(ctx, this.cfSamples, k, false, max, this.pingColor(k), w, h);
    }
  }

  /** 触摸/点击图表：换算最近采样点并展示浮层（无效点不切换）。 */
  private pickIndex(x: number, totalWidth: number): number {
    const n: number = this.cfSamples.length;
    if (n < 2 || totalWidth <= 0) {
      return -1;
    }
    const ratio: number = Math.max(0, Math.min(1, (x - 4) / Math.max(1, totalWidth - 8)));
    return Math.round(ratio * (n - 1));
  }

  private onLoadTouch(event: TouchEvent): void {
    if (!this.cfEnabled || this.cfSamples.length < 2) {
      return;
    }
    const touches: TouchObject[] = event.touches.length > 0 ? event.touches : event.changedTouches;
    if (touches.length === 0) {
      return;
    }
    const x: number = touches[0].x;
    this.cfLoadActive = this.pickIndex(x, this.chartCtx.width);
  }

  private onPingTouch(event: TouchEvent): void {
    if (!this.cfEnabled || this.cfSamples.length < 2) {
      return;
    }
    const touches: TouchObject[] = event.touches.length > 0 ? event.touches : event.changedTouches;
    if (touches.length === 0) {
      return;
    }
    const x: number = touches[0].x;
    this.cfPingActive = this.pickIndex(x, this.pingCtx.width);
  }

  private activeSample(index: number): CfSample | null {
    if (index < 0 || index >= this.cfSamples.length) {
      return null;
    }
    return this.cfSamples[index];
  }

  private loadTipTime(): string {
    const sm: CfSample | null = this.activeSample(this.cfLoadActive);
    return sm === null ? '' : this.sampleTimeText(sm.ts);
  }

  private loadTipBody(): string {
    const sm: CfSample | null = this.activeSample(this.cfLoadActive);
    return sm === null ? '' : this.loadTipText(sm);
  }

  private pingTipTime(): string {
    const sm: CfSample | null = this.activeSample(this.cfPingActive);
    return sm === null ? '' : this.sampleTimeText(sm.ts);
  }

  private pingTipBody(): string {
    const sm: CfSample | null = this.activeSample(this.cfPingActive);
    return sm === null ? '' : this.pingTipText(sm);
  }

  private sampleTimeText(ts: number): string {
    if (ts <= 0) {
      return '--';
    }
    const d: Date = new Date(ts * 1000);
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }

  private loadTipText(s: CfSample): string {
    const f = (v: number): string => v < 0 ? '--' : v.toFixed(2);
    return '1分 ' + f(s.l1) + ' · 5分 ' + f(s.l5) + ' · 15分 ' + f(s.l15);
  }

  private pingTipText(s: CfSample): string {
    const f = (v: number): string => v < 0 ? '--' : Math.round(v).toString() + ' ms';
    return '电信 ' + f(s.ct) + ' · 联通 ' + f(s.cu) + ' · 移动 ' + f(s.cm) + ' · BGP ' + f(s.bd);
  }

  /** Gate 10D：顶部任务状态条每秒刷新（与 Web task-countdown.js 同口径）。 */
  private startCountdown(): void {
    // Gate 24：仅在有任务条且存在 wake_at 倒计时时运行 1s ticker（空闲 0 定时器）
    const need: boolean = this.taskStripBase.length > 0 && this.metrics.wake_at > 0;
    if (need && AppLifecycle.isForeground()) {
      if (this.countdownTimer < 0) {
        this.countdownTimer = setInterval(() => {
          this.paintTaskStrip();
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

  /** 顶部任务状态条：resume_waiting 优先，其次 current_action；wake_at 驱动倒计时。 */
  private updateTaskStrip(): void {
    const m: Metrics = this.metrics;
    if (m.resume_waiting) {
      this.taskStripBase = '等待隧道恢复后自动续种…';
      this.taskStripWarn = true;
    } else {
      const action: string = m.current_action.length > 0 ? m.current_action : '空闲';
      this.taskStripWarn = false;
      this.taskStripBase = action === '空闲' ? '' : action;
    }
    this.startCountdown();
    this.paintTaskStrip();
  }

  private paintTaskStrip(): void {
    if (this.taskStripBase.length === 0) {
      this.taskStripText = '';
      return;
    }
    this.taskStripText = formatTaskCountdown(this.taskStripBase, this.metrics.wake_at);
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

  /** 监测采样：只在「前台 + 连接页」运行；Gate 24 降频至 2s，切后台 / 切 Tab 立即停止。 */
  private startMonitor(): void {
    this.stopMonitor();
    this.monTimer = setInterval(() => {
      this.sample();
    }, 2000);
  }

  private stopMonitor(): void {
    if (this.monTimer >= 0) {
      clearInterval(this.monTimer);
      this.monTimer = -1;
    }
    this.lastSampleAt = 0;
  }

  /** 每秒一次：从 Go 隧道中继读真实字节计数与开启时长（纯本地，无网络请求）。 */
  private sample(): void {
    let running: boolean = false;
    let since: number = 0;
    let down: number = 0;
    try {
      const snap: TunnelSnapshot = TunnelBridge.status();
      running = snap.phase === TunnelPhase.RUNNING && snap.since > 0;
      since = snap.since;
      down = snap.downBytes;
    } catch (error) {
      running = false;
    }
    if (running) {
      this.connectedSince = since;
      this.downTotal = down;
    } else {
      this.connectedSince = 0;
      this.downTotal = 0;
    }
    const now: number = Date.now();
    this.lastSampleAt = now;
    this.durationSec = this.connectedSince > 0
      ? Math.max(0, Math.floor(now / 1000) - this.connectedSince) : 0;
    this.recomputeTotals();
    if (running) {
      // Gate 24：仅隧道运行中才重绘趋势图（空闲不再空转 Canvas 重绘）
      this.drawChart();
    }
  }

  /** 累计值 = 服务端已持久化的值 + 本次尚未上报的增量（避免重复累加）。 */
  private recomputeTotals(): void {
    const pendingDown: number = Math.max(0, this.downTotal - this.reportedDown);
    const pendingSec: number = Math.max(0, this.durationSec - this.reportedOnlineSec);
    this.totalDownBytes = Math.max(0, this.metrics.total_down_bytes) + pendingDown;
    this.totalOnlineSec = Math.max(0, this.metrics.total_online_seconds) + pendingSec;
  }

  /** 按增量上报心跳，并附带本机版本（首次必然上报一次版本，供服务端判断可升级）。 */
  private async reportDelta(): Promise<void> {
    if (!this.paired) {
      return;
    }
    const deltaDown: number = Math.max(0, this.downTotal - this.reportedDown);
    const deltaSec: number = Math.max(0, this.durationSec - this.reportedOnlineSec);
    const firstVersion: boolean = this.versionReported === false && this.appVersionCode > 0;
    // 即使没有增量也要周期性上报心跳（带 RTT），否则 Uptime Kuma 延迟条没有采样点
    if (deltaDown <= 0 && deltaSec <= 0 && !firstVersion) {
      return;
    }
    // 测量一次真实往返延迟：本机 → 服务端 link/status
    const rtt: number = await this.api.pingRtt();
    if (rtt >= 0) {
      this.lastPingRtt = rtt;
    }
    try {
      await this.api.linkPing(deltaSec, deltaDown, this.appVersionCode,
        this.appVersionName, rtt >= 0 ? rtt : 0);
      this.reportedDown += deltaDown;
      this.reportedOnlineSec += deltaSec;
      if (firstVersion) {
        this.versionReported = true;
      }
      this.recomputeTotals();
    } catch (error) {
      // 上报失败不推进基线，下次轮询会一并补报
    }
  }

  /** Gate 16C：实时读取本机 bundleManager versionCode，升级横幅仅在服务端版本高于本机时显示。 */
  private currentLocalVersionCode(): number {
    try {
      const info = bundleManager.getBundleInfoForSelfSync(
        bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT);
      this.appVersionCode = info.versionCode;
      this.appVersionName = info.versionName;
    } catch (error) {
      // 读取失败保持上次值
    }
    return this.appVersionCode;
  }

  /** Gate 16C：升级重启进入新版瞬间 currentVersionCode >= latestVersionCode → 横幅 0ms 隐藏。 */
  private upgradeBannerVisible(): boolean {
    const latest = this.metrics.latest_release;
    if (!this.metrics.has_update || !latest.available) {
      return false;
    }
    const current: number = this.currentLocalVersionCode();
    return Number(latest.version_code) > Number(current);
  }

  /** Gate 17A：服务端正在传输 / 校验 / 安装（用于按钮禁用与横幅实时进度）。 */
  private upgradeRunning(): boolean {
    const st: string = this.metrics.upgrade.status;
    return st === 'pushing' || st === 'verifying' || st === 'installing';
  }

  /** Gate 17A：升级横幅副标题（实时同步服务端阶段，失败时展示可读原因）。 */
  private upgradeBannerText(): string {
    if (this.upgrading) {
      return '正在提交升级请求…';
    }
    const up = this.metrics.upgrade;
    if (up.status === 'pushing') {
      return '正在传输安装包…';
    }
    if (up.status === 'verifying') {
      return '校验安装包…';
    }
    if (up.status === 'installing') {
      return '正在安装并重启…';
    }
    if (up.status === 'failed') {
      const msg: string = up.message.length > 0 ? up.message : '请稍后重试';
      return '升级失败：' + (msg.length > 26 ? msg.substring(0, 26) + '…' : msg);
    }
    if (up.status === 'done') {
      return '已安装并重新连接';
    }
    return '点击查看并确认升级到最新客户端';
  }

  private upgradeActionText(): string {
    if (this.upgrading) {
      return '提交中…';
    }
    if (this.upgradeRunning()) {
      return this.metrics.upgrade.status === 'installing' ? '安装中…' : '推送中…';
    }
    return '升级';
  }

  /** Gate 17A：升级执行期间 1.5 秒轮询服务端阶段，直到完成 / 失败 / 超时。 */
  private startUpgradeWatch(): void {
    this.stopUpgradeWatch();
    let ticks: number = 0;
    this.upgradeWatch = setInterval(() => {
      ticks += 1;
      this.refreshMetrics().then(() => {
        this.upgradeStage = this.upgradeBannerText();
        this.refreshTick += 1;
      }).catch(() => {});
      if (ticks > 80 || (!this.upgrading && !this.upgradeRunning())) {
        this.stopUpgradeWatch();
      }
    }, 1500);
  }

  private stopUpgradeWatch(): void {
    if (this.upgradeWatch >= 0) {
      clearInterval(this.upgradeWatch);
      this.upgradeWatch = -1;
    }
  }

  /** 点击提醒条：立即进入提交中 Loading（防连点），弹确认框后调用服务端推送升级。 */
  private confirmUpgrade(): void {
    if (this.upgrading || this.upgradeRunning()) {
      return;
    }
    // Gate 16C：点击即进入提交中 Loading 状态，绝不「点了没反应」或重复连点
    this.upgrading = true;
    const latest = this.metrics.latest_release;
    const target = latest.version_name.length > 0
      ? ('v' + latest.version_name + '（' + latest.version_code + '）') : '最新版本';
    AlertDialog.show({
      title: '安装新版本',
      message: '服务端将把 ' + target + ' 推送到本机并安装，期间隧道会短暂断开约 10～30 秒后自动重连。确认升级吗？',
      autoCancel: false,
      alignment: DialogAlignment.Center,
      primaryButton: {
        value: '稍后',
        fontColor: Color2.labelSecondary,
        action: () => {
          this.upgrading = false;
        },
      },
      secondaryButton: {
        value: '确认升级',
        fontColor: Color2.accent,
        action: () => {
          this.triggerUpgrade();
        },
      },
    });
  }

  private async triggerUpgrade(): Promise<void> {
    this.upgrading = true;
    try {
      const resp = await this.api.pushUpgrade();
      if (resp.ok) {
        promptAction.showToast({ message: '正在后台推送安装，请稍候…',
          duration: 1800, bottom: '18vp' });
        this.upgradeStage = '正在传输安装包…';
        this.startUpgradeWatch();
      } else {
        promptAction.showToast({ message: resp.msg.length > 0 ? resp.msg : '推送失败，请稍后重试',
          duration: 2000, bottom: '18vp' });
      }
      await this.refreshMetrics();
      this.refreshTick += 1;
    } catch (error) {
      const text: string = Redactor.clean((error as Error).message);
      promptAction.showToast({ message: '升级请求失败：' + text.slice(0, 80),
        duration: 2000, bottom: '18vp' });
      await this.refreshMetrics();
    }
    this.upgrading = false;
  }

  /** 兼容旧调用点（采样 / 指标刷新）：统一重绘负载与四网趋势图。 */
  private drawChart(): void {
    this.drawLoadChart();
    this.drawPingChart();
  }

  /**
   * Gate 24：消费 Index 共享轮询写入 AppState 的 metrics 快照（不再重复请求 /metrics）。
   * 仅在共享快照尚未就绪时兜底拉取一次。
   */
  private applySharedMetrics(): void {
    const shared: Metrics | null = AppState.latestMetrics();
    if (shared === null) {
      this.refreshMetrics().catch((error: Object) => { /* 兜底失败静默 */ });
      return;
    }
    this.metrics = shared;
    if (shared.tunnel_online) {
      this.runtime.serverOnline = true;
    }
    this.applyServerMetrics(shared);
    this.updateTaskStrip();
  }

  private async tick(): Promise<void> {
    try {
      this.runtime.syncFromNative(TunnelBridge.status().phase);
      this.phase = this.runtime.localPhase;
      await this.refreshServer();
      this.applySharedMetrics();
      // 仅前台轮询时按增量上报在线秒数与下行字节（切后台 stopPolling 即停止）
      await this.reportDelta();
      this.refreshCtrlState();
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
      const text: string = (error as Error).message;
      if (ApiGuard.isGate(text)) {
        this.onGateHit();
      }
      // 其余轮询失败不改 UI，等下一轮
    }
  }

  /** 读取本机真实安装包版本（versionCode / versionName）。 */
  private readAppVersion(): void {
    try {
      const info = bundleManager.getBundleInfoForSelfSync(
        bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT);
      this.appVersionCode = info.versionCode;
      this.appVersionName = info.versionName;
    } catch (error) {
      // 读取失败保持 0，服务端会显示「旧版客户端」
    }
  }

  private async bootstrap(): Promise<void> {
    try {
      this.readAppVersion();
      await SettingsStore.init(this.ctx());
      // 先用全局态渲染，避免首帧闪"未绑定"
      this.applyRuntime();
      this.paired = await Credential.paired();
      const token: string | null = await Credential.token();
      if (token !== null) {
        this.api.setToken(token);
      }
      // Gate 10H：已绑定但本地隧道参数缺失/不完整 → 自动向服务端自愈拉取，
      // 仍失败则恢复扫码图标与「刷新配置 / 重新扫码」入口，绝不死锁。
      this.tunnelReady = await Credential.hasValidTunnel();
      if (this.paired && !this.tunnelReady) {
        this.tunnelReady = await TunnelWatchdog.healTunnelParams();
      }
      this.runtime.bound = this.paired;
      this.onBoundChange(this.paired);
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
    this.refreshCtrlState();
    this.refreshTick += 1;
  }

  /** 拉取顶部看板数据；失败保持上次值，不打断用户。 */
  private async refreshMetrics(): Promise<void> {
    try {
      const m: Metrics = await this.api.metrics();
      this.metrics = m;
      // Gate 12B：写入 App 级共享状态（FarmTab 等页面直接绑定，切页不再复位闪跳）
      AppState.publishMetrics(m);
      // 在线/活动任务/当前操作全部来自服务端同一真相源
      if (m.tunnel_online) {
        this.runtime.serverOnline = true;
      }
      this.applyServerMetrics(m);
      this.updateTaskStrip();
    } catch (error) {
      // Gate 13D：系统维护 / 账号封禁 → 停止本页轮询，交由 Index 门禁卡片统一展示
      const text: string = (error as Error).message;
      if (ApiGuard.isGate(text)) {
        this.onGateHit();
        return;
      }
      // Gate 7B/10D：被其他设备顶号、设备被解绑或切通道 → 熔断看门狗并提示
      this.handleKickedOut(error);
    }
  }

  /** Gate 13D：命中维护 / 封禁门禁 —— 停掉本页全部定时器，避免异常重连与请求风暴。 */
  private onGateHit(): void {
    this.stopPolling();
    this.stopMonitor();
    this.stopCountdown();
    this.stopCf();
    this.refreshTick += 1;
  }

  /**
   * Gate 10D：凭证失效统一入口（401 / TOKEN_REVOKED / KICKED_OUT）。
   * 停轮询后交由 TunnelWatchdog 熔断（停隧道与保活、desired_tunnel_on=false、清凭据），
   * 弹窗由 Index 的 onAuthRevoked 统一展示，避免重复提示。
   */
  private handleKickedOut(error: Object): void {
    const text: string = (error as Error).message;
    // Gate 8C 热修（0.2.5）：重绑前发出的过期在途请求（世代/token 已变）静默丢弃，
    // 绝不清空刚保存的新凭证、绝不弹窗自踢。
    if (text.indexOf('STALE_AUTH') >= 0) {
      return;
    }
    const code: string = TunnelWatchdog.authRevokeCode(text);
    if (code.length === 0) {
      return;
    }
    if (this.kickedNotified) {
      return;
    }
    this.kickedNotified = true;
    this.stopPolling();
    this.stopCountdown();
    TunnelWatchdog.onDetectedRevoke(code);
    this.runtime.bound = false;
    this.runtime.localPhase = TunnelPhase.STOPPED;
    this.runtime.serverOnline = false;
    this.applyRuntime();
    this.paired = false;
    this.phase = TunnelPhase.STOPPED;
    this.serverOnline = false;
    this.detail = TunnelWatchdog.revokeMessage(code);
    this.onBoundChange(false);
  }

  /** 把服务端 CPU/内存实时值与历史序列投影到图表（历史来自 server_metrics_history）。 */
  private applyServerMetrics(m: Metrics): void {
    this.serverCpuPct = m.server_cpu_pct;
    this.serverMemUsedMb = m.server_mem_used_mb;
    this.serverMemTotalMb = m.server_mem_total_mb;
    const history: ServerMetricPoint[] = m.server_metrics_history || [];
    const cpu: number[] = [];
    const start: number = history.length > 60 ? history.length - 60 : 0;
    for (let i = start; i < history.length; i++) {
      cpu.push(history[i].cpu_pct);
    }
    if (cpu.length > 0) {
      this.cpuHist = cpu;
    }
    this.recomputeTotals();
    this.drawChart();
  }

  private async refreshServer(): Promise<void> {
    if (!this.paired) {
      this.serverOnline = false;
      return;
    }
    try {
      // Gate 16C：请求前后校验鉴权世代 —— 响应返回时若已发生重绑（世代变化），
      // 旧的 channel / online 结果一律丢弃，绝不误判「网页切到通道 B」自踢新绑定。
      const epochBefore: number = Credential.currentAuthEpoch();
      const status = await this.api.linkStatus();
      if (epochBefore !== Credential.currentAuthEpoch()) {
        return;
      }
      // Gate 10D：网页端切到通道 B（frp）→ 立即熔断，避免无限撞墙
      if (status.channel === 'frp') {
        this.handleKickedOut(new Error('TOKEN_REVOKED'));
        return;
      }
      this.runtime.serverOnline = status.online === true;
    } catch (error) {
      const text: string = (error as Error).message;
      if (ApiGuard.isGate(text)) {
        this.onGateHit();
        return;
      }
      if (TunnelWatchdog.authRevokeCode(text).length > 0) {
        this.handleKickedOut(error);
        return;
      }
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
    // Gate 7C：旧版 AssetStore 里的 JSON 可能缺少新字段，先归一化再判空，
    // 避免旧凭据缺字段时在 .length 上抛 undefined。
    let safeTunnel: TunnelParams = TunnelParams.normalize(tunnel);
    if (!Credential.isValidTunnel(safeTunnel)) {
      // Gate 10H：无有效隧道参数时先自愈拉取一次，成功即直接启动
      if (await TunnelWatchdog.healTunnelParams()) {
        tunnel = await Credential.tunnel();
        safeTunnel = TunnelParams.normalize(tunnel);
      }
    }
    if (!Credential.isValidTunnel(safeTunnel)) {
      this.tunnelReady = false;
      this.stepError = '本机没有有效的隧道参数，请刷新配置或重新扫码绑定';
      this.busy = false;
      return;
    }
    this.tunnelReady = true;

    this.phase = TunnelPhase.STARTING;
    const params: TunnelParams = new TunnelParams();
    const host: string = this.hostIp.trim();
    params.server = safeTunnel.server;
    params.server_port = safeTunnel.server_port;
    params.user = safeTunnel.user;
    params.secret = safeTunnel.secret;
    params.token = safeTunnel.token;
    params.tls = safeTunnel.tls;
    params.remote_port = safeTunnel.remote_port;
    params.local_ip = host.length > 0 ? host : '127.0.0.1';
    params.hdc_port = this.localPort();
    params.proxy_metadatas = safeTunnel.proxy_metadatas;
    params.tunnel_token = safeTunnel.tunnel_token;
    params.metadatas = safeTunnel.metadatas;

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

    if (this.keepAliveAudio || this.keepAliveLocation) {
      try {
        const status: KeepAliveStatus = await KeepAlive.apply(
          this.ctx(), this.keepAliveAudio, this.keepAliveLocation);
        this.runtime.keepAlive = status.state;
        const failed: boolean = status.failedModes.length > 0;
        this.runtime.keepAliveDetail = (status.state === KeepAliveState.ACTIVE && !failed)
          ? '' : status.detail;
        this.keepAliveActive = status.state === KeepAliveState.ACTIVE;
        this.keepAliveError = this.runtime.keepAliveDetail;
        if (status.audioActive !== this.keepAliveAudio
          || status.locationActive !== this.keepAliveLocation) {
          this.onKeepAliveState(status.audioActive, status.locationActive);
        }
      } catch (error) {
        const message: string = Redactor.clean((error as Error).message);
        this.runtime.keepAlive = KeepAliveState.FAILED;
        this.runtime.keepAliveDetail = '后台保活失败：' + message;
        this.keepAliveActive = false;
        this.keepAliveError = this.runtime.keepAliveDetail;
        promptAction.showToast({ message: '后台保活失败：' + message, duration: 4000 });
      }
    }

    this.reportedDown = 0;
    this.reportedOnlineSec = 0;
    await this.refreshServer();
    // 隧道进程刚拉起时 frpc 尚未完成握手：服务端 /link/status 仍可能短暂 offline，
    // 这里显式重投影并开启 12 次 × 1.2s 快速追踪，直到服务端确认在线再恢复 10s 节奏。
    this.applyRuntime();
    if (!this.serverOnline && this.phase === TunnelPhase.RUNNING) {
      this.fastRetries = 12;
    }
    // Gate 10D：用户手动开启隧道 → 持久化 desired_tunnel_on=true，交给永生看门狗托管
    await TunnelWatchdog.onManualStart();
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
    // Gate 10D：仅用户手动关闭隧道才把 desired_tunnel_on 置 false
    await TunnelWatchdog.onManualStop();
    this.phase = TunnelPhase.STOPPED;
    this.runtime.localPhase = TunnelPhase.STOPPED;
    this.runtime.serverOnline = false;
    this.runtime.keepAlive = KeepAliveState.OFF;
    this.runtime.keepAliveDetail = '';
    this.serverOnline = false;
    this.keepAliveActive = false;
    this.detail = '隧道已停止';
    // 本次连接计数复位（累计值保留，来自服务端持久化）
    this.connectedSince = 0;
    this.durationSec = 0;
    this.downTotal = 0;
    this.reportedDown = 0;
    this.reportedOnlineSec = 0;
    this.lastSampleAt = 0;
    this.recomputeTotals();
    this.startPolling();
    this.busy = false;
  }

  /** 右上角电源图标：运行中先弹原生确认框；未启动时一键启动。 */
  private onPowerTap(): void {
    if (this.busy) {
      return;
    }
    if (this.phase === TunnelPhase.RUNNING || this.phase === TunnelPhase.STARTING) {
      AlertDialog.show({
        title: '断开隧道',
        message: '将会断开隧道与服务端的连接，确认断开吗？',
        autoCancel: true,
        alignment: DialogAlignment.Center,
        primaryButton: {
          value: '取消',
          fontColor: Color2.labelSecondary,
          action: () => {},
        },
        secondaryButton: {
          value: '确认断开',
          fontColor: Color2.danger,
          action: () => {
            this.stopTunnel();
          },
        },
      });
    } else {
      this.startTunnel();
    }
  }

  /** Gate 10H：手动点击「刷新配置」→ 向服务端拉取明文隧道参数并重启隧道。 */
  private async refreshTunnelConfig(): Promise<void> {
    this.busy = true;
    this.stepError = '';
    const healed: boolean = await TunnelWatchdog.healTunnelParams();
    this.tunnelReady = healed;
    this.busy = false;
    if (!healed) {
      this.stepError = '刷新隧道配置失败，请重新扫码绑定';
      return;
    }
    this.detail = '隧道配置已刷新';
    await this.startTunnel();
  }

  private async bindFromTicket(ticket: string): Promise<void> {
    // Gate 8C 热修（0.2.5）：发起 claim 前先停止旧轮询并推进鉴权世代，
    // 扫码前已发出的 metrics/poll/ping 稍后返回 401 KICKED_OUT 时会被 ApiClient
    // 判定为过期在途请求（STALE_AUTH）静默忽略，不会自踢刚保存的新凭据。
    this.stopPolling();
    this.fastRetries = 0;
    // Gate 16C：扫码绑定前先中止旧 ChatService 连接与旧 token 镜像，防止旧在途请求反杀新绑定
    ChatService.stop();
    this.api.beginRebind();
    this.kickedNotified = false;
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
      this.tunnelReady = Credential.isValidTunnel(result.tunnel);
      this.phase = TunnelPhase.STOPPED;
      this.serverOnline = false;
      this.applyRuntime();
      this.onBoundChange(true);
      this.detail = '绑定成功';
      await this.refreshMetrics();
      await this.startTunnel();
      // startTunnel 内部已写全局态；这里再投影一次并强制刷新，确保三栏与主卡片一致
      this.applyRuntime();
      await this.refreshMetrics();
      this.refreshTick += 1;
      // Gate 16C：新绑定已落盘并启动隧道后用新凭证恢复聊天连接（内部自带指数退避重连）
      ChatService.start().catch((error: Object) => {
        // 聊天重连失败不影响隧道与绑定态
      });
      // Gate 16C：绑定成功立即通知种植页拉取服务端最新种植参数（换绑不丢循环作物/开关）
      AppStorage.setOrCreate('sfa_farm_sync_ts', Date.now());
    } catch (error) {
      this.detail = '绑定失败：' + Redactor.clean((error as Error).message);
      if (this.paired) {
        // claim 失败时旧凭据仍有效：从加密存储恢复内存 token 后恢复轮询
        const token: string | null = await Credential.token();
        if (token !== null) {
          this.api.setToken(token);
        }
        this.startPolling();
        ChatService.start().catch((error2: Object) => {
          // 旧聊天连接恢复失败不阻断
        });
      }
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

  /** Gate 12B：三态主题图标 —— 浅色太阳 / 深色月亮 / 自动日夜图标（与 Web 顶栏一致）。 */
  private themeGlyphKind(): string {
    if (this.themePref === 'auto') {
      return 'auto';
    }
    return this.themeKey === 'daylight' ? 'sun' : 'moon';
  }

  /** Gate 12B：三态主题按钮无障碍提示（悬停/读屏可读出当前态与下一态）。 */
  private themeGlyphTip(): string {
    if (this.themePref === 'daylight') {
      return '当前鸿蒙晴昼，点击切换到星穹温室';
    }
    if (this.themePref === 'orbital') {
      return '当前星穹温室，点击切换到自动切换';
    }
    return '当前自动切换（随日夜自适应），点击切换到鸿蒙晴昼';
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

  /** 业务运行状态：自动种植开关开启 或 任务正在运行（服务端 business_active）。 */
  private businessOn(): boolean {
    return this.metrics.business_active || this.metrics.farm_enabled || this.metrics.task.running;
  }

  /** Gate 10D：活动任务主数值 active_tasks / max_parallel_tasks（与 Web 1:1）。 */
  private activeTasksText(): string {
    return this.metrics.active_tasks + ' / ' + this.metrics.max_parallel_tasks;
  }

  /** Gate 10D：三色负载联动色（ok 绿 / busy 橙 / congested 红）。 */
  private queueColor(): string {
    const level: string = this.metrics.queueLevel();
    if (level === 'bad') {
      return Color2.danger;
    }
    if (level === 'warn') {
      return Color2.warn;
    }
    return Color2.ok;
  }

  /** Gate 10D：本次会话下行流量（服务端 session_down_bytes，0 显示 0 B）。 */
  private sessionDownText(): string {
    const bytes: number = this.metrics.session_down_bytes > 0 ? this.metrics.session_down_bytes : 0;
    return this.bytesText(bytes);
  }

  /** Gate 15B：内存占用精简格式（≥1 GB 用 GB，否则 MB）。 */
  private memUsedText(): string {
    const mb: number = Math.max(0, this.serverMemUsedMb);
    if (mb >= 1024) {
      return (mb / 1024).toFixed(2) + ' GB';
    }
    return mb.toFixed(0) + ' MB';
  }

  private bytesText(bytes: number): string {
    if (bytes < 1024) {
      return bytes.toFixed(0) + ' B';
    }
    if (bytes < 1024 * 1024) {
      return (bytes / 1024).toFixed(1) + ' KB';
    }
    if (bytes < 1024 * 1024 * 1024) {
      return (bytes / 1024 / 1024).toFixed(2) + ' MB';
    }
    return (bytes / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  }

  private hmsText(total: number): string {
    const safe: number = Math.max(0, Math.floor(total));
    const h: number = Math.floor(safe / 3600);
    const m: number = Math.floor((safe % 3600) / 60);
    const s: number = safe % 60;
    const pad = (n: number): string => n.toString().padStart(2, '0');
    return pad(h) + ':' + pad(m) + ':' + pad(s);
  }

  /** 本次时长：优先用本地隧道开启时长；未启动本地隧道时用服务端 session_online_seconds。 */
  private sessionDurationText(): string {
    const sec: number = this.durationSec > 0 ? this.durationSec : this.metrics.session_online_seconds;
    return this.hmsText(sec);
  }

  private totalDurationText(): string {
    return this.hmsText(this.totalOnlineSec);
  }

  private tunnelRunning(): boolean {
    return this.phase === TunnelPhase.RUNNING || this.phase === TunnelPhase.STARTING;
  }

  build() {
    Column() {
      // 顶栏：不放大标题，右侧扫码 → 设置 → 电源（开机/关机）
      // Gate 10D：已绑定后隐藏扫码图标，防止误触覆盖凭证；未绑定（首次/解绑/吊销）自动重新显示
      Row() {
        Blank()
        Row({ space: Space.x2 }) {
          // Gate 10H：仅「已绑定且本地隧道参数有效」才隐藏扫码图标；无参数时自动恢复扫码入口
          if (!this.paired || !this.tunnelReady) {
            Button({ type: ButtonType.Circle }) {
              AppIcon({ kind: 'scan', iconSize: 19, color: Color2.label })
            }
            .width(36)
            .height(36)
            .backgroundColor(Color2.raised)
            .accessibilityText('扫码绑定')
            .onClick(() => { this.scan(); })
          }

          // Gate 12B：三态主题切换图标（位于设置齿轮左侧）——
          // 浅色态显示太阳、深色态显示月亮、自动态显示自动日夜图标（与 Web 顶栏 100% 一致）
          Button({ type: ButtonType.Circle }) {
            AppIcon({
              kind: this.themeGlyphKind(),
              iconSize: 19,
              color: Color2.label,
            })
          }
          .width(36)
          .height(36)
          .backgroundColor(Color2.raised)
          .accessibilityText(this.themeGlyphTip())
          .onClick(() => { this.onToggleTheme(); })

          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'settings', iconSize: 19, color: Color2.label })
          }
          .width(36)
          .height(36)
          .backgroundColor(Color2.raised)
          .onClick(() => { this.onOpenSettings(); })

          Button({ type: ButtonType.Circle }) {
            AppIcon({
              kind: 'power',
              iconSize: 19,
              color: this.tunnelRunning() ? Color2.danger : Color2.accent,
            })
          }
          .width(36)
          .height(36)
          .backgroundColor(this.tunnelRunning() ? Color2.dangerSoft : Color2.accentSoft)
          .enabled(!this.busy)
          .onClick(() => { this.onPowerTap(); })
        }
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

      Scroll() {
        Column({ space: Space.x3 }) {
          // Gate 24：连接主控四态按钮（未连接 / 连接中 / 已连接 / 异常-重连中）
          Column({ space: Space.x3 }) {
            Row({ space: Space.x2 }) {
              Circle()
                .width(8)
                .height(8)
                .fill(this.ctrlState === CTRL_CONNECTED ? Color2.ok
                  : (this.ctrlState === CTRL_ERROR ? Color2.danger
                    : (this.ctrlState === CTRL_CONNECTING ? Color2.accent : Color2.labelTertiary)))
              Text(this.ctrlHeadline())
                .fontSize(Type.body)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .layoutWeight(1)
            }
            .width('100%')

            Text(this.ctrlSubText())
              .fontSize(Type.micro)
              .fontColor(this.ctrlState === CTRL_ERROR ? Color2.danger : Color2.labelTertiary)
              .width('100%')
              .maxLines(2)
              .textOverflow({ overflow: TextOverflow.Ellipsis })

            if (this.ctrlState === CTRL_IDLE) {
              Button({ type: ButtonType.Capsule }) {
                Text('立即连接')
                  .fontSize(Type.body)
                  .fontWeight(FontWeight.Medium)
                  .fontColor('#FFFFFF')
              }
              .width('100%')
              .height(48)
              .backgroundColor(Color2.accentFill)
              .accessibilityText('立即连接隧道')
              .onClick(() => { this.attemptConnect(); })
            } else if (this.ctrlState === CTRL_CONNECTING) {
              Row({ space: Space.x2 }) {
                LoadingProgress()
                  .width(18)
                  .height(18)
                  .color(Color2.accent)
                Text('连接中…')
                  .fontSize(Type.body)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(Color2.labelSecondary)
              }
              .width('100%')
              .height(48)
              .justifyContent(FlexAlign.Center)
              .borderRadius(Radius.pill)
              .backgroundColor(Color2.raised)
              .enabled(false)
              .accessibilityText('连接中，请稍候')
            } else if (this.ctrlState === CTRL_CONNECTED) {
              Button({ type: ButtonType.Capsule }) {
                Text('断开连接')
                  .fontSize(Type.body)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(Color2.danger)
              }
              .width('100%')
              .height(48)
              .backgroundColor(Color2.dangerSoft)
              .accessibilityText('断开隧道连接')
              .onClick(() => { this.onCtrlDisconnect(); })
            } else {
              Button({ type: ButtonType.Capsule }) {
                Text('立即重试')
                  .fontSize(Type.body)
                  .fontWeight(FontWeight.Medium)
                  .fontColor('#FFFFFF')
              }
              .width('100%')
              .height(48)
              .backgroundColor(Color2.accentFill)
              .accessibilityText('立即重试连接')
              .onClick(() => { this.attemptConnect(); })
            }
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // Gate 10D：顶部任务状态条（与 Web 状态页 task-strip 对齐）
          // resume_waiting 时显示「等待隧道恢复后自动续种…」，wake_at 每秒倒计时刷新
          if (this.taskStripText.length > 0) {
            Row({ space: Space.x2 }) {
              Circle()
                .width(7)
                .height(7)
                .fill(this.taskStripWarn ? Color2.warn : Color2.accent)
              Text(this.taskStripText)
                .fontSize(Type.caption)
                .fontColor(this.taskStripWarn ? Color2.warn : Color2.accent)
                .layoutWeight(1)
                .fontFeature('"tnum" on')
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.field)
            .backgroundColor(this.taskStripWarn ? Color2.dangerSoft : Color2.accentSoft)
            .border({ width: 1, color: Color2.hairline })
          }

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
                  .backgroundColor(Color2.okSoft)
              }
            }
            .width('100%')

            Divider().color(Color2.separator)

            Row() {
              Column({ space: 3 }) {
                Text('绑定状态').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.paired ? '已绑定' : '未绑定')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.paired ? Color2.ok : Color2.danger)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('隧道状态').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.phase === TunnelPhase.RUNNING ? '运行中' : '未启动')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.phase === TunnelPhase.RUNNING ? Color2.ok : Color2.danger)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('服务端').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.serverOnline ? '在线' : '离线')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.serverOnline ? Color2.ok : Color2.danger)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)
            }
            .width('100%')
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 新版本提醒条（Gate 7A / 16C / 17A）：渲染前实时比对 bundleManager versionCode，
          // 升级重启后 0ms 隐藏；升级执行期间实时展示服务端阶段并禁用按钮防连点
          if (this.upgradeBannerVisible()) {
            Row({ space: Space.x2 }) {
              Column({ space: 2 }) {
                Text('发现新版本 v' + this.metrics.latest_release.version_name)
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.label)
                Text(this.upgradeBannerText())
                  .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  .maxLines(2)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)
              if (this.upgrading || this.upgradeRunning()) {
                LoadingProgress()
                  .width(14)
                  .height(14)
                  .color(Color2.accent)
              }
              Text(this.upgradeActionText())
                .fontSize(Type.micro).fontColor(Color2.accent)
                .padding({ left: 10, right: 10, top: 5, bottom: 5 })
                .borderRadius(Radius.badge)
                .backgroundColor(Color2.accentSoft)
                .opacity((this.upgrading || this.upgradeRunning()) ? 0.65 : 1)
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.accentSoft)
            .border({ width: 1, color: Color2.hairline })
            .onClick(() => { if (!this.upgrading && !this.upgradeRunning()) { this.confirmUpgrade(); } })
          }

          // 任务状态三栏卡片（Gate 8C：数值字号与上方「绑定/本地/服务端」三栏完全一致：Type.caption）
          Column({ space: Space.x3 }) {
            Row() {
              Column({ space: 3 }) {
                Text('在线人数').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(String(this.metrics.online_devices))
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.metrics.online_devices > 0 ? Color2.ok : Color2.danger)
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('活动任务').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                // Gate 10D：active_tasks / max_parallel_tasks，颜色随 queue_state 三色联动
                Text(this.activeTasksText())
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.queueColor())
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('业务状态').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.businessOn() ? '运行中' : '已停止')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.businessOn() ? Color2.ok : Color2.danger)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)
            }
            .width('100%')

            // Gate 10D：busy / congested 时展示 queue_label（含排队人数与预计延迟）
            if (this.metrics.queueSubText().length > 0) {
              Text(this.metrics.queueSubText())
                .fontSize(Type.micro)
                .fontColor(this.metrics.queueLevel() === 'bad' ? Color2.danger : Color2.warn)
                .width('100%')
                .fontFeature('"tnum" on')
            }
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 实时监测面板（Gate 13D：同步 Web 端 5 卡片 + 系统负载/四网趋势交互图表）
          Column({ space: Space.x3 }) {
            Row() {
              Text('实时监测').fontSize(Type.caption).fontColor(Color2.labelSecondary)
              Blank()
              Text('本次时长 ' + this.sessionDurationText())
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
                .fontFeature('"tnum" on')
            }
            .width('100%')

            // 图例 + 当前值（保留服务端 CPU 实时值）
            Row({ space: Space.x3 }) {
              Row({ space: Space.x2 }) {
                Rect().width(10).height(3).fill(Color2.accent).radius(2)
                Text('服务端 CPU ' + this.serverCpuPct.toFixed(1) + '%')
                  .fontSize(Type.micro).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
              }
              .alignItems(VerticalAlign.Center)
              if (this.cfEnabled && this.cfStale) {
                Text('缓存数据')
                  .fontSize(Type.micro)
                  .fontColor(Color2.warn)
                  .padding({ left: 6, right: 6, top: 1, bottom: 1 })
                  .borderRadius(Radius.badge)
                  .backgroundColor(Color2.raised)
              }
            }
            .width('100%')

            // 时间窗分段控件（Apple 分段风格；CF 监控启用后出现）
            if (this.cfEnabled) {
              Row({ space: 6 }) {
                ForEach(CF_HOURS, (item: CfHourChip) => {
                  Text(item.label)
                    .fontSize(Type.micro)
                    .fontWeight(this.cfHours === item.value ? FontWeight.Medium : FontWeight.Normal)
                    .fontColor(this.cfHours === item.value ? Color2.accent : Color2.labelSecondary)
                    .padding({ left: 8, right: 8, top: 4, bottom: 4 })
                    .borderRadius(Radius.badge)
                    .backgroundColor(this.cfHours === item.value ? Color2.accentSoft : Color2.raised)
                    .onClick(() => { this.selectCfHours(item.value); })
                }, (item: CfHourChip) => item.value)
              }
              .width('100%')
            }

            if (!this.cfLoaded) {
              // 首次加载前：与最终图表等高的骨架占位（156 + 156），避免旧视图闪烁
              Column({ space: Space.x3 }) {
                Column()
                  .width('100%').height(156)
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.raised)
                Column()
                  .width('100%').height(156)
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.raised)
              }
              .width('100%')
            } else if (!this.cfEnabled) {
              Text('未启用 CF 监控 · 降级展示基础指标（在线时长 / 流量 / CPU）')
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
                .width('100%')
                .padding(Space.x3)
                .borderRadius(Radius.field)
                .backgroundColor(Color2.raised)
            } else {
              // ① 系统负载趋势（1 分 / 5 分 / 15 分）
              Row({ space: Space.x2 }) {
                Text('系统负载趋势').fontSize(Type.micro).fontColor(Color2.labelSecondary)
                Blank()
                Row({ space: 3 }) {
                  Circle().width(6).height(6).fill(this.loadColor(0))
                  Text('1分').fontSize(10).fontColor(Color2.labelTertiary)
                  Circle().width(6).height(6).fill(this.loadColor(1)).margin({ left: 4 })
                  Text('5分').fontSize(10).fontColor(Color2.labelTertiary)
                  Circle().width(6).height(6).fill(this.loadColor(2)).margin({ left: 4 })
                  Text('15分').fontSize(10).fontColor(Color2.labelTertiary)
                }
                .alignItems(VerticalAlign.Center)
              }
              .width('100%')

              Stack({ alignContent: Alignment.TopEnd }) {
                Canvas(this.chartCtx)
                  .width('100%')
                  .height(140)
                  .onReady(() => {
                    this.canvasReady = true;
                    this.drawLoadChart();
                  })
                  .onTouch((event: TouchEvent) => { this.onLoadTouch(event); })
                if (this.cfLoadActive >= 0) {
                  Column({ space: 2 }) {
                    Text(this.loadTipTime())
                      .fontSize(10).fontColor(Color2.labelTertiary)
                      .fontFeature('"tnum" on')
                    Text(this.loadTipBody())
                      .fontSize(10).fontColor(Color2.label)
                      .fontFeature('"tnum" on')
                  }
                  .alignItems(HorizontalAlign.Start)
                  .padding({ left: 8, right: 8, top: 5, bottom: 5 })
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.surface)
                  .border({ width: 1, color: Color2.hairline })
                  .margin({ top: 2, right: 2 })
                }
              }
              .width('100%')
              .height(140)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.raised)
              .clip(true)

              // ② 四网测速趋势（电信 / 联通 / 移动 / BGP）
              Row({ space: Space.x2 }) {
                Text('四网测速（延迟 ms）').fontSize(Type.micro).fontColor(Color2.labelSecondary)
                Blank()
                Row({ space: 3 }) {
                  Circle().width(6).height(6).fill(this.pingColor(0))
                  Text('电信').fontSize(10).fontColor(Color2.labelTertiary)
                  Circle().width(6).height(6).fill(this.pingColor(1)).margin({ left: 4 })
                  Text('联通').fontSize(10).fontColor(Color2.labelTertiary)
                  Circle().width(6).height(6).fill(this.pingColor(2)).margin({ left: 4 })
                  Text('移动').fontSize(10).fontColor(Color2.labelTertiary)
                  Circle().width(6).height(6).fill(this.pingColor(3)).margin({ left: 4 })
                  Text('BGP').fontSize(10).fontColor(Color2.labelTertiary)
                }
                .alignItems(VerticalAlign.Center)
              }
              .width('100%')

              Stack({ alignContent: Alignment.TopEnd }) {
                Canvas(this.pingCtx)
                  .width('100%')
                  .height(140)
                  .onReady(() => {
                    this.pingReady = true;
                    this.drawPingChart();
                  })
                  .onTouch((event: TouchEvent) => { this.onPingTouch(event); })
                if (this.cfPingActive >= 0) {
                  Column({ space: 2 }) {
                    Text(this.pingTipTime())
                      .fontSize(10).fontColor(Color2.labelTertiary)
                      .fontFeature('"tnum" on')
                    Text(this.pingTipBody())
                      .fontSize(10).fontColor(Color2.label)
                      .fontFeature('"tnum" on')
                  }
                  .alignItems(HorizontalAlign.Start)
                  .padding({ left: 8, right: 8, top: 5, bottom: 5 })
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.surface)
                  .border({ width: 1, color: Color2.hairline })
                  .margin({ top: 2, right: 2 })
                }
              }
              .width('100%')
              .height(140)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.raised)
              .clip(true)

              if (!this.cfHasPing && this.cfSamples.length > 0) {
                Text('四网测速未上报 Ping 数据（仅展示系统负载趋势）')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                  .width('100%')
              }
            }

            Divider().color(Color2.separator)

            // Gate 15B：Apple Bento 布局 —— 2×2 等高网格 + 第 3 行通栏宽卡
            // （卡片间距 10vp / 内边距 12vp 14vp / 圆角 14vp / 固定 88vp 等高 / 文本单行省略）
            Row({ space: 10 }) {
              Column({ space: 6 }) {
                Text('在线时长').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text(this.sessionDurationText())
                  .fontSize(20).fontWeight(FontWeight.Medium).fontColor(Color2.label)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text('累计 ' + this.totalDurationText())
                  .fontSize(10).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
              }
              .layoutWeight(1)
              .height(88)
              .alignItems(HorizontalAlign.Start)
              .justifyContent(FlexAlign.SpaceBetween)
              .padding({ left: 14, right: 14, top: 12, bottom: 12 })
              .borderRadius(14)
              .backgroundColor(Color2.raised)
              .border({ width: 1, color: Color2.hairline })

              Column({ space: 6 }) {
                Text('隧道流量').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text(this.sessionDownText())
                  .fontSize(20).fontWeight(FontWeight.Medium).fontColor(Color2.label)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text('累计 ' + this.bytesText(this.totalDownBytes))
                  .fontSize(10).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
              }
              .layoutWeight(1)
              .height(88)
              .alignItems(HorizontalAlign.Start)
              .justifyContent(FlexAlign.SpaceBetween)
              .padding({ left: 14, right: 14, top: 12, bottom: 12 })
              .borderRadius(14)
              .backgroundColor(Color2.raised)
              .border({ width: 1, color: Color2.hairline })
            }
            .width('100%')
            .alignItems(VerticalAlign.Top)

            Row({ space: 10 }) {
              Column({ space: 6 }) {
                Text('CPU 占用').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text(this.serverCpuPct.toFixed(1) + '%')
                  .fontSize(20).fontWeight(FontWeight.Medium).fontColor(Color2.label)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text('内存 ' + this.memUsedText())
                  .fontSize(10).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
              }
              .layoutWeight(1)
              .height(88)
              .alignItems(HorizontalAlign.Start)
              .justifyContent(FlexAlign.SpaceBetween)
              .padding({ left: 14, right: 14, top: 12, bottom: 12 })
              .borderRadius(14)
              .backgroundColor(Color2.raised)
              .border({ width: 1, color: Color2.hairline })

              Column({ space: 6 }) {
                Text('系统负载').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text(this.cfLoadText1())
                  .fontSize(20).fontWeight(FontWeight.Medium).fontColor(Color2.label)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                Text('5分 ' + this.cfLoadText5() + ' · 15分 ' + this.cfLoadText15())
                  .fontSize(10).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
              }
              .layoutWeight(1)
              .height(88)
              .alignItems(HorizontalAlign.Start)
              .justifyContent(FlexAlign.SpaceBetween)
              .padding({ left: 14, right: 14, top: 12, bottom: 12 })
              .borderRadius(14)
              .backgroundColor(Color2.raised)
              .border({ width: 1, color: Color2.hairline })
            }
            .width('100%')
            .alignItems(VerticalAlign.Top)

            // 第 3 行：节点网络通栏宽卡 —— 主值单行舒展展示，绝不折行；累计流量右上对齐
            Column({ space: 6 }) {
              Row() {
                Text('节点网络').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Blank()
                Text(this.cfNetTrafficText())
                  .fontSize(10).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
                  .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
              }
              .width('100%')
              .alignItems(VerticalAlign.Center)

              Text(this.cfNetRateText())
                .fontSize(19).fontWeight(FontWeight.Medium).fontColor(Color2.label)
                .fontFeature('"tnum" on')
                .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis }).clip(true)
                .width('100%')
            }
            .width('100%')
            .height(84)
            .alignItems(HorizontalAlign.Start)
            .justifyContent(FlexAlign.Center)
            .padding({ left: 14, right: 14, top: 12, bottom: 12 })
            .borderRadius(14)
            .backgroundColor(Color2.raised)
            .border({ width: 1, color: Color2.hairline })

          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          if (this.busy) {
            Row({ space: Space.x2 }) {
              LoadingProgress().width(14).height(14).color(Color2.accent)
              Text(this.phase === TunnelPhase.RUNNING ? '正在停止…' : '正在启动…')
                .fontSize(Type.caption).fontColor(Color2.labelSecondary)
            }
            .width('100%')
          } else if (!this.tunnelRunning()) {
            Text(this.paired
              ? '也可点击右上角电源图标快速启停隧道'
              : '点右上角扫码图标完成设备绑定')
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
              .width('100%')
          }

          if (this.stepError.length > 0) {
            Row({ space: Space.x2 }) {
              Text(this.stepError)
                .fontSize(Type.caption)
                .fontColor(Color2.danger)
                .layoutWeight(1)
              // Gate 10H：无隧道参数时提供「刷新配置」与「重新扫码」快捷入口
              if (!this.tunnelReady) {
                Text('刷新配置')
                  .fontSize(Type.caption)
                  .fontColor(Color2.accent)
                  .onClick(() => { this.refreshTunnelConfig(); })
                Text('重新扫码')
                  .fontSize(Type.caption)
                  .fontColor(Color2.accent)
                  .onClick(() => { this.scan(); })
              } else {
                Text('查看诊断')
                  .fontSize(Type.caption)
                  .fontColor(Color2.accent)
                  .onClick(() => { this.onOpenSettings(); })
              }
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.field)
            .backgroundColor(Color2.dangerSoft)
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
    .backgroundColor(Color2.canvas)   // Gate 8C：根容器显式跟随浅色/深色语义画布
    .id('connect-tab-' + this.refreshTick)
  }

}
