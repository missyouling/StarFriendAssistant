import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { CropChoice, ErrorBody, EventPollResponse, FarmConfig, FarmSchema, Metrics, ModuleConfig, ModuleConfigResponse } from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';
import { TunnelBridge } from '../service/TunnelBridge';
import { TunnelWatchdog } from '../service/TunnelWatchdog';
import { AppState } from '../service/AppState';

/**
 * 种植页：自动种植 + 花园订单（与 Web 端 Gate 4A 最终保留项 100% 对齐）。
 *
 * 字段：crop / minutes / click_interval_ms / seedbar_scroll_speed / custom_name
 *      / order_scroll_speed / order_interval_ms / order_auto_submit
 *      / device_batch / auto_open / auto_recover / close_star_after_planting / slow_mode
 * 作物清单来自 /api/v1/farm/schema（真实 13 种 + 自定义），选作物自动回填成熟时间。
 * 已清理弃用项：本地模型、地块视觉补识别、模型诊断、防烧屏、续跑旧开关。
 * 同步纪律（Gate 7B）：Web 与 App 平等，字段级合并 + LWW（不再 409）；
 * 前台长轮询 /api/v1/events/poll 毫秒级接收网页端变更，严格受 AppLifecycle 控制（切后台立即停止）。
 *
 * Gate 8A P0 修复（rev 84 但显示 0 / 600 / 关）：
 *   根因与 Gate 5 的三项指标同源 —— 表单行用 `@Builder NumberRow(label, value, ...)` /
 *   `ToggleRow(label, checked, ...)` **按值传参**，ArkUI 的按值参数 @Builder 不会随
 *   @State 刷新（只有父组件重建才重算），而 `this.config = latest.value` 整体替换后
 *   输入框与开关仍停留在初始默认值（minutes=0 / click_interval_ms=600 / false）。
 *   修复：全部 12+ 项字段拆成独立 `@State` 原始值，build() 内直接读取，`applyConfig()`
 *   统一把服务端配置投影到这些原始值；首次加载与长轮询/事件推送都走同一条路径。
 */
/** Gate 10D：顶部任务条倒计时（与 Web task-countdown.js 同口径）。 */
function pad2(n: number): string {
  return n.toString().padStart(2, '0');
}

function formatFarmCountdown(text: string, wakeAt: number): string {
  if (text.length === 0 || !Number.isFinite(wakeAt) || wakeAt <= 0) {
    return text;
  }
  const left: number = Math.floor(wakeAt) - Math.floor(Date.now() / 1000);
  if (left <= 0) {
    return text.replace(/约\s*\d+\s*秒后/, '即将开始');
  }
  const sec: number = Math.max(0, left);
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
export struct FarmTab {
  @State private config: FarmConfig = new FarmConfig();
  @State private crops: CropChoice[] = [];
  @State private customLabel: string = '自定义作物';
  @State private revision: number = 0;
  @State private metrics: Metrics = new Metrics();
  @State private busy: boolean = false;
  @State private cropPickerOpen: boolean = false;
  @State private paired: boolean = false;

  // ---- 独立 @State 原始值：驱动全部输入框与开关（按值传参 @Builder 不刷新，必须直读） ----
  @State private crop: string = '';
  @State private customName: string = '';
  @State private minutes: number = 0;
  @State private clickIntervalMs: number = 600;
  @State private seedbarScrollSpeed: number = 600;
  @State private orderScrollSpeed: number = 500;
  @State private orderIntervalMs: number = 600;
  @State private orderAutoSubmit: boolean = true;
  @State private deviceBatch: boolean = true;
  @State private autoOpen: boolean = true;
  @State private autoRecover: boolean = true;
  @State private closeStarAfterPlanting: boolean = true;
  @State private slowMode: boolean = false;
  /** 自动种植运行态（真相源是服务端任务状态，而不是配置里的 running 字段）。 */
  @State private running: boolean = false;
  /** Gate 12B：绑定 App 级共享状态，切页不再复位为默认 false/红态导致「关→开」闪跳。 */
  @StorageProp('sfa_tunnel_online') private sharedTunnelOnline: boolean = false;
  @StorageProp('sfa_task_running') private sharedTaskRunning: boolean = false;
  @StorageProp('sfa_desired_running') private sharedDesiredRunning: boolean = false;
  @StorageProp('sfa_resume_waiting') private sharedResumeWaiting: boolean = false;
  /** Gate 16C：绑定成功 / 重新上线信号 → 立即拉取服务端最新种植参数回显。 */
  @StorageProp('sfa_farm_sync_ts') @Watch('onFarmSyncSignal') private farmSyncTs: number = 0;
  /** Gate 12B：启停操作短防抖锁（防止乐观更新被在途轮询结果覆盖造成闪跳）。 */
  private toggleLockUntil: number = 0;
  /** Gate 10D：顶部任务状态条（resume_waiting / wake_at 倒计时，与 Web 种植页对齐）。 */
  @State private taskStripText: string = '';
  @State private taskStripWarn: boolean = false;

  private api: ApiClient = new ApiClient();
  private timer: number = -1;
  private countdownTimer: number = -1;
  private taskStripBase: string = '';
  /** 前台长轮询是否在跑（切后台/离开页面必须停止）。 */
  private pollingEvents: boolean = false;
  /** 顶号已提示，避免重复弹窗。 */
  private kickedNotified: boolean = false;
  /** 13 种内置作物默认成熟分钟兜底表（与后端 crops.PRESETS 一致；后端返回 crops 时以服务端为准）。 */
  private static readonly DEFAULT_CROP_MINUTES: string[][] = [
    ['黄色向日葵', '1'], ['彩色向日葵', '3'], ['白色初心蕊', '15'], ['粉色初心蕊', '15'],
    ['粉色筑梦花', '30'], ['蓝色筑梦花', '30'], ['紫色听海铃', '60'], ['蓝色听海铃', '60'],
    ['珊瑚星云球', '120'], ['彩色星云球', '120'], ['黄色时光珀', '180'], ['红色时光珀', '180'],
    ['草莓毛绒绒', '240'],
  ];
  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      // Gate 16C：重启上线 / 回到前台立即主动拉取服务端最新种植参数并回显
      this.loadConfig().catch((error: Object) => { /* 静默，稍后轮询兜底 */ });
      this.syncNow();
      this.startPolling();
      this.startEventLoop();
      this.startCountdown();
    } else {
      this.stopPolling();
      this.stopCountdown();
      this.pollingEvents = false;
    }
  };

  private onFarmSyncSignal(): void {
    this.loadConfig().catch((error: Object) => { /* 静默 */ });
  }

  aboutToAppear(): void {
    AppLifecycle.on(this.lifecycle);
    // Gate 12B：先用共享状态渲染首帧（切页不复位为默认 false，消除开关闪跳）
    AppState.ensureDefaults();
    this.running = this.sharedTaskRunning;
    this.bootstrap();
    this.startCountdown();
  }

  aboutToDisappear(): void {
    AppLifecycle.off(this.lifecycle);
    this.stopPolling();
    this.stopCountdown();
    this.pollingEvents = false;
  }

  /** Gate 10D：顶部状态条每秒倒计时（与 Web task-countdown.js 同口径）。 */
  private startCountdown(): void {
    this.stopCountdown();
    this.countdownTimer = setInterval(() => {
      this.paintTaskStrip();
    }, 1000);
  }

  private stopCountdown(): void {
    if (this.countdownTimer >= 0) {
      clearInterval(this.countdownTimer);
      this.countdownTimer = -1;
    }
  }

  /** 顶部任务状态条：resume_waiting 优先（期望运行但隧道离线），其次当前动作。 */
  private updateTaskStrip(): void {
    const m: Metrics = this.metrics;
    if (m.resume_waiting) {
      this.taskStripBase = '等待隧道恢复后自动续种…（点「停止」可取消）';
      this.taskStripWarn = true;
    } else if (m.desired_running && m.current_action.length > 0 && m.current_action !== '空闲') {
      this.taskStripBase = m.current_action;
      this.taskStripWarn = false;
    } else if (m.current_action.length > 0 && m.current_action !== '空闲') {
      this.taskStripBase = m.current_action;
      this.taskStripWarn = false;
    } else {
      this.taskStripBase = '';
      this.taskStripWarn = false;
    }
    this.paintTaskStrip();
  }

  private paintTaskStrip(): void {
    if (this.taskStripBase.length === 0) {
      this.taskStripText = '';
      return;
    }
    this.taskStripText = formatFarmCountdown(this.taskStripBase, this.metrics.wake_at);
  }

  /**
   * 把一份服务端配置整体投影到 @State 原始值 + config 模型。
   * 首次加载、事件推送、409 重载、保存回包全部走这里，保证 100% 一致回显。
   */
  private applyConfig(value: FarmConfig): void {
    const safe: FarmConfig = value === undefined || value === null ? new FarmConfig() : value;
    this.config = safe;
    this.crop = typeof safe.crop === 'string' ? safe.crop : '';
    this.customName = typeof safe.custom_name === 'string' ? safe.custom_name : '';
    this.clickIntervalMs = typeof safe.click_interval_ms === 'number' ? safe.click_interval_ms : 600;
    this.seedbarScrollSpeed = typeof safe.seedbar_scroll_speed === 'number' ? safe.seedbar_scroll_speed : 600;
    this.orderScrollSpeed = typeof safe.order_scroll_speed === 'number' ? safe.order_scroll_speed : 500;
    this.orderIntervalMs = typeof safe.order_interval_ms === 'number' ? safe.order_interval_ms : 600;
    this.orderAutoSubmit = safe.order_auto_submit === true;
    this.deviceBatch = safe.device_batch === true;
    this.autoOpen = safe.auto_open === true;
    this.autoRecover = safe.auto_recover === true;
    // Gate 16C：默认开启「等待时关闭鸿蒙星空」（后端默认值同步为 true）
    this.closeStarAfterPlanting = safe.close_star_after_planting !== false;
    this.slowMode = safe.slow_mode === true;
    // 初始回显若 minutes 为 0（或缺失），按当前作物补齐默认成熟时间
    let mins: number = typeof safe.minutes === 'number' ? safe.minutes : 0;
    if (mins <= 0 && this.crop.length > 0) {
      const def: number = this.defaultMinutesFor(this.crop);
      if (def > 0) {
        mins = def;
      }
    }
    this.minutes = mins;
  }

  /** 把 @State 原始值回写到 config 模型（保存前调用）。 */
  private collectConfig(): FarmConfig {
    const out: FarmConfig = new FarmConfig();
    out.crop = this.crop;
    out.custom_name = this.customName;
    out.minutes = this.minutes;
    out.click_interval_ms = this.clickIntervalMs;
    out.seedbar_scroll_speed = this.seedbarScrollSpeed;
    out.order_scroll_speed = this.orderScrollSpeed;
    out.order_interval_ms = this.orderIntervalMs;
    out.order_auto_submit = this.orderAutoSubmit;
    out.device_batch = this.deviceBatch;
    out.auto_open = this.autoOpen;
    out.auto_recover = this.autoRecover;
    out.close_star_after_planting = this.closeStarAfterPlanting;
    out.slow_mode = this.slowMode;
    out.running = this.config.running;
    this.config = out;
    return out;
  }

  /**
   * 前台长轮询循环（Gate 7B）：挂起等待服务端 /api/v1/events/poll 返回。
   * 切后台（pollingEvents=false）或离开页面立即退出，零后台耗电。
   */
  private async startEventLoop(): Promise<void> {
    if (this.pollingEvents || !this.paired) {
      return;
    }
    this.pollingEvents = true;
    while (this.pollingEvents && AppLifecycle.isForeground()) {
      try {
        const resp: EventPollResponse = await this.api.pollEvents(this.revision, 25);
        if (!this.pollingEvents) {
          break;
        }
        if (resp.changed && resp.revision > this.revision) {
          this.revision = resp.revision;
          // 防回声：自己发出的变更（updated_by === 'app'）不重复提示
          this.applyConfig(resp.value);
          if (resp.updated_by === 'web') {
            promptAction.showToast({ message: '已同步网页端最新设置',
              duration: 1600, bottom: '18vp' });
          }
        }
      } catch (error) {
        if (this.handleKickedOut(error)) {
          break;
        }
        // 网络抖动：短暂退避后重试，切后台则退出
        await new Promise<void>((resolve: () => void) => {
          setTimeout(() => { resolve(); }, 3000);
        });
      }
    }
    this.pollingEvents = false;
  }

  /** 被其他设备顶号 / 被解绑 / 切通道：交由看门狗统一熔断并清凭据。返回 true 表示已处理。 */
  private handleKickedOut(error: Object): boolean {
    const text: string = (error as Error).message;
    // Gate 8C 热修（0.2.5）：重绑/清空前的过期在途响应静默丢弃，不算顶号
    if (text.indexOf('STALE_AUTH') >= 0) {
      return false;
    }
    const code: string = TunnelWatchdog.authRevokeCode(text);
    if (code.length === 0) {
      return false;
    }
    if (this.kickedNotified) {
      return true;
    }
    this.kickedNotified = true;
    this.pollingEvents = false;
    TunnelWatchdog.onDetectedRevoke(code);
    this.paired = false;
    this.applyConfig(new FarmConfig());
    this.revision = 0;
    promptAction.showToast({ message: TunnelWatchdog.revokeMessage(code),
      duration: 3000, bottom: '18vp' });
    return true;
  }

  private stopPolling(): void {
    if (this.timer >= 0) {
      clearInterval(this.timer);
      this.timer = -1;
    }
  }

  private startPolling(): void {
    this.stopPolling();
    this.timer = setInterval(() => {
      this.refreshMetrics();
    }, 6000);
  }

  private async bootstrap(): Promise<void> {
    try {
      this.paired = await Credential.paired();
      const token: string | null = await Credential.token();
      if (token !== null) {
        this.api.setToken(token);
      }
      await this.loadSchema();
      await this.loadConfig();
      await this.refreshMetrics();
      this.startPolling();
      this.startEventLoop();
    } catch (error) {
      promptAction.showToast({ message: '加载失败：' + Redactor.clean((error as Error).message),
        duration: 1800, bottom: '18vp' });
    }
  }

  private async loadSchema(): Promise<void> {
    const schema: FarmSchema = await this.api.farmSchema();
    this.crops = schema.crops;
    this.customLabel = schema.custom;
  }

  private async loadConfig(): Promise<void> {
    const full: ModuleConfigResponse = await this.api.moduleConfigFull('farm');
    this.revision = full.config.revision;
    if (full.crops !== undefined && full.crops.length > 0) {
      this.crops = full.crops;
    }
    this.applyConfig(full.config.value);
  }

  /** 按作物名取默认成熟分钟：优先后端 crops，其次内置兜底表，自定义作物兜底 60。 */
  private defaultMinutesFor(name: string): number {
    for (const item of this.crops) {
      if (item.name === name) {
        return item.minutes;
      }
    }
    for (const pair of FarmTab.DEFAULT_CROP_MINUTES) {
      if (pair[0] === name) {
        return Number.parseInt(pair[1], 10);
      }
    }
    if (name === this.customLabel) {
      return 60;
    }
    return 0;
  }

  /** 按需同步：只比对 revision，不维持 SSE（App 端省电）。 */
  private async syncNow(): Promise<void> {
    try {
      const latest: ModuleConfig = await this.api.moduleConfig('farm');
      if (latest.revision > this.revision) {
        this.revision = latest.revision;
        this.applyConfig(latest.value);
      }
    } catch (error) {
      // 静默
    }
  }

  private async refreshMetrics(): Promise<void> {
    try {
      const m: Metrics = await this.api.metrics();
      this.metrics = m;
      // Gate 12B：写入 App 级共享状态（ConnectTab 等页面共享，切页不再复位）
      AppState.publishMetrics(m);
      // 运行态真相源：服务端任务状态（metrics.task.running）；防抖锁窗口内以乐观值为准
      if (Date.now() >= this.toggleLockUntil) {
        this.running = m.task !== undefined && m.task !== null ? m.task.running === true : false;
      }
      this.updateTaskStrip();
      if (m.farm_revision > this.revision) {
        await this.syncNow();
      }
    } catch (error) {
      // 保留上次展示
    }
  }

  /** 把服务端错误文本解析成可读中文：优先取 JSON 的 msg 字段，绝不把整段 JSON 直接展示。 */
  private friendlyError(raw: string): string {
    try {
      const start: number = raw.indexOf('{');
      if (start >= 0) {
        const obj: ErrorBody = JSON.parse(raw.substring(start)) as ErrorBody;
        if (obj.msg !== undefined && obj.msg.length > 0) {
          return obj.msg;
        }
        if (obj.detail !== undefined && obj.detail.length > 0) {
          return obj.detail;
        }
      }
    } catch (error) {
      // 非 JSON，退回清理后的原文
    }
    return Redactor.clean(raw).slice(0, 120);
  }

  private async save(): Promise<void> {
    this.busy = true;
    try {
      const payload: FarmConfig = this.collectConfig();
      const saved: ModuleConfig =
        await this.api.saveModuleConfig('farm', payload, this.revision);
      this.revision = saved.revision;
      this.applyConfig(saved.value);
      promptAction.showToast({ message: '配置已保存', duration: 1400, bottom: '18vp' });
    } catch (error) {
      if (this.handleKickedOut(error)) {
        this.busy = false;
        return;
      }
      const text: string = Redactor.clean((error as Error).message);
      if (text.indexOf('STALE_AUTH') >= 0) {
        this.busy = false;
        return;
      }
      if (text.includes('409')) {
        await this.loadConfig();
        promptAction.showToast({ message: '已同步最新设置', duration: 1800, bottom: '18vp' });
      } else {
        const msg: string = this.friendlyError(text);
        promptAction.showToast({ message: '保存失败：' + msg, duration: 1800, bottom: '18vp' });
      }
    }
    this.busy = false;
  }

  private async taskAction(action: string, label: string): Promise<void> {
    this.busy = true;
    try {
      // Gate 10E：移动端仅保留开始/停止（重新检测、续跑、清点订单按钮已移除，Web 端保留）
      if (action === 'start') {
        await this.api.startTask();
      } else {
        await this.api.stopTask();
      }
      promptAction.showToast({ message: label + '已下发', duration: 1400, bottom: '18vp' });
      await this.refreshMetrics();
    } catch (error) {
      const text: string = Redactor.clean((error as Error).message);
      promptAction.showToast({ message: label + '失败：' + this.friendlyError(text),
        duration: 1800, bottom: '18vp' });
      await this.refreshMetrics();
    }
    this.busy = false;
  }

  /** Gate 12B：隧道在线以共享状态为准（切页不复位），无共享值时回退本地 metrics。 */
  private tunnelOnline(): boolean {
    if (this.sharedTunnelOnline) {
      return true;
    }
    return this.metrics.tunnel_online === true;
  }

  /** 自动种植开关：必须隧道在线才允许开启（离线禁用并轻提示）。 */
  private onToggleRunning(value: boolean): void {
    // Gate 16C：空作物防呆 —— 未选择循环作物时前端先拦截提示，不盲目录入游戏
    if (value) {
      const cropName: string = this.crop === this.customLabel
        ? this.customName.trim() : this.crop.trim();
      if (cropName.length === 0 || (this.crop === this.customLabel && cropName.length === 0)) {
        promptAction.showToast({ message: '请先选择循环作物后再启动',
          duration: 1800, bottom: '18vp' });
        this.running = false;
        return;
      }
    }
    if (value && !this.tunnelOnline()) {
      promptAction.showToast({ message: '请先在「连接」页启动隧道，在线后才能开始种植',
        duration: 1800, bottom: '18vp' });
      this.running = false;
      return;
    }
    // Gate 12B：乐观更新 + 短防抖锁，避免在途轮询把开关弹回造成「关→开 / 红→绿」闪跳
    this.running = value;
    this.toggleLockUntil = Date.now() + 4000;
    AppState.optimisticRunning(value);
    this.taskAction(value ? 'start' : 'stop', value ? '开始种植' : '停止种植');
  }

  private cropLabel(): string {
    if (this.crop === this.customLabel) {
      return this.customName.length > 0 ? this.customName : this.customLabel;
    }
    return this.crop.length > 0 ? this.crop : '请选择作物';
  }

  private pickCrop(name: string): void {
    this.crop = name;
    this.cropPickerOpen = false;
    // 选作物自动加载默认成熟时间（后端 crops → 内置兜底表 → 自定义 60 分钟）
    const def: number = this.defaultMinutesFor(name);
    if (def > 0) {
      this.minutes = def;
    }
    this.save();
  }

  build() {
    Column() {
      // 无大标题清爽顶栏（与连接/采集页统一），仅右侧显示配置版本
      Row() {
        Blank()
        Text('rev ' + this.revision)
          .fontSize(Type.micro)
          .fontColor(Color2.labelTertiary)
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

      Scroll() {
        Column({ space: Space.x3 }) {
          // Gate 10D：顶部任务状态条（resume_waiting 提示 + wake_at 每秒倒计时）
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

          // 顶部：模块标题 + 开关（离线禁用，必须隧道在线才允许开启）
          Row({ space: Space.x2 }) {
            Column({ space: 2 }) {
              Text('自动种植')
                .fontSize(Type.title).fontWeight(FontWeight.Medium).fontColor(Color2.label)
              Text(this.tunnelOnline() ? '隧道在线，可随时开始' : '隧道未在线，无法开启')
                .fontSize(Type.micro)
                .fontColor(this.tunnelOnline() ? Color2.labelTertiary : Color2.warn)
            }
            .alignItems(HorizontalAlign.Start)
            Blank()
            Toggle({ type: ToggleType.Switch, isOn: this.sharedTaskRunning || this.running })
              .selectedColor(Color2.ok)
              .enabled(this.tunnelOnline() && !this.busy)
              .opacity(this.tunnelOnline() ? 1 : 0.4)
              .onChange((value: boolean) => {
                this.onToggleRunning(value);
              })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 种植参数
          Column({ space: Space.x3 }) {
            Text('种植参数')
              .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')

            Row({ space: Space.x3 }) {
              Text('循环作物').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              Row({ space: Space.x2 }) {
                Text(this.cropLabel())
                  .fontSize(Type.caption)
                  .fontColor(this.crop.length > 0 ? Color2.label : Color2.labelTertiary)
                  .layoutWeight(1)
                Text('▾').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .layoutWeight(1)
              .height(38)
              .padding({ left: 10, right: 10 })
              .borderRadius(Radius.field)
              .backgroundColor(Color2.raised)
              .onClick(() => { this.cropPickerOpen = !this.cropPickerOpen; })
            }
            .width('100%')

            if (this.cropPickerOpen) {
              Column({ space: 2 }) {
                ForEach(this.crops, (item: CropChoice) => {
                  Row() {
                    Text(item.name).fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
                    Text(item.minutes + ' 分')
                      .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  }
                  .width('100%')
                  .padding({ left: 10, right: 10, top: 8, bottom: 8 })
                  .borderRadius(8)
                  .backgroundColor(this.crop === item.name ? Color2.accentSoft : Color.Transparent)
                  .onClick(() => { this.pickCrop(item.name); })
                }, (item: CropChoice) => item.name)

                Row() {
                  Text(this.customLabel).fontSize(Type.caption).fontColor(Color2.label)
                }
                .width('100%')
                .padding({ left: 10, right: 10, top: 8, bottom: 8 })
                .borderRadius(8)
                .backgroundColor(this.crop === this.customLabel ? Color2.accentSoft : Color.Transparent)
                .onClick(() => { this.pickCrop(this.customLabel); })
              }
              .width('100%')
              .padding(6)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.surface)
              .border({ width: 1, color: Color2.hairline })
            }

            if (this.crop === this.customLabel) {
              Row({ space: Space.x3 }) {
                Text('自定义作物名称').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
                TextInput({ text: this.customName })
                  .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                  .backgroundColor(Color2.raised).borderRadius(Radius.field)
                  .onChange((v: string) => { this.customName = v.slice(0, 30); })
              }
              .width('100%')
            }

            Row({ space: Space.x3 }) {
              Text('成熟时间（分钟）').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              TextInput({ text: String(this.minutes) })
                .type(InputType.Number)
                .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                .backgroundColor(Color2.raised).borderRadius(Radius.field)
                .onChange((v: string) => {
                  const n: number = Number.parseInt(v, 10);
                  if (!Number.isNaN(n)) { this.minutes = n; }
                })
            }
            .width('100%')

            Row({ space: Space.x3 }) {
              Text('点击间隔（毫秒）').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              TextInput({ text: String(this.clickIntervalMs) })
                .type(InputType.Number)
                .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                .backgroundColor(Color2.raised).borderRadius(Radius.field)
                .onChange((v: string) => {
                  const n: number = Number.parseInt(v, 10);
                  if (!Number.isNaN(n)) { this.clickIntervalMs = Math.max(50, Math.min(3000, n)); }
                })
            }
            .width('100%')

            Row({ space: Space.x3 }) {
              Text('作物栏滑动速度').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              TextInput({ text: String(this.seedbarScrollSpeed) })
                .type(InputType.Number)
                .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                .backgroundColor(Color2.raised).borderRadius(Radius.field)
                .onChange((v: string) => {
                  const n: number = Number.parseInt(v, 10);
                  if (!Number.isNaN(n)) { this.seedbarScrollSpeed = Math.max(100, Math.min(2000, n)); }
                })
            }
            .width('100%')

            Divider().color(Color2.separator)

            // Gate 10E：移动端精简——移除「清点订单」按钮，仅 Web 端 /app/farm 保留
            Text('花园订单')
              .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')

            Row({ space: Space.x3 }) {
              Text('订单滑动速度').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              TextInput({ text: String(this.orderScrollSpeed) })
                .type(InputType.Number)
                .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                .backgroundColor(Color2.raised).borderRadius(Radius.field)
                .onChange((v: string) => {
                  const n: number = Number.parseInt(v, 10);
                  if (!Number.isNaN(n)) { this.orderScrollSpeed = Math.max(100, Math.min(2000, n)); }
                })
            }
            .width('100%')

            Row({ space: Space.x3 }) {
              Text('订单点击间隔').fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
              TextInput({ text: String(this.orderIntervalMs) })
                .type(InputType.Number)
                .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                .backgroundColor(Color2.raised).borderRadius(Radius.field)
                .onChange((v: string) => {
                  const n: number = Number.parseInt(v, 10);
                  if (!Number.isNaN(n)) { this.orderIntervalMs = Math.max(50, Math.min(3000, n)); }
                })
            }
            .width('100%')

            Row() {
              Text('自动提交订单').fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
              Toggle({ type: ToggleType.Switch, isOn: this.orderAutoSubmit })
                .selectedColor(Color2.accent)
                .onChange((v: boolean) => { this.orderAutoSubmit = v; this.save(); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          // 运行选项
          Column({ space: Space.x2 }) {
            Text('运行选项')
              .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')

            Row() {
              Text('设备端批量点击').fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
              Toggle({ type: ToggleType.Switch, isOn: this.deviceBatch })
                .selectedColor(Color2.accent)
                .onChange((v: boolean) => { this.deviceBatch = v; this.save(); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })

            Row() {
              Text('自动打开鸿蒙星空').fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
              Toggle({ type: ToggleType.Switch, isOn: this.autoOpen })
                .selectedColor(Color2.accent)
                .onChange((v: boolean) => { this.autoOpen = v; this.save(); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })

            Row() {
              Text('异常后自动恢复').fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
              Toggle({ type: ToggleType.Switch, isOn: this.autoRecover })
                .selectedColor(Color2.accent)
                .onChange((v: boolean) => { this.autoRecover = v; this.save(); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })

            Row() {
              Text('等待时关闭星空').fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
              Toggle({ type: ToggleType.Switch, isOn: this.closeStarAfterPlanting })
                .selectedColor(Color2.accent)
                .onChange((v: boolean) => { this.closeStarAfterPlanting = v; this.save(); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })

            Row() {
              Text('慢速兼容模式').fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
              Toggle({ type: ToggleType.Switch, isOn: this.slowMode })
                .selectedColor(Color2.accent)
                .onChange((v: boolean) => { this.slowMode = v; this.save(); })
            }
            .width('100%')
            .padding({ top: 4, bottom: 4 })
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          if (!this.tunnelOnline()) {
            Text('隧道未在线，请先在「连接」页启动隧道。')
              .fontSize(Type.micro).fontColor(Color2.warn).width('100%')
          }

          Blank().height(Space.x4)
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
  }

  @Builder
  ActionButton(label: string, enabled: boolean, action: () => void) {
    Text(label)
      .layoutWeight(1)
      .height(44)
      .textAlign(TextAlign.Center)
      .fontSize(Type.caption)
      .fontColor(Color2.label)
      .borderRadius(Radius.field)
      .backgroundColor(Color2.raised)
      .opacity(enabled ? 1 : 0.4)
      .enabled(enabled && !this.busy)
      .onClick(action)
  }
}
