/** 与 sfa_web /api/v1/* 对齐的数据结构。ArkTS 要求全部显式声明，禁用 Record 索引签名。 */
import { asArray, asBool, asNumber, asString } from '../common/Safe';

/** frpc 的 metadatas：user/secret/token 三个键，显式建模。 */
export class Metas {
  user: string = '';
  secret: string = '';
  token: string = '';

  static normalize(raw: Metas | undefined | null): Metas {
    const out: Metas = new Metas();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.user = asString(raw.user);
    out.secret = asString(raw.secret);
    out.token = asString(raw.token);
    return out;
  }
}

export class TunnelParams {
  server: string = '';
  server_port: number = 0;
  user: string = '';
  secret: string = '';
  token: string = '';
  tls: boolean = false;
  remote_port: number = 0;
  local_ip: string = '';
  hdc_port: number = 0;
  proxy_metadatas: Metas = new Metas();
  /** Gate 7B：每设备独立隧道令牌（明文仅 claim 下发一次）。 */
  tunnel_token: string = '';
  /** frpc 顶层 metadatas（Login 回调读 content.metas）：secret + token。 */
  metadatas: Metas = new Metas();

  /**
   * 防御性归一化（Gate 7C）：无论 JSON 来自旧版 AssetStore 还是服务端，
   * 缺字段/类型错/嵌套 null 一律补齐为安全默认值，绝不留下 undefined。
   */
  static normalize(raw: TunnelParams | undefined | null): TunnelParams {
    const out: TunnelParams = new TunnelParams();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.server = asString(raw.server);
    out.server_port = asNumber(raw.server_port, 0);
    out.user = asString(raw.user);
    out.secret = asString(raw.secret);
    out.token = asString(raw.token);
    out.tls = asBool(raw.tls);
    out.remote_port = asNumber(raw.remote_port, 0);
    out.local_ip = asString(raw.local_ip);
    out.hdc_port = asNumber(raw.hdc_port, 0);
    out.proxy_metadatas = Metas.normalize(raw.proxy_metadatas);
    out.tunnel_token = asString(raw.tunnel_token);
    out.metadatas = Metas.normalize(raw.metadatas);
    return out;
  }
}

export class ClaimResult {
  api_base: string = '';
  device_token: string = '';
  tunnel: TunnelParams = new TunnelParams();

  static normalize(raw: ClaimResult | undefined | null): ClaimResult {
    const out: ClaimResult = new ClaimResult();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.api_base = asString(raw.api_base);
    out.device_token = asString(raw.device_token);
    out.tunnel = TunnelParams.normalize(raw.tunnel);
    return out;
  }
}

export class DeviceInfo {
  id: number = 0;
  name: string = '';
  remote_port: number = 0;
  last_seen_at: number = 0;
}

export class LinkStatus {
  state: string = '';
  online: boolean = false;
  /** Gate 10D：服务端当前生效通道（'' / 'app' / 'frp'），网页切到通道 B 时 App 需熔断。 */
  channel: string = '';
  device: DeviceInfo = new DeviceInfo();
}

export class TaskSnapshot {
  status: string = 'idle';
  message: string = '';
  error: string = '';
  phase: string = '';
  running: boolean = false;
  started_at: number = 0;

  static normalize(raw: TaskSnapshot | undefined | null): TaskSnapshot {
    const out: TaskSnapshot = new TaskSnapshot();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.status = asString(raw.status) || 'idle';
    out.message = asString(raw.message);
    out.error = asString(raw.error);
    out.phase = asString(raw.phase);
    out.running = asBool(raw.running);
    out.started_at = asNumber(raw.started_at, 0);
    return out;
  }
}

export class Capacity {
  running: number = 0;
  max: number = 0;
}

export class TaskResponse {
  task: TaskSnapshot = new TaskSnapshot();
  capacity: Capacity = new Capacity();
}

export class LogLine {
  ts: number = 0;
  /** 后端历史字段名，与 ts 等价；解析时二者取其一。 */
  at: number = 0;
  /** 东八区 HH:MM:SS（后端 line.time）；优先使用，杜绝本地时区错位。 */
  time: string = '';
  level: string = 'INFO';
  text: string = '';
}

export class LogsResponse {
  lines: LogLine[] = [];
  cursor: number = 0;
}

/** 隧道运行态。以 Go 侧 status() 为唯一真值。 */
export enum TunnelPhase {
  STOPPED = 'STOPPED',
  STARTING = 'STARTING',
  RUNNING = 'RUNNING',
  FAILED = 'FAILED',
}

export class TunnelSnapshot {
  phase: TunnelPhase = TunnelPhase.STOPPED;
  since: number = 0;
  error: string = '';
  probe: string = '';
  /** 本次连接累计上行字节（客户端→服务端），来自 Go 隧道中继。 */
  upBytes: number = 0;
  /** 本次连接累计下行字节（服务端→客户端），来自 Go 隧道中继。 */
  downBytes: number = 0;
}

export class ProbeResult {
  target: string = '';
  reachable: boolean = false;
  elapsedMs: number = 0;
  detail: string = '';
}

/** Go 侧 start()/diagnose() 返回的 probe 字段。 */
export class ProbePayload {
  target: string = '';
  ok: boolean = false;
  elapsed: number = 0;
  error: string = '';
}

/** Go 侧 start() 的返回体。 */
export class StartPayload {
  ok: boolean = false;
  error: string = '';
  probe: ProbePayload = new ProbePayload();
}

/** Go 侧 status() 的返回体。up_bytes/down_bytes 为隧道本地中继统计的真实字节数。 */
export class StatusPayload {
  running: boolean = false;
  since: number = 0;
  error: string = '';
  up_bytes: number = 0;
  down_bytes: number = 0;
}

/** 传给 libfrpcbridge.so 的配置。字段名必须与 Go 侧 json tag 一致。 */
export class BridgeConfig {
  server_addr: string = '';
  server_port: number = 0;
  user: string = '';
  secret: string = '';
  token: string = '';
  tls: boolean = false;
  remote_port: number = 0;
  local_ip: string = '';
  local_port: number = 0;
  cache_dir: string = '';
  metadatas: Metas = new Metas();
  proxy_metadatas: Metas = new Metas();
}

/** 服务端系统资源采样点（/api/v1/metrics 的 server_metrics_history 元素）。 */
export class ServerMetricPoint {
  at: number = 0;
  cpu_pct: number = 0;
  mem_used_mb: number = 0;
  mem_total_mb: number = 0;
  mem_pct: number = 0;
}

/** /api/v1/metrics 返回体：连接页与功能页共用。 */
export class Metrics {
  tunnel_online: boolean = false;
  online_devices: number = 0;
  parallel: number = 0;
  parallel_max: number = 0;
  current_action: string = '空闲';
  farm_enabled: boolean = false;
  /** 业务是否在跑（自动种植开启或任务运行中）。 */
  business_active: boolean = false;
  farm_revision: number = 0;
  /** 实时执行阶段（来自 main 分支 PHASE_LABELS）。 */
  phase: string = '';
  tunnel_state: string = '';
  remote_port: number = 0;
  last_seen_at: number = 0;
  /** 本次在线秒数（距最近心跳）。 */
  session_online_seconds: number = 0;
  /** 设备累计在线秒数（持久化）。 */
  total_online_seconds: number = 0;
  /** 设备累计下行字节（持久化）。 */
  total_down_bytes: number = 0;
  /** 服务端实时 CPU/内存（Gate 6A）。 */
  server_cpu_pct: number = 0;
  server_mem_used_mb: number = 0;
  server_mem_total_mb: number = 0;
  server_mem_pct: number = 0;
  server_metrics_history: ServerMetricPoint[] = [];
  /** 任务快照（后端返回），业务运行态 = farm_enabled || task.running。 */
  task: TaskSnapshot = new TaskSnapshot();
  /** 本机上报的版本（服务端回显）。 */
  app_version_code: number = 0;
  app_version_name: string = '';
  /** 服务端最新安装包与是否可升级（Gate 7A）。 */
  has_update: boolean = false;
  latest_release: LatestRelease = new LatestRelease();
  upgrade: UpgradeState = new UpgradeState();
  /** 心跳延迟采样（Gate 7C）：最近 40 条 {at, ok, rtt_ms, level} 与汇总。 */
  heartbeat_history: HeartbeatPoint[] = [];
  last_rtt_ms: number = 0;
  heartbeat_uptime_pct: number = 100;
  /** Gate 10D：三色并发负载（与 Web 端同源字段）。 */
  active_tasks: number = 0;
  max_parallel_tasks: number = 0;
  queued_tasks: number = 0;
  queue_state: string = 'ok';
  eta_seconds: number = 0;
  queue_label: string = '';
  /** Gate 10D：期望状态语义（期望运行但隧道离线/等待恢复）。 */
  desired_running: boolean = false;
  resume_waiting: boolean = false;
  /** Gate 10D：顶部状态条倒计时绝对唤醒时间戳（epoch 秒，0=无等待）。 */
  wake_at: number = 0;
  /** Gate 10D：本次会话下行流量（服务端计算，0 也返回 0）。 */
  session_down_bytes: number = 0;
  /** Gate 24：App 种植 Tab 轻量概览只读字段（服务端 /api/v1/metrics 增量字段，缺省安全为 0/空）。 */
  farm_strategy: string = '';
  farm_crop: string = '';
  today_harvested: number = 0;
  today_planted: number = 0;
  order_ready: number = 0;
  order_slots: number = 0;
  /** Gate 24B：策略模式（single_crop/fast_leveling/...）、订单自动提交、好友采集只读摘要。 */
  farm_policy_mode: string = '';
  order_auto_submit: boolean = false;
  collect_enabled: boolean = false;
  collect_schedule_label: string = '';
  collect_window: string = '';
  collect_quota_used: number = 0;
  collect_quota_cap: number = 0;

  /**
   * Gate 10D：队列负载颜色语义（与 Web monitor.js 1:1）。
   * ok 绿 / busy 橙 / congested 红。
   */
  queueLevel(): string {
    if (this.queue_state === 'congested') {
      return 'bad';
    }
    if (this.queue_state === 'busy') {
      return 'warn';
    }
    return 'ok';
  }

  /** Gate 10D：排队副标题（仅 busy / congested 且有 queue_label 时展示）。 */
  queueSubText(): string {
    if (this.queue_state !== 'busy' && this.queue_state !== 'congested') {
      return '';
    }
    const label: string = this.queue_label.length > 0 ? this.queue_label : '';
    if (label.length === 0) {
      return '';
    }
    if (this.queue_state === 'congested' && this.eta_seconds > 0) {
      return label + ' · 预计延迟约 ' + this.eta_seconds + ' 秒';
    }
    return label;
  }

  /** 服务端响应归一化：缺字段一律补默认值，绝不让 UI 读到 undefined。 */
  static normalize(raw: Metrics | undefined | null): Metrics {
    const out: Metrics = new Metrics();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.tunnel_online = asBool(raw.tunnel_online);
    out.online_devices = asNumber(raw.online_devices, 0);
    out.parallel = asNumber(raw.parallel, 0);
    out.parallel_max = asNumber(raw.parallel_max, 0);
    out.current_action = asString(raw.current_action) || '空闲';
    out.farm_enabled = asBool(raw.farm_enabled);
    out.business_active = asBool(raw.business_active);
    out.farm_revision = asNumber(raw.farm_revision, 0);
    out.phase = asString(raw.phase);
    out.tunnel_state = asString(raw.tunnel_state);
    out.remote_port = asNumber(raw.remote_port, 0);
    out.last_seen_at = asNumber(raw.last_seen_at, 0);
    out.session_online_seconds = asNumber(raw.session_online_seconds, 0);
    out.total_online_seconds = asNumber(raw.total_online_seconds, 0);
    out.total_down_bytes = asNumber(raw.total_down_bytes, 0);
    out.server_cpu_pct = asNumber(raw.server_cpu_pct, 0);
    out.server_mem_used_mb = asNumber(raw.server_mem_used_mb, 0);
    out.server_mem_total_mb = asNumber(raw.server_mem_total_mb, 0);
    out.server_mem_pct = asNumber(raw.server_mem_pct, 0);
    const points: ServerMetricPoint[] = asArray(raw.server_metrics_history);
    const safePoints: ServerMetricPoint[] = [];
    for (const item of points) {
      if (item === undefined || item === null) {
        continue;
      }
      const point: ServerMetricPoint = new ServerMetricPoint();
      point.at = asNumber(item.at, 0);
      point.cpu_pct = asNumber(item.cpu_pct, 0);
      point.mem_used_mb = asNumber(item.mem_used_mb, 0);
      point.mem_total_mb = asNumber(item.mem_total_mb, 0);
      point.mem_pct = asNumber(item.mem_pct, 0);
      safePoints.push(point);
    }
    out.server_metrics_history = safePoints;
    out.task = TaskSnapshot.normalize(raw.task);
    out.app_version_code = asNumber(raw.app_version_code, 0);
    out.app_version_name = asString(raw.app_version_name);
    out.has_update = asBool(raw.has_update);
    out.latest_release = LatestRelease.normalize(raw.latest_release);
    out.upgrade = UpgradeState.normalize(raw.upgrade);
    const beats: HeartbeatPoint[] = asArray(raw.heartbeat_history);
    const safeBeats: HeartbeatPoint[] = [];
    for (const item of beats) {
      if (item === undefined || item === null) {
        continue;
      }
      const beat: HeartbeatPoint = new HeartbeatPoint();
      beat.at = asNumber(item.at, 0);
      beat.ok = asBool(item.ok);
      beat.rtt_ms = asNumber(item.rtt_ms, 0);
      beat.level = asString(item.level) || (beat.ok ? 'ok' : 'down');
      safeBeats.push(beat);
    }
    out.heartbeat_history = safeBeats;
    out.last_rtt_ms = asNumber(raw.last_rtt_ms, 0);
    out.heartbeat_uptime_pct = asNumber(raw.heartbeat_uptime_pct, 100);
    // Gate 10D：旧服务端缺字段时回落到旧 parallel / parallel_max，绝不显示 0/0
    out.active_tasks = asNumber(raw.active_tasks, out.parallel);
    out.max_parallel_tasks = asNumber(raw.max_parallel_tasks, out.parallel_max);
    out.queued_tasks = asNumber(raw.queued_tasks, 0);
    out.queue_state = asString(raw.queue_state) || 'ok';
    out.eta_seconds = asNumber(raw.eta_seconds, 0);
    out.queue_label = asString(raw.queue_label);
    out.desired_running = asBool(raw.desired_running);
    out.resume_waiting = asBool(raw.resume_waiting);
    out.wake_at = asNumber(raw.wake_at, 0);
    out.session_down_bytes = asNumber(raw.session_down_bytes, 0);
    // Gate 24：种植 Tab 轻量概览只读字段
    out.farm_strategy = asString(raw.farm_strategy);
    out.farm_crop = asString(raw.farm_crop);
    out.today_harvested = asNumber(raw.today_harvested, 0);
    out.today_planted = asNumber(raw.today_planted, 0);
    out.order_ready = asNumber(raw.order_ready, 0);
    out.order_slots = asNumber(raw.order_slots, 0);
    // Gate 24B：简化控制区只读状态
    out.farm_policy_mode = asString(raw.farm_policy_mode);
    out.order_auto_submit = asBool(raw.order_auto_submit);
    out.collect_enabled = asBool(raw.collect_enabled);
    out.collect_schedule_label = asString(raw.collect_schedule_label);
    out.collect_window = asString(raw.collect_window);
    out.collect_quota_used = asNumber(raw.collect_quota_used, 0);
    out.collect_quota_cap = asNumber(raw.collect_quota_cap, 0);
    return out;
  }
}

/** 单次心跳延迟采样（Gate 7C，Uptime Kuma 风格竖条的数据点）。 */
export class HeartbeatPoint {
  at: number = 0;
  ok: boolean = true;
  rtt_ms: number = 0;
  /** ok / warn / down，由服务端按阈值给出；缺省时按 ok+rtt 推断。 */
  level: string = 'ok';
}

/** 服务端版本库里的最新安装包元数据。 */
export class LatestRelease {
  available: boolean = false;
  version_code: number = 0;
  version_name: string = '';
  bundle_name: string = '';
  sha256: string = '';
  size_bytes: number = 0;
  release_notes: string = '';
  updated_at: number = 0;

  static normalize(raw: LatestRelease | undefined | null): LatestRelease {
    const out: LatestRelease = new LatestRelease();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.available = asBool(raw.available);
    out.version_code = asNumber(raw.version_code, 0);
    out.version_name = asString(raw.version_name);
    out.bundle_name = asString(raw.bundle_name);
    out.sha256 = asString(raw.sha256);
    out.size_bytes = asNumber(raw.size_bytes, 0);
    out.release_notes = asString(raw.release_notes);
    out.updated_at = asNumber(raw.updated_at, 0);
    return out;
  }
}

/** 远程升级进度状态。 */
export class UpgradeState {
  status: string = 'idle';
  message: string = '';
  updated_at: number = 0;

  static normalize(raw: UpgradeState | undefined | null): UpgradeState {
    const out: UpgradeState = new UpgradeState();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.status = asString(raw.status) || 'idle';
    out.message = asString(raw.message);
    out.updated_at = asNumber(raw.updated_at, 0);
    return out;
  }
}

/** linkPing 请求体（ArkTS 禁无类型对象字面量，显式建模）。 */
export class PingBody {
  online_seconds: number = 0;
  down_bytes: number = 0;
  app_version_code: number = 0;
  app_version_name: string = '';
  /** Gate 7C：上一次心跳真实往返耗时（毫秒），供服务端记录延迟条。 */
  rtt_ms: number = 0;
}

export class UpgradePushResponse {
  ok: boolean = false;
  msg: string = '';
  upgrade: UpgradeState = new UpgradeState();
}

/** 单块地。 */
export class Plot {
  index: number = 0;
  row: number = 0;
  column: number = 0;
  crop: string = '';
  mature: boolean = false;
  countdown_seconds: number = 0;
  empty: boolean = true;
}

/** 自动种植模块配置。字段与后端 DEFAULT_CONFIG 一一对应。 */
export class FarmConfig {
  // 与后端 farm_config.DEFAULTS 一一对应（Gate 3B 起已清理弃用键）
  crop: string = '';
  minutes: number = 0;
  click_interval_ms: number = 600;
  seedbar_scroll_speed: number = 600;
  order_scroll_speed: number = 500;
  order_interval_ms: number = 600;
  order_auto_submit: boolean = true;
  custom_name: string = '';
  device_batch: boolean = true;
  auto_open: boolean = true;
  auto_recover: boolean = true;
  close_star_after_planting: boolean = true;
  slow_mode: boolean = false;
  running: boolean = false;
}

/** 作物选项（来自 /api/v1/farm/schema）。 */
export class CropChoice {
  name: string = '';
  minutes: number = 0;
  template: string = '';
  /** Gate 24B：crop_code 与解锁标记（单作物循环选择器只展示 unlocked=true 的花种）。 */
  crop_code: string = '';
  unlocked: boolean = false;
}

/** Gate 24B：farm 模块局部字段补丁（仅序列化非 undefined 字段，避免覆盖其他配置）。 */
export class FarmPatchOptions {
  order_auto_submit: boolean | undefined = undefined;
  crop: string | undefined = undefined;
  minutes: number | undefined = undefined;
}

export class FarmSchema {
  crops: CropChoice[] = [];
  custom: string = '自定义作物';
}


/** /api/v1/config/{module} 返回体。 */
export class ModuleConfig {
  module: string = 'farm';
  value: FarmConfig = new FarmConfig();
  revision: number = 0;
  updated_by: string = '';
  updated_at: number = 0;
}

export class ModuleConfigResponse {
  config: ModuleConfig = new ModuleConfig();
  /** 仅 module=farm 时返回：内置作物列表（含 name / minutes / template），供选作物自动联动。 */
  crops: CropChoice[] = [];
}

/** 服务端错误体（JSON）：优先取 msg / detail 作为可读提示。 */
export class ErrorBody {
  ok: boolean = false;
  msg: string = '';
  detail: string = '';
  error: string = '';
}

export class UiSettings {
  hostIp: string = '';
  port: string = '42555';
  keepAlive: boolean = true;
  autoReconnect: boolean = true;
}

/** 长轮询事件响应（/api/v1/events/poll，Gate 7B）。 */
export class EventPollResponse {
  ok: boolean = false;
  changed: boolean = false;
  revision: number = 0;
  updated_by: string = '';
  updated_at: number = 0;
  value: FarmConfig = new FarmConfig();
}

/** /api/v1/link/reset-token 响应。 */
export class ResetTokenResponse {
  ok: boolean = false;
  msg: string = '';
  tunnel_token: string = '';
  device_id: number = 0;
}

/** Gate 13D：用户设置（与 Web 端 user_settings 字段 100% 对齐的子集）。 */
export class UserSettings {
  theme: string = 'orbital';
  notify_maintenance: boolean = true;
  notify_task_report: boolean = false;
  notify_tunnel_offline: boolean = false;
  notify_tunnel_online: boolean = false;
  notify_task_error: boolean = false;
  show_onboarding_nav: boolean = true;

  static normalize(raw: UserSettings | undefined | null): UserSettings {
    const out: UserSettings = new UserSettings();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.theme = asString(raw.theme) || 'orbital';
    // 默认值与 Web 端一致：仅系统维护通知默认开启，其余四项默认关闭
    out.notify_maintenance = raw.notify_maintenance === undefined
      ? true : asBool(raw.notify_maintenance);
    out.notify_task_report = asBool(raw.notify_task_report);
    out.notify_tunnel_offline = asBool(raw.notify_tunnel_offline);
    out.notify_tunnel_online = asBool(raw.notify_tunnel_online);
    out.notify_task_error = asBool(raw.notify_task_error);
    out.show_onboarding_nav = raw.show_onboarding_nav === undefined
      ? true : asBool(raw.show_onboarding_nav);
    return out;
  }
}

/** GET /api/v1/settings/user 响应。 */
export class UserSettingsView {
  ok: boolean = false;
  settings: UserSettings = new UserSettings();
  smtp_ready: boolean = false;

  static normalize(raw: UserSettingsView | undefined | null): UserSettingsView {
    const out: UserSettingsView = new UserSettingsView();
    if (raw === undefined || raw === null) {
      return out;
    }
    out.ok = asBool(raw.ok);
    out.settings = UserSettings.normalize(raw.settings);
    out.smtp_ready = asBool(raw.smtp_ready);
    return out;
  }
}

/** Gate 13D：CF 监控原始四网值（ct 电信 / cu 联通 / cm 移动 / bd BGP；<0 表示缺失或未启用）。 */
export class CfPingRaw {
  ct: number = -1;
  cu: number = -1;
  cm: number = -1;
  bd: number = -1;
}

/** 历史负载与四网单点采样（已归一化，缺失为 -1）。 */
export class CfSample {
  ts: number = 0;
  l1: number = -1;
  l5: number = -1;
  l15: number = -1;
  ct: number = -1;
  cu: number = -1;
  cm: number = -1;
  bd: number = -1;
}

export class CfRawPoint {
  ts: number = 0;
  load: number[] = [];
  ping: CfPingRaw = new CfPingRaw();
}

export class CfRawHistory {
  points: CfRawPoint[] = [];
}

export class CfSnapshot {
  name: string = '';
  cpu_pct: number = 0;
  load: number[] = [];
  ping: CfPingRaw = new CfPingRaw();
  loss: CfPingRaw = new CfPingRaw();
  /** Gate 14I：节点网络口径与 Web 端对齐（实时速率 B/s + 累计字节） */
  net_in_speed: number = 0;
  net_out_speed: number = 0;
  net_rx: number = 0;
  net_tx: number = 0;
}

/** GET /api/monitor/cf 响应（enabled=false 表示未启用 CF 监控）。 */
export class CfPayload {
  enabled: boolean = false;
  hours: string = '';
  hours_label: string = '';
  stale: boolean = false;
  error: string = '';
  snapshot: CfSnapshot | null = null;
  history: CfRawHistory = new CfRawHistory();
}

/** 把 ping 值归一化为绘图值：null/缺失 → -1，数字原样（0 也保留）。 */
export function cfValue(raw: number | null | undefined): number {
  if (raw === undefined || raw === null) {
    return -1;
  }
  const n: number = asNumber(raw, -1);
  return n < 0 ? -1 : n;
}

/** 把 CF 原始响应归一化为扁平采样序列。 */
export function cfSamplesOf(history: CfRawHistory | undefined | null): CfSample[] {
  const out: CfSample[] = [];
  if (history === undefined || history === null) {
    return out;
  }
  const points: CfRawPoint[] = asArray<CfRawPoint>(history.points);
  for (let i = 0; i < points.length; i++) {
    const p: CfRawPoint = points[i];
    const s: CfSample = new CfSample();
    s.ts = asNumber(p.ts, 0);
    const load: number[] = asArray<number>(p.load);
    s.l1 = load.length > 0 ? cfValue(load[0]) : -1;
    s.l5 = load.length > 1 ? cfValue(load[1]) : -1;
    s.l15 = load.length > 2 ? cfValue(load[2]) : -1;
    const ping: CfPingRaw = p.ping === undefined || p.ping === null ? new CfPingRaw() : p.ping;
    s.ct = cfValue(ping.ct);
    s.cu = cfValue(ping.cu);
    s.cm = cfValue(ping.cm);
    s.bd = cfValue(ping.bd);
    out.push(s);
  }
  return out;
}
