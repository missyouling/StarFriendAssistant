/** 与 sfa_web /api/v1/* 对齐的数据结构。ArkTS 要求全部显式声明，禁用 Record 索引签名。 */

/** frpc 的 metadatas：只用 user/secret 两个键，显式建模。 */
export class Metas {
  user: string = '';
  secret: string = '';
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

/** Go 侧 status() 的返回体。 */
export class StatusPayload {
  running: boolean = false;
  since: number = 0;
  error: string = '';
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

/** /api/v1/metrics 返回体：连接页与功能页共用。 */
export class Metrics {
  tunnel_online: boolean = false;
  online_devices: number = 0;
  parallel: number = 0;
  parallel_max: number = 0;
  current_action: string = '空闲';
  farm_enabled: boolean = false;
  farm_revision: number = 0;
  /** 地块矩阵，由后端按当前配置生成。 */
  plots: Plot[] = [];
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
  enabled: boolean = false;
  crop: string = '向日葵';
  maturity_minutes: number = 120;
  batch_size: number = 24;
  auto_harvest: boolean = true;
  auto_sow: boolean = true;
  keep_screen_awake: boolean = false;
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
}

export class UiSettings {
  hostIp: string = '';
  port: string = '42555';
  keepAlive: boolean = true;
  autoReconnect: boolean = true;
}
