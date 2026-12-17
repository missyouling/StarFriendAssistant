import { common } from '@kit.AbilityKit';
import { scanBarcode, scanCore } from '@kit.ScanKit';
import { hidebug } from '@kit.PerformanceAnalysisKit';
import { Color2, Type, Radius, Space } from '../common/Theme';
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
 *  - 一个焦点：状态卡；启停收敛到右上角电源图标（停止前原生确认弹窗）
 *  - 状态卡用 surface + hairline，不用渐变（无品牌理由）
 *  - 数字与时间用 tabular-nums，徽章用 Radius.badge
 *
 * Gate 5 关键修复：
 *  1. 三项实时指标（在线 / 并行 / 业务）改为在 build() 内直接读 @State，
 *     不再经按值传参的 @Builder 渲染——ArkUI 对按值传参的 @Builder 不保证随状态刷新，
 *     导致指标永远停在 new Metrics() 的 0/0/关闭。
 *  2. 右上角电源图标：运行中点击弹原生确认框「将会断开隧道与服务端的连接，确认断开吗？」；
 *     未启动时点击一键启动。
 *  3. 实时监测面板：上下行网速、Canvas 平滑曲线、服务端→客户端下行累计流量、
 *     连接时长（HH:MM:SS）、CPU 与内存占用；采样只在「前台 + 连接页」运行。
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
  @State private metrics: Metrics = new Metrics();
  /** 每次显式刷新 +1：ArkUI 对「多次 await 后批量赋值」不保证立刻重绘，用它强制刷新。 */
  @State private refreshTick: number = 0;

  // 实时监测面板（仅前台 + 连接页时采样）
  @State private upRate: number = 0;
  @State private downRate: number = 0;
  @State private upTotal: number = 0;
  @State private downTotal: number = 0;
  @State private durationSec: number = 0;
  @State private cpuPct: number = 0;
  @State private memMb: number = 0;

  private runtime: RuntimeState = RuntimeState.get();
  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private monTimer: number = -1;
  /** 绑定/启动后的快速建连追踪剩余次数（每 1.2s 查一次 link/status，直到服务端确认在线）。 */
  private fastRetries: number = 0;

  // 采样中间量（非渲染状态）
  private connectedSince: number = 0;
  private lastUp: number = 0;
  private lastDown: number = 0;
  private lastSampleAt: number = 0;
  private sampleTick: number = 0;
  private upHist: number[] = [];
  private downHist: number[] = [];
  private canvasSettings: RenderingContextSettings = new RenderingContextSettings(true);
  private chartCtx: CanvasRenderingContext2D = new CanvasRenderingContext2D(this.canvasSettings);
  private canvasReady: boolean = false;

  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.startPolling();
      this.startMonitor();
      this.tick();
    } else {
      this.stopPolling();
      this.stopMonitor();
    }
  };

  onOpenSettings: () => void = () => {};

  private ctx(): common.UIAbilityContext {
    return getContext(this) as common.UIAbilityContext;
  }

  aboutToAppear(): void {
    AppLifecycle.on(this.lifecycle);
    this.bootstrap();
    this.startMonitor();
  }

  aboutToDisappear(): void {
    AppLifecycle.off(this.lifecycle);
    this.stopPolling();
    this.stopMonitor();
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

  /** 监测采样：只在「前台 + 连接页」运行；切后台 / 切 Tab 立即停止，零后台耗电。 */
  private startMonitor(): void {
    this.stopMonitor();
    this.monTimer = setInterval(() => {
      this.sample();
    }, 1000);
  }

  private stopMonitor(): void {
    if (this.monTimer >= 0) {
      clearInterval(this.monTimer);
      this.monTimer = -1;
    }
    this.lastSampleAt = 0;
  }

  /** 每秒一次：从 Go 隧道中继读真实字节计数，算实时速率与累计流量，每 2 秒采一次 CPU/内存。 */
  private sample(): void {
    let running: boolean = false;
    let since: number = 0;
    let up: number = 0;
    let down: number = 0;
    try {
      const snap: TunnelSnapshot = TunnelBridge.status();
      running = snap.phase === TunnelPhase.RUNNING && snap.since > 0;
      since = snap.since;
      up = snap.upBytes;
      down = snap.downBytes;
    } catch (error) {
      running = false;
    }
    if (running) {
      this.connectedSince = since;
      this.upTotal = up;
      this.downTotal = down;
    } else {
      this.connectedSince = 0;
      this.upTotal = 0;
      this.downTotal = 0;
    }
    const now: number = Date.now();
    const dt: number = this.lastSampleAt > 0 ? (now - this.lastSampleAt) / 1000 : 0;
    if (dt > 0.2) {
      const du: number = Math.max(0, up - this.lastUp);
      const dd: number = Math.max(0, down - this.lastDown);
      this.upRate = du / dt;
      this.downRate = dd / dt;
    }
    this.lastUp = up;
    this.lastDown = down;
    this.lastSampleAt = now;
    this.durationSec = this.connectedSince > 0
      ? Math.max(0, Math.floor(now / 1000) - this.connectedSince) : 0;

    this.upHist.push(this.upRate);
    if (this.upHist.length > 60) {
      this.upHist.shift();
    }
    this.downHist.push(this.downRate);
    if (this.downHist.length > 60) {
      this.downHist.shift();
    }
    this.sampleTick += 1;
    if (this.sampleTick % 2 === 0) {
      this.sampleResources();
    }
    this.drawChart();
  }

  /** CPU 占用（%）与内存占用（MB）：真实系统接口 hidebug，异常时保持上次值。 */
  private sampleResources(): void {
    try {
      const usage: number = hidebug.getCpuUsage();
      if (usage >= 0) {
        this.cpuPct = Math.round(usage * 1000) / 10;
      }
    } catch (error) {
      // 读取失败保持上次值
    }
    try {
      const pss: bigint = hidebug.getPss();
      const kb: number = Number(pss);
      if (kb > 0) {
        this.memMb = Math.round(kb / 102.4) / 10;
      }
    } catch (error) {
      // 读取失败保持上次值
    }
  }

  private drawChart(): void {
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
    ctx.strokeStyle = '#14FFFFFF';
    ctx.lineWidth = 1;
    for (let i = 1; i <= 2; i++) {
      const y: number = h * i / 3;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    const n: number = this.downHist.length;
    if (n < 2) {
      return;
    }
    let max: number = 1024;
    for (let i = 0; i < n; i++) {
      if (this.downHist[i] > max) {
        max = this.downHist[i];
      }
      if (this.upHist[i] > max) {
        max = this.upHist[i];
      }
    }
    max = max * 1.15;
    this.drawSeries(ctx, this.upHist, w, h, max, Color2.labelSecondary);
    this.drawSeries(ctx, this.downHist, w, h, max, Color2.accent);
  }

  private drawSeries(ctx: CanvasRenderingContext2D, data: number[], w: number, h: number,
    max: number, color: string): void {
    const n: number = data.length;
    if (n < 2) {
      return;
    }
    const stepX: number = w / 59;
    const startX: number = w - stepX * (n - 1);
    const plotH: number = h - 6;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    let px: number = startX;
    let py: number = h - 3 - (data[0] / max) * plotH;
    ctx.moveTo(px, py);
    for (let i = 1; i < n; i++) {
      const x: number = startX + stepX * i;
      const y: number = h - 3 - (data[i] / max) * plotH;
      const mx: number = (px + x) / 2;
      const my: number = (py + y) / 2;
      ctx.quadraticCurveTo(px, py, mx, my);
      px = x;
      py = y;
    }
    ctx.lineTo(px, py);
    ctx.stroke();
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
    // 监测面板清零：连接时长、速率、曲线全部复位
    this.connectedSince = 0;
    this.durationSec = 0;
    this.upRate = 0;
    this.downRate = 0;
    this.upTotal = 0;
    this.downTotal = 0;
    this.lastUp = 0;
    this.lastDown = 0;
    this.lastSampleAt = 0;
    this.upHist = [];
    this.downHist = [];
    this.drawChart();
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

  /** 业务运行状态：自动种植开关开启 或 任务正在运行。 */
  private businessOn(): boolean {
    return this.metrics.farm_enabled || this.metrics.task.running;
  }

  private rateText(bytesPerSec: number): string {
    if (bytesPerSec < 1024) {
      return bytesPerSec.toFixed(0) + ' B/s';
    }
    if (bytesPerSec < 1024 * 1024) {
      return (bytesPerSec / 1024).toFixed(1) + ' KB/s';
    }
    return (bytesPerSec / 1024 / 1024).toFixed(2) + ' MB/s';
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

  private durationText(): string {
    const total: number = this.durationSec;
    const h: number = Math.floor(total / 3600);
    const m: number = Math.floor((total % 3600) / 60);
    const s: number = total % 60;
    const pad = (n: number): string => n.toString().padStart(2, '0');
    return pad(h) + ':' + pad(m) + ':' + pad(s);
  }

  private tunnelRunning(): boolean {
    return this.phase === TunnelPhase.RUNNING || this.phase === TunnelPhase.STARTING;
  }

  build() {
    Column() {
      // 顶栏：不放大标题，右侧扫码 / 电源（启停隧道）/ 设置
      Row() {
        Blank()
        Row({ space: Space.x2 }) {
          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'scan', iconSize: 19, color: Color2.label })
          }
          .width(36)
          .height(36)
          .backgroundColor(Color2.raised)
          .onClick(() => { this.scan(); })

          Button({ type: ButtonType.Circle }) {
            AppIcon({
              kind: 'power',
              iconSize: 19,
              color: this.tunnelRunning() ? Color2.danger : Color2.accent,
            })
          }
          .width(36)
          .height(36)
          .backgroundColor(this.tunnelRunning() ? '#1AF2555A' : Color2.accentSoft)
          .enabled(!this.busy)
          .onClick(() => { this.onPowerTap(); })

          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'settings', iconSize: 19, color: Color2.label })
          }
          .width(36)
          .height(36)
          .backgroundColor(Color2.raised)
          .onClick(() => { this.onOpenSettings(); })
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
              Column({ space: 3 }) {
                Text('绑定').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.paired ? '已绑定' : '未绑定')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.paired ? Color2.label : Color2.labelSecondary)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('本地').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.phase === TunnelPhase.RUNNING ? '运行中' : '未启动')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.phase === TunnelPhase.RUNNING ? Color2.ok : Color2.labelSecondary)
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('服务端').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.serverOnline ? '在线' : '离线')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(this.serverOnline ? Color2.ok : Color2.labelSecondary)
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

          // 实时看板：三项真实后端指标（直接读 @State，保证状态变化即刷新）
          Row({ space: Space.x3 }) {
            Column({ space: 3 }) {
              Text('在线').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              Text(String(this.metrics.online_devices))
                .fontSize(Type.title).fontWeight(FontWeight.Medium)
                .fontColor(this.metrics.online_devices > 0 ? Color2.ok : Color2.labelSecondary)
                .fontFeature('"tnum" on')
            }
            .layoutWeight(1)
            .alignItems(HorizontalAlign.Start)

            Column({ space: 3 }) {
              Text('并行').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              Text(this.metrics.parallel + '/' + this.metrics.parallel_max)
                .fontSize(Type.title).fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .fontFeature('"tnum" on')
            }
            .layoutWeight(1)
            .alignItems(HorizontalAlign.Start)

            Column({ space: 3 }) {
              Text('业务').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              Text(this.businessOn() ? '开启' : '关闭')
                .fontSize(Type.title).fontWeight(FontWeight.Medium)
                .fontColor(this.businessOn() ? Color2.warn : Color2.labelTertiary)
            }
            .layoutWeight(1)
            .alignItems(HorizontalAlign.Start)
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

          // 实时网络与系统资源监测面板（真实数据，仅前台+本页采样）
          Column({ space: Space.x3 }) {
            Row() {
              Text('实时监测').fontSize(Type.caption).fontColor(Color2.labelSecondary)
              Blank()
              Text('时长 ' + this.durationText())
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
                .fontFeature('"tnum" on')
            }
            .width('100%')

            Row({ space: Space.x3 }) {
              Column({ space: 3 }) {
                Text('↑ 上行').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.rateText(this.upRate))
                  .fontSize(Type.body).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('↓ 下行').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.rateText(this.downRate))
                  .fontSize(Type.body).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.accent)
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)
            }
            .width('100%')

            Canvas(this.chartCtx)
              .width('100%')
              .height(76)
              .onReady(() => {
                this.canvasReady = true;
                this.drawChart();
              })

            Divider().color(Color2.separator)

            Row({ space: Space.x3 }) {
              Column({ space: 3 }) {
                Text('本次下行（服务端→客户端）').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.bytesText(this.downTotal))
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.label)
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('本次上行').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.bytesText(this.upTotal))
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.label)
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)
            }
            .width('100%')

            Row({ space: Space.x3 }) {
              Column({ space: 3 }) {
                Text('CPU 占用').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.cpuPct.toFixed(1) + ' %')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.label)
                  .fontFeature('"tnum" on')
              }
              .layoutWeight(1)
              .alignItems(HorizontalAlign.Start)

              Column({ space: 3 }) {
                Text('内存占用').fontSize(Type.micro).fontColor(Color2.labelTertiary)
                Text(this.memMb.toFixed(1) + ' MB')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                  .fontColor(Color2.label)
                  .fontFeature('"tnum" on')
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

          if (this.busy) {
            Row({ space: Space.x2 }) {
              LoadingProgress().width(14).height(14).color(Color2.accent)
              Text(this.phase === TunnelPhase.RUNNING ? '正在停止…' : '正在启动…')
                .fontSize(Type.caption).fontColor(Color2.labelSecondary)
            }
            .width('100%')
          } else if (!this.tunnelRunning()) {
            Text(this.paired
              ? '点右上角电源图标可一键启动隧道'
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

}
