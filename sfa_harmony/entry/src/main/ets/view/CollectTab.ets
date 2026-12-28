import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import {
  CollectActionResult, CollectConfig, CollectLogItem, CollectLogsResponse, CollectStatusResponse,
  CollectTarget, ErrorBody,
} from '../model/Models';
import { ApiClient } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { AppLifecycle } from '../service/AppLifecycle';

/**
 * Gate 22A-fix / v0.2.27：好友采集（对齐 Web Gate 22A `/app/collect` 工作台）。
 *
 * 设计依据（appllama-app-design-skill）：
 *  - 无顶部大标题清爽顶栏，与连接 / 种植页一致；
 *  - 单强调色 Apple 蓝（主按钮 / 进度条 / 配额数字），状态语义克制；
 *  - 卡片 surface + hairline，全部读取双主题 Token，无硬编码色值；
 *  - 配置变更防抖自动保存（PATCH /api/v1/collect/config），与 Web 端同一份配置；
 *  - 前后台切换自动停启轮询，异步回调严格校验 alive，避免销毁后写 @State 崩溃。
 */

class CollectModeChip {
  value: string = '';
  label: string = '';

  constructor(value: string, label: string) {
    this.value = value;
    this.label = label;
  }
}

const COLLECT_MODES: CollectModeChip[] = [
  new CollectModeChip('balanced', '常规巡采'),
  new CollectModeChip('high_star', '高星优先'),
  new CollectModeChip('low_stock_only', '仅采低库存'),
];

function shortTime(raw: string): string {
  if (raw.length >= 16) {
    return raw.substring(11, 16);
  }
  return raw;
}

function fmtDuration(seconds: number): string {
  const total: number = Math.max(0, Math.round(seconds));
  if (total < 60) {
    return total.toString() + ' 秒';
  }
  return Math.floor(total / 60).toString() + ' 分 ' + (total % 60).toString() + ' 秒';
}

function logStatusText(status: string): string {
  if (status === 'ok') {
    return '成功';
  }
  if (status === 'empty') {
    return '无可采';
  }
  if (status === 'skipped') {
    return '跳过';
  }
  if (status === 'error') {
    return '异常';
  }
  return status;
}

function logStatusColor(status: string): string {
  if (status === 'ok') {
    return Color2.ok;
  }
  if (status === 'error') {
    return Color2.danger;
  }
  return Color2.labelTertiary;
}

@Component
export struct CollectTab {
  @State private statusLabel: string = '空闲';
  @State private paired: boolean = false;
  @State private booted: boolean = false;
  @State private note: string = '';
  @State private busy: boolean = false;

  @State private collectEnabled: boolean = true;
  @State private allowWindow: boolean = true;
  @State private priorityMode: string = 'balanced';
  @State private dailyCap: number = 200;
  @State private maxVisits: number = 15;
  @State private scrollSpeed: number = 600;
  @State private clickInterval: number = 250;

  @State private harvested: number = 0;
  @State private quotaCap: number = 200;
  @State private remaining: number = 0;
  @State private visits: number = 0;
  @State private runtimeRunning: boolean = false;
  @State private runtimeMessage: string = '';
  @State private targets: CollectTarget[] = [];

  @State private logs: CollectLogItem[] = [];
  @State private logPage: number = 1;
  @State private logTotal: number = 0;
  @State private logTotalPages: number = 0;

  private api: ApiClient = new ApiClient();
  private alive: boolean = true;
  private timer: number = -1;
  private saveTimer: number = -1;
  private pollTick: number = 0;
  private configDirty: boolean = false;
  private configSaving: boolean = false;
  private editLockUntil: number = 0;

  private lifecycle: (foreground: boolean) => void = (foreground: boolean) => {
    if (foreground) {
      this.loadStatus().catch((error: Object) => { /* 静默，稍后轮询兜底 */ });
      this.startPolling();
    } else {
      this.stopPolling();
    }
  };

  aboutToAppear(): void {
    this.alive = true;
    AppLifecycle.on(this.lifecycle);
    this.bootstrap();
  }

  aboutToDisappear(): void {
    this.alive = false;
    AppLifecycle.off(this.lifecycle);
    this.stopPolling();
    if (this.saveTimer >= 0) {
      clearTimeout(this.saveTimer);
      this.saveTimer = -1;
    }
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
      this.pollTick += 1;
      this.loadStatus().catch((error: Object) => { /* 保持上次展示 */ });
      if (this.pollTick % 2 === 0) {
        this.loadLogs(this.logPage).catch((error: Object) => { /* 保持上次流水 */ });
      }
    }, 5000);
  }

  private async bootstrap(): Promise<void> {
    try {
      this.paired = await Credential.paired();
      if (!this.alive) {
        return;
      }
      if (!this.paired) {
        this.booted = true;
        return;
      }
      const token: string | null = await Credential.token();
      if (!this.alive) {
        return;
      }
      if (token !== null && token.length > 0) {
        this.api.setToken(token);
      }
      await this.loadStatus();
      if (!this.alive) {
        return;
      }
      await this.loadLogs(1);
      if (!this.alive) {
        return;
      }
      this.booted = true;
      this.startPolling();
    } catch (error) {
      if (this.alive) {
        this.booted = true;
        this.note = '初始化失败：' + Redactor.clean((error as Error).message);
      }
    }
  }

  private applyConfig(cfg: CollectConfig): void {
    this.collectEnabled = cfg.enabled;
    this.allowWindow = cfg.allow_waiting_window;
    this.priorityMode = cfg.priority_mode;
    this.dailyCap = cfg.daily_cap;
    this.maxVisits = cfg.max_visits_per_run;
    this.scrollSpeed = cfg.scroll_speed;
    this.clickInterval = cfg.click_interval_ms;
  }

  private async loadStatus(): Promise<void> {
    if (!this.alive || !this.paired) {
      return;
    }
    try {
      const res: CollectStatusResponse = await this.api.collectStatus();
      if (!this.alive || !res.ok) {
        return;
      }
      this.statusLabel = res.status_label;
      this.harvested = res.quota.harvested_count;
      this.quotaCap = res.quota.daily_cap;
      this.remaining = res.quota.remaining;
      this.visits = res.quota.visits_count;
      this.runtimeRunning = res.runtime.running;
      this.runtimeMessage = res.runtime.message;
      this.targets = res.low_stock_targets;
      this.note = '';
      // 用户正在编辑或保存配置时，不被轮询回包覆盖输入值
      if (!this.configDirty && !this.configSaving && Date.now() >= this.editLockUntil) {
        this.applyConfig(res.config);
      }
    } catch (error) {
      // 网络抖动保持上次状态
    }
  }

  private async loadLogs(page: number): Promise<void> {
    if (!this.alive || !this.paired) {
      return;
    }
    try {
      const res: CollectLogsResponse = await this.api.collectLogs(page, 24);
      if (!this.alive || !res.ok) {
        return;
      }
      this.logs = res.logs;
      this.logTotal = res.total;
      this.logTotalPages = res.total_pages;
      this.logPage = res.page;
    } catch (error) {
      // 保持上次流水
    }
  }

  private currentConfig(): CollectConfig {
    const out: CollectConfig = new CollectConfig();
    out.enabled = this.collectEnabled;
    out.daily_cap = this.dailyCap;
    out.allow_waiting_window = this.allowWindow;
    out.priority_mode = this.priorityMode;
    out.max_visits_per_run = this.maxVisits;
    out.scroll_speed = this.scrollSpeed;
    out.click_interval_ms = this.clickInterval;
    return out;
  }

  private markConfigDirty(): void {
    this.configDirty = true;
    this.editLockUntil = Date.now() + 2500;
    this.scheduleSave();
  }

  private scheduleSave(): void {
    if (this.saveTimer >= 0) {
      clearTimeout(this.saveTimer);
    }
    this.saveTimer = setTimeout(() => {
      this.saveTimer = -1;
      this.saveConfig().catch((error: Object) => { /* 错误在内部提示 */ });
    }, 700);
  }

  private async saveConfig(): Promise<void> {
    if (!this.alive || !this.paired || this.configSaving || !this.configDirty) {
      return;
    }
    this.configSaving = true;
    const payload: CollectConfig = this.currentConfig();
    try {
      const saved: CollectConfig = await this.api.patchCollectConfig(payload);
      if (!this.alive) {
        return;
      }
      this.applyConfig(saved);
      this.configDirty = false;
      this.editLockUntil = Date.now() + 1200;
      promptAction.showToast({ message: '已自动保存', duration: 1200, bottom: '18vp' });
    } catch (error) {
      if (!this.alive) {
        return;
      }
      const text: string = this.friendlyError((error as Error).message);
      promptAction.showToast({ message: '保存失败：' + text, duration: 1800, bottom: '18vp' });
    } finally {
      this.configSaving = false;
    }
    if (this.alive && this.configDirty) {
      this.scheduleSave();
    }
  }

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
      // 非 JSON 时退回清理后的原文
    }
    return Redactor.clean(raw).slice(0, 120);
  }

  private onToggleEnabled(value: boolean): void {
    this.collectEnabled = value;
    this.markConfigDirty();
  }

  private onToggleWindow(value: boolean): void {
    this.allowWindow = value;
    this.markConfigDirty();
  }

  private selectMode(value: string): void {
    if (this.priorityMode === value) {
      return;
    }
    this.priorityMode = value;
    this.markConfigDirty();
  }

  private canToggle(): boolean {
    if (this.busy) {
      return false;
    }
    if (this.runtimeRunning) {
      return true;
    }
    return this.collectEnabled && this.remaining > 0;
  }

  private toggleHint(): string {
    if (this.runtimeRunning) {
      return this.runtimeMessage.length > 0 ? this.runtimeMessage : '采集中…';
    }
    if (this.remaining <= 0) {
      return '今日配额已用完，明日 00:00 自动重置';
    }
    if (this.runtimeMessage.length > 0) {
      return this.runtimeMessage;
    }
    if (!this.collectEnabled) {
      return '已在配置中停用，开启后可手动开始采集';
    }
    return '就绪，可随时开始采集';
  }

  private quotaWidth(): string {
    const cap: number = Math.max(1, this.quotaCap);
    const pct: number = Math.max(0, Math.min(100, Math.round(this.harvested * 100 / cap)));
    return pct.toString() + '%';
  }

  private async toggleCollect(): Promise<void> {
    if (!this.canToggle()) {
      if (!this.collectEnabled) {
        promptAction.showToast({ message: '已停用好友采集，请先开启', duration: 1600, bottom: '18vp' });
      } else if (this.remaining <= 0) {
        promptAction.showToast({ message: '今日已达上限，明日 00:00 自动重置',
          duration: 1800, bottom: '18vp' });
      }
      return;
    }
    this.busy = true;
    const action: string = this.runtimeRunning ? 'stop' : 'start';
    try {
      const res: CollectActionResult = action === 'start'
        ? await this.api.collectStart() : await this.api.collectStop();
      if (!this.alive) {
        return;
      }
      promptAction.showToast({ message: res.displayText(action), duration: 1800, bottom: '18vp' });
      await this.loadStatus();
      if (!this.alive) {
        return;
      }
      this.logPage = 1;
      await this.loadLogs(1);
    } catch (error) {
      if (this.alive) {
        const text: string = this.friendlyError((error as Error).message);
        promptAction.showToast({ message: '操作失败：' + text, duration: 1800, bottom: '18vp' });
      }
    }
    this.busy = false;
  }

  private async goLogPage(page: number): Promise<void> {
    if (page < 1 || (this.logTotalPages > 0 && page > this.logTotalPages)) {
      return;
    }
    await this.loadLogs(page);
  }

  @Builder
  StatusBadge() {
    Text(this.statusLabel)
      .fontSize(Type.micro)
      .fontWeight(FontWeight.Medium)
      .fontColor(this.runtimeRunning ? Color2.accent
        : (this.remaining <= 0 ? Color2.warn : Color2.labelSecondary))
      .padding({ left: 8, right: 8, top: 3, bottom: 3 })
      .borderRadius(Radius.badge)
      .backgroundColor(this.runtimeRunning ? Color2.accentSoft : Color2.raised)
  }

  @Builder
  ToggleRow(label: string, hint: string, checked: boolean, onToggle: (value: boolean) => void) {
    Row({ space: Space.x3 }) {
      Column({ space: 2 }) {
        Text(label).fontSize(Type.caption).fontColor(Color2.label)
        Text(hint).fontSize(Type.micro).fontColor(Color2.labelTertiary)
          .maxLines(2).lineHeight(16)
      }
      .layoutWeight(1)
      .alignItems(HorizontalAlign.Start)

      Toggle({ type: ToggleType.Switch, isOn: checked })
        .selectedColor(Color2.accent)
        .onChange((value: boolean) => { onToggle(value); })
    }
    .width('100%')
    .padding({ top: 4, bottom: 4 })
  }

  build() {
    Column() {
      Row() {
        Text('好友采集')
          .fontSize(Type.caption)
          .fontColor(Color2.labelSecondary)
        Blank()
        this.StatusBadge()
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

      Scroll() {
        Column({ space: Space.x3 }) {
          if (!this.paired) {
            Column({ space: Space.x2 }) {
              Text('尚未绑定设备')
                .fontSize(Type.body).fontWeight(FontWeight.Medium).fontColor(Color2.label)
              Text('请先在「连接」页完成扫码绑定，绑定后可在这里管理好友采集。')
                .fontSize(Type.caption).fontColor(Color2.labelTertiary).lineHeight(20)
            }
            .width('100%')
            .padding(Space.x4)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
            .alignItems(HorizontalAlign.Start)
          } else {
            // 顶部控制台卡片：配额进度 + 开始/停止
            Column({ space: Space.x3 }) {
              Column({ space: 2 }) {
                Text('今日采集配额')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary)
                Text(this.toggleHint())
                  .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                  .maxLines(2).lineHeight(16)
              }
              .width('100%')
              .alignItems(HorizontalAlign.Start)

              Stack({ alignContent: Alignment.Start }) {
                Row() {
                }
                .width('100%')
                .height(3)
                .borderRadius(2)
                .backgroundColor(Color2.raised)

                Row() {
                }
                .width(this.quotaWidth())
                .height(3)
                .borderRadius(2)
                .backgroundColor(Color2.accent)
              }
              .width('100%')
              .height(3)

              Row({ space: Space.x2 }) {
                Text('今日已采 ' + this.harvested + ' / ' + this.quotaCap + ' 朵')
                  .fontSize(Type.caption).fontWeight(FontWeight.Medium).fontColor(Color2.label)
                  .fontFeature('"tnum" on')
                Blank()
                Text('已拜访 ' + this.visits + ' 位好友')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary)
                  .fontFeature('"tnum" on')
              }
              .width('100%')

              Button({ type: ButtonType.Capsule }) {
                Text(this.busy ? '处理中…' : (this.runtimeRunning ? '停止采集' : '开始采集'))
                  .fontSize(Type.body)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(this.canToggle() ? '#FFFFFF' : Color2.labelTertiary)
              }
              .width('100%')
              .height(42)
              .backgroundColor(this.canToggle()
                ? (this.runtimeRunning ? Color2.danger : Color2.accentFill)
                : Color2.raised)
              .enabled(this.canToggle())
              .onClick(() => {
                this.toggleCollect().catch((error: Object) => { /* 内部已提示 */ });
              })
            }
            .width('100%')
            .padding(Space.x4)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })

            if (this.note.length > 0) {
              Text(this.note)
                .fontSize(Type.micro).fontColor(Color2.warn).width('100%')
                .padding({ left: Space.x1, right: Space.x1 })
            }

            // 低库存优先目标
            Column({ space: Space.x2 }) {
              Text('低库存优先目标')
                .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')
              if (this.targets.length === 0) {
                Text('当前无低库存优先花种，按策略巡采')
                  .fontSize(Type.caption).fontColor(Color2.labelTertiary).width('100%')
              } else {
                ForEach(this.targets, (item: CollectTarget) => {
                  Row({ space: Space.x2 }) {
                    Text(item.name.length > 0 ? item.name : item.crop_code)
                      .fontSize(Type.caption).fontColor(Color2.label).layoutWeight(1)
                    Text(item.stock_qty.toString() + ' / ' + item.reserve_min_qty.toString())
                      .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                      .fontColor(Color2.accent).fontFeature('"tnum" on')
                    Text('差 ' + item.gap.toString())
                      .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                      .fontFeature('"tnum" on')
                  }
                  .width('100%')
                  .padding({ left: Space.x3, right: Space.x3, top: 8, bottom: 8 })
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.raised)
                }, (item: CollectTarget) => item.crop_code)
              }
            }
            .width('100%')
            .padding(Space.x4)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })

            // 采集策略与运行参数
            Column({ space: Space.x3 }) {
              Text('采集策略与运行参数')
                .fontSize(Type.caption).fontColor(Color2.labelSecondary).width('100%')

              Column({ space: Space.x2 }) {
                Text('巡采策略')
                  .fontSize(Type.micro).fontColor(Color2.labelTertiary).width('100%')
                Row({ space: Space.x1 }) {
                  ForEach(COLLECT_MODES, (item: CollectModeChip) => {
                    Text(item.label)
                      .fontSize(Type.micro)
                      .fontWeight(this.priorityMode === item.value
                        ? FontWeight.Medium : FontWeight.Normal)
                      .fontColor(this.priorityMode === item.value
                        ? Color2.accent : Color2.labelSecondary)
                      .textAlign(TextAlign.Center)
                      .layoutWeight(1)
                      .height(32)
                      .borderRadius(Radius.badge)
                      .backgroundColor(this.priorityMode === item.value
                        ? Color2.accentSoft : Color2.raised)
                      .onClick(() => { this.selectMode(item.value); })
                  }, (item: CollectModeChip) => item.value)
                }
                .width('100%')
              }
              .width('100%')

              Divider().color(Color2.separator)

              this.ToggleRow('启用好友采集', '关闭后不再自动穿插，也不可手动开始',
                this.collectEnabled, (value: boolean) => { this.onToggleEnabled(value); })
              this.ToggleRow('允许在自动种植等待窗自动穿插',
                '距下次种植唤醒大于 180 秒时执行，90 秒前安全退园',
                this.allowWindow, (value: boolean) => { this.onToggleWindow(value); })

              Divider().color(Color2.separator)

              Row({ space: Space.x3 }) {
                Text('每日采集上限')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
                TextInput({ text: String(this.dailyCap) })
                  .type(InputType.Number)
                  .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                  .backgroundColor(Color2.raised).borderRadius(Radius.field)
                  .onChange((v: string) => {
                    const n: number = Number.parseInt(v, 10);
                    if (!Number.isNaN(n)) {
                      this.dailyCap = Math.max(1, Math.min(200, n));
                      this.markConfigDirty();
                    }
                  })
                Text('朵').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .width('100%')

              Row({ space: Space.x3 }) {
                Text('单次最多拜访')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
                TextInput({ text: String(this.maxVisits) })
                  .type(InputType.Number)
                  .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                  .backgroundColor(Color2.raised).borderRadius(Radius.field)
                  .onChange((v: string) => {
                    const n: number = Number.parseInt(v, 10);
                    if (!Number.isNaN(n)) {
                      this.maxVisits = Math.max(1, Math.min(100, n));
                      this.markConfigDirty();
                    }
                  })
                Text('位').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .width('100%')

              Row({ space: Space.x3 }) {
                Text('列表滑动速度')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
                TextInput({ text: String(this.scrollSpeed) })
                  .type(InputType.Number)
                  .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                  .backgroundColor(Color2.raised).borderRadius(Radius.field)
                  .onChange((v: string) => {
                    const n: number = Number.parseInt(v, 10);
                    if (!Number.isNaN(n)) {
                      this.scrollSpeed = Math.max(100, Math.min(2000, n));
                      this.markConfigDirty();
                    }
                  })
                Text('px/s').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .width('100%')

              Row({ space: Space.x3 }) {
                Text('点击间隔')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary).width(100)
                TextInput({ text: String(this.clickInterval) })
                  .type(InputType.Number)
                  .layoutWeight(1).height(38).fontSize(Type.caption).fontColor(Color2.label)
                  .backgroundColor(Color2.raised).borderRadius(Radius.field)
                  .onChange((v: string) => {
                    const n: number = Number.parseInt(v, 10);
                    if (!Number.isNaN(n)) {
                      this.clickInterval = Math.max(50, Math.min(3000, n));
                      this.markConfigDirty();
                    }
                  })
                Text('ms').fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .width('100%')
            }
            .width('100%')
            .padding(Space.x4)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })

            // 今日采集流水
            Column({ space: Space.x2 }) {
              Row() {
                Text('今日采集流水')
                  .fontSize(Type.caption).fontColor(Color2.labelSecondary)
                Blank()
                Text('共 ' + this.logTotal + ' 条')
                  .fontSize(Type.micro).fontColor(Color2.labelTertiary)
              }
              .width('100%')

              if (!this.booted) {
                Text('正在读取今日采集流水…')
                  .fontSize(Type.caption).fontColor(Color2.labelTertiary).width('100%')
              } else if (this.logs.length === 0) {
                Text('暂无采集流水')
                  .fontSize(Type.caption).fontColor(Color2.labelTertiary).width('100%')
                  .padding({ top: Space.x2, bottom: Space.x2 })
              } else {
                ForEach(this.logs, (item: CollectLogItem) => {
                  Row({ space: Space.x2 }) {
                    Column({ space: 2 }) {
                      Row({ space: 6 }) {
                        Text(item.friend_name.length > 0 ? item.friend_name : '未知好友')
                          .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                          .fontColor(Color2.label).maxLines(1)
                          .textOverflow({ overflow: TextOverflow.Ellipsis })
                        if (item.friend_star > 0) {
                          Text(item.friend_star.toString() + '★')
                            .fontSize(10).fontColor(Color2.warn)
                        }
                      }
                      Text(shortTime(item.created_at) + ' · ' + logStatusText(item.status)
                        + ' · ' + fmtDuration(item.duration_sec))
                        .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                        .fontFeature('"tnum" on')
                    }
                    .layoutWeight(1)
                    .alignItems(HorizontalAlign.Start)

                    Text('+' + item.harvested_count.toString() + ' 朵')
                      .fontSize(Type.caption).fontWeight(FontWeight.Medium)
                      .fontColor(logStatusColor(item.status))
                      .fontFeature('"tnum" on')
                  }
                  .width('100%')
                  .padding({ left: Space.x3, right: Space.x3, top: 8, bottom: 8 })
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.raised)
                }, (item: CollectLogItem) => item.id.toString() + '-' + item.created_at)
              }

              if (this.logTotalPages > 1) {
                Row({ space: Space.x3 }) {
                  Text('上一页')
                    .fontSize(Type.caption)
                    .fontColor(this.logPage > 1 ? Color2.accent : Color2.labelTertiary)
                    .padding({ left: 10, right: 10, top: 5, bottom: 5 })
                    .borderRadius(Radius.badge)
                    .backgroundColor(this.logPage > 1 ? Color2.accentSoft : Color2.raised)
                    .onClick(() => {
                      if (this.logPage > 1) {
                        this.goLogPage(this.logPage - 1).catch((error: Object) => { /* 静默 */ });
                      }
                    })
                  Blank()
                  Text(this.logPage.toString() + ' / ' + this.logTotalPages.toString())
                    .fontSize(Type.micro).fontColor(Color2.labelSecondary)
                    .fontFeature('"tnum" on')
                  Blank()
                  Text('下一页')
                    .fontSize(Type.caption)
                    .fontColor(this.logPage < this.logTotalPages
                      ? Color2.accent : Color2.labelTertiary)
                    .padding({ left: 10, right: 10, top: 5, bottom: 5 })
                    .borderRadius(Radius.badge)
                    .backgroundColor(this.logPage < this.logTotalPages
                      ? Color2.accentSoft : Color2.raised)
                    .onClick(() => {
                      if (this.logPage < this.logTotalPages) {
                        this.goLogPage(this.logPage + 1).catch((error: Object) => { /* 静默 */ });
                      }
                    })
                }
                .width('100%')
                .padding({ top: Space.x1 })
              }
            }
            .width('100%')
            .padding(Space.x4)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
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
}
