/** 与 sfa_web /api/v1/* 对齐的数据结构。ArkTS 要求全部显式声明，禁用 Record 索引签名。 */

/** frpc 的 metadatas：user/secret/token 三个键，显式建模。 */
export class Metas {
  user: string = '';
  secret: string = '';
  token: string = '';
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
}

export class ClaimResult {
  api_base: string = '';
  device_token: string = '';
  tunnel: TunnelParams = new TunnelParams();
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
  device: DeviceInfo = new DeviceInfo();
}

export class TaskSnapshot {
  status: string = 'idle';
  message: string = '';
  error: string = '';
  phase: string = '';
  running: boolean = false;
  started_at: number = 0;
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
}

/** 远程升级进度状态。 */
export class UpgradeState {
  status: string = 'idle';
  message: string = '';
  updated_at: number = 0;
}

/** linkPing 请求体（ArkTS 禁无类型对象字面量，显式建模）。 */
export class PingBody {
  online_seconds: number = 0;
  down_bytes: number = 0;
  app_version_code: number = 0;
  app_version_name: string = '';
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
  close_star_after_planting: boolean = false;
  slow_mode: boolean = false;
  running: boolean = false;
}

/** 作物选项（来自 /api/v1/farm/schema）。 */
export class CropChoice {
  name: string = '';
  minutes: number = 0;
  template: string = '';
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
