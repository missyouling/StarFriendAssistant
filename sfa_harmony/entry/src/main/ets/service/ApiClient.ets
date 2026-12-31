import { http } from '@kit.NetworkKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';
import { Credential } from './Credential';
import {
  CfPayload, ClaimResult, CropChoice, EventPollResponse, FarmConfig, FarmPatchOptions, FarmSchema,
  LinkStatus, LogsResponse, Metrics, ModuleConfig, ModuleConfigResponse, PingBody,
  ResetTokenResponse, TaskResponse, TunnelParams, UpgradePushResponse, UserSettingsView,
} from '../model/Models';

const TAG: string = 'SfaApi';
const DOMAIN: number = 0x0001;
const DEFAULT_BASE: string = 'https://sky.mozuiapp.com';
const TIMEOUT_MS: number = 15000;

/** Gate 13D：系统维护（503 maintenance）与封禁（403 BANNED）错误码前缀。 */
export const ERR_MAINTENANCE: string = 'MAINTENANCE|';
export const ERR_BANNED: string = 'BANNED|';

/** 维护态响应体（503 {ok:false, error:"maintenance", message, resume_at, resume_ts}）。 */
interface MaintenanceBody {
  error?: string;
  message?: string;
  resume_at?: string;
  resume_ts?: number;
}

/** Gate 13D：错误分类工具（页面据此展示维护卡片 / 封禁卡片，不弹 Toast、不重连风暴）。 */
export class ApiGuard {
  static isMaintenance(message: string): boolean {
    return message.indexOf(ERR_MAINTENANCE) === 0;
  }

  static isBanned(message: string): boolean {
    return message.indexOf(ERR_BANNED) === 0;
  }

  /** 是否为需要展示「门禁卡片」的错误（维护 / 封禁）。 */
  static isGate(message: string): boolean {
    return ApiGuard.isMaintenance(message) || ApiGuard.isBanned(message);
  }

  /** 解析维护错误：`MAINTENANCE|<resumeTs>|<message>`。 */
  static maintenanceResumeTs(message: string): number {
    if (!ApiGuard.isMaintenance(message)) {
      return 0;
    }
    const parts: string[] = message.split('|');
    if (parts.length < 2) {
      return 0;
    }
    const value: number = Number.parseInt(parts[1], 10);
    return Number.isNaN(value) ? 0 : value;
  }

  static maintenanceMessage(message: string): string {
    if (!ApiGuard.isMaintenance(message)) {
      return '';
    }
    const first: number = message.indexOf('|');
    const second: number = first >= 0 ? message.indexOf('|', first + 1) : -1;
    if (second < 0) {
      return '系统正在进行维护，请稍后重试。';
    }
    const text: string = message.slice(second + 1);
    return text.length > 0 ? text : '系统正在进行维护，请稍后重试。';
  }

  static bannedMessage(message: string): string {
    if (!ApiGuard.isBanned(message)) {
      return '';
    }
    const text: string = message.slice(ERR_BANNED.length);
    return text.length > 0 ? text : '当前账号已被限制使用，请联系管理员核实。';
  }
}

/** HTTP 头。ArkTS 不接受 Record 字面量，显式建模。 */
class RequestHeaders {
  'Content-Type': string = 'application/json';
  Authorization: string = '';
  Accept: string = '';
}

/** 与 sfa_web 的 v1 接口对接；除 claim 外一律 Bearer 鉴权。 */
export class ApiClient {
  private base: string = DEFAULT_BASE;
  private token: string = '';
  /** 会话级随机客户端 ID（Gate 7B）：随保存上报，广播事件回带，用于防回声。 */
  readonly clientId: string = 'app-' + Date.now().toString(36) + '-'
    + Math.floor(Math.random() * 1e9).toString(36);

  setToken(token: string): void {
    this.token = token;
    Credential.rememberToken(token);
  }

  /** 当前鉴权世代（单一真相源在 Credential）。 */
  authEpoch(): number {
    return Credential.currentAuthEpoch();
  }

  /**
   * 发起重新扫码 claim 前调用：推进鉴权世代并清空进程内旧 token 镜像，
   * 使此前发出的在途请求以及 claim 窗口内续发的请求都不再携带/命中旧凭据。
   * 配合 request() 的世代校验，旧响应返回 401 KICKED_OUT 时会被识别为 STALE_AUTH 静默丢弃。
   */
  beginRebind(): number {
    this.token = '';
    Credential.rememberToken('');
    return Credential.bumpAuthEpoch();
  }

  setBase(base: string | undefined): void {
    if (base !== undefined && base.length > 0) {
      this.base = base.replace(/\/+$/, '');
    }
  }

  /** 解析 503 维护响应体；非维护响应返回 null。 */
  private static parseMaintenance(text: string): string | null {
    if (text.indexOf('"maintenance"') < 0) {
      return null;
    }
    let message: string = '系统正在进行例行升级与维护，预计完成后自动恢复服务。';
    let resumeTs: number = 0;
    try {
      const body: MaintenanceBody = JSON.parse(text) as MaintenanceBody;
      if (body.message !== undefined && body.message !== null && body.message.length > 0) {
        message = body.message;
      }
      if (body.resume_ts !== undefined && body.resume_ts !== null) {
        resumeTs = Number(body.resume_ts);
      }
    } catch (error) {
      // 非 JSON 响应沿用默认文案
    }
    return ERR_MAINTENANCE + resumeTs.toString() + '|' + message;
  }

  private async request(
    path: string,
    method: http.RequestMethod,
    body?: string,
    acceptSse: boolean = false,
  ): Promise<string> {
    // Gate 8C 热修（0.2.5）：在请求真正发出前固定本次请求所属的鉴权世代与 token。
    // 响应回来时若当前世代/token 已变化，说明这是重绑前的过期在途请求。
    // Gate 16C：始终以 Credential 的进程内最新 token 镜像为准（其它页面/重绑后已更新时自动跟上），
    // 并记录发请求时的世代与 token，用于任意 401 的旧请求判定。
    const reqEpoch: number = Credential.currentAuthEpoch();
    const reqToken: string = Credential.latestToken().length > 0
      ? Credential.latestToken() : this.token;
    const client: http.HttpRequest = http.createHttp();
    try {
      // ArkTS 不允许 Record 字面量作类型；http 模块接受 Object，用显式类承载
      const headers: RequestHeaders = new RequestHeaders();
      if (reqToken.length > 0) {
        headers.Authorization = 'Bearer ' + reqToken;
      }
      if (acceptSse) {
        headers.Accept = 'text/event-stream';
      }
      const options: http.HttpRequestOptions = {
        method: method,
        header: headers,
        connectTimeout: TIMEOUT_MS,
        readTimeout: TIMEOUT_MS,
        expectDataType: http.HttpDataType.STRING,
      };
      if (body !== undefined) {
        options.extraData = body;
      }
      const response: http.HttpResponse = await client.request(this.base + path, options);
      const text: string = typeof response.result === 'string' ? response.result : '';
      if (response.responseCode < 200 || response.responseCode >= 300) {
        // Gate 7B：被其他设备顶号时服务端返回 401 + KICKED_OUT，抛出可识别错误码。
        // Gate 8C 热修（0.2.5）：必须先校验世代与 token，避免旧在途请求把刚重绑的新凭证自踢清空。
        // Gate 13D：普通用户维护态 503 → 抛出可识别的维护错误（页面展示维护卡片）
        if (response.responseCode === 503) {
          const maint: string | null = ApiClient.parseMaintenance(text);
          if (maint !== null) {
            throw new Error(maint);
          }
        }
        // Gate 13D：账号被封禁 403 → 抛出可识别的封禁错误（页面展示受限卡片）
        if (response.responseCode === 403 && text.indexOf('BANNED') >= 0) {
          throw new Error(ERR_BANNED + '当前账号已被封禁或限制使用，请查看邮件通知或联系管理员核实。');
        }
        // Gate 16C：任意 401 都先做「世代 + token」双校验 —— 旧绑定遗留的在途请求（含解绑后的
        // TOKEN_REVOKED / 通用 401）返回时若当前 token 已经更新，静默丢弃（STALE_AUTH），
        // 严禁清空刚保存的新绑定或弹窗自踢。
        if (response.responseCode === 401) {
          const epochStale: boolean = reqEpoch !== Credential.currentAuthEpoch();
          const tokenStale: boolean = reqToken !== Credential.latestToken();
          if (epochStale || tokenStale) {
            throw new Error('STALE_AUTH');
          }
          if (text.indexOf('KICKED_OUT') >= 0) {
            throw new Error('KICKED_OUT');
          }
          if (text.indexOf('TOKEN_REVOKED') >= 0) {
            throw new Error('TOKEN_REVOKED');
          }
        }
        throw new Error('HTTP ' + response.responseCode + ' ' + Redactor.clean(text).slice(0, 120));
      }
      return text;
    } finally {
      client.destroy();
    }
  }

  /** 一次性票据换凭据。返回的 tunnel 只进加密存储，不进任何 UI 状态。 */
  async claim(ticket: string): Promise<ClaimResult> {
    const body: string = JSON.stringify({ ticket: ticket });
    const text: string = await this.request('/api/v1/bind/claim', http.RequestMethod.POST, body);
    const raw: ClaimResult = JSON.parse(text) as ClaimResult;
    if (raw.tunnel === undefined || raw.tunnel === null) {
      throw new Error('服务端未返回隧道参数');
    }
    // 归一化：保证 tunnel_token / metadatas 等新字段在旧服务端下也有安全默认值
    const parsed: ClaimResult = ClaimResult.normalize(raw);
    this.setBase(parsed.api_base);
    if (parsed.device_token.length > 0) {
      this.setToken(parsed.device_token);
    }
    return parsed;
  }

  /** Gate 10H：已绑定但本地无有效隧道参数时，向服务端自愈拉取明文隧道参数。 */
  async refreshTunnel(): Promise<TunnelParams> {
    const text: string = await this.request('/api/v1/bind/tunnel', http.RequestMethod.GET);
    const raw: ClaimResult = JSON.parse(text) as ClaimResult;
    const parsed: ClaimResult = ClaimResult.normalize(raw);
    return parsed.tunnel;
  }

  /** Gate 12B：三态主题与 Web 端 user_settings.theme 双向同步（daylight / orbital / auto）。 */
  async patchUserTheme(theme: string): Promise<void> {
    const body: string = JSON.stringify({ theme: theme, source: 'app' });
    await this.request('/api/v1/settings/user', http.RequestMethod.PATCH, body);
  }

  /** Gate 13D：拉取用户设置（邮件通知订阅 / 界面偏好 / 主题等）。 */
  async userSettings(): Promise<UserSettingsView> {
    const text: string = await this.request('/api/v1/settings/user', http.RequestMethod.GET);
    return UserSettingsView.normalize(JSON.parse(text) as UserSettingsView);
  }

  /** Gate 13D：保存「系统维护通知」（Web 端同名字段 notify_maintenance，默认开启）。 */
  async patchNotifyMaintenance(value: boolean): Promise<void> {
    const body: string = JSON.stringify({ notify_maintenance: value, source: 'app' });
    await this.request('/api/v1/settings/user', http.RequestMethod.PATCH, body);
  }

  /** Gate 13D：保存任务完成报告订阅。 */
  async patchNotifyTaskReport(value: boolean): Promise<void> {
    const body: string = JSON.stringify({ notify_task_report: value, source: 'app' });
    await this.request('/api/v1/settings/user', http.RequestMethod.PATCH, body);
  }

  /** Gate 13D：保存隧道离线告警订阅。 */
  async patchNotifyTunnelOffline(value: boolean): Promise<void> {
    const body: string = JSON.stringify({ notify_tunnel_offline: value, source: 'app' });
    await this.request('/api/v1/settings/user', http.RequestMethod.PATCH, body);
  }

  /** Gate 13D：保存隧道恢复上线订阅。 */
  async patchNotifyTunnelOnline(value: boolean): Promise<void> {
    const body: string = JSON.stringify({ notify_tunnel_online: value, source: 'app' });
    await this.request('/api/v1/settings/user', http.RequestMethod.PATCH, body);
  }

  /** Gate 13D：保存任务异常告警订阅。 */
  async patchNotifyTaskError(value: boolean): Promise<void> {
    const body: string = JSON.stringify({ notify_task_error: value, source: 'app' });
    await this.request('/api/v1/settings/user', http.RequestMethod.PATCH, body);
  }

  /** Gate 13D：只读 CF 监控快照与历史序列（未启用时服务端返回 enabled=false）。 */
  async cfMonitor(hours: string): Promise<CfPayload> {
    const text: string = await this.request('/api/monitor/cf?hours=' + hours,
      http.RequestMethod.GET);
    return JSON.parse(text) as CfPayload;
  }

  async linkStatus(): Promise<LinkStatus> {
    const text: string = await this.request('/api/v1/link/status', http.RequestMethod.GET);
    return JSON.parse(text) as LinkStatus;
  }

  async task(): Promise<TaskResponse> {
    const text: string = await this.request('/api/v1/task', http.RequestMethod.GET);
    return JSON.parse(text) as TaskResponse;
  }

  async startTask(): Promise<TaskResponse> {
    const text: string = await this.request('/api/v1/task/start', http.RequestMethod.POST, '{}');
    return JSON.parse(text) as TaskResponse;
  }

  async stopTask(): Promise<TaskResponse> {
    const text: string = await this.request('/api/v1/task/stop', http.RequestMethod.POST, '{}');
    return JSON.parse(text) as TaskResponse;
  }

  async restartTask(): Promise<TaskResponse> {
    const text: string = await this.request('/api/v1/task/restart', http.RequestMethod.POST, '{}');
    return JSON.parse(text) as TaskResponse;
  }

  /** 手动清点花园订单（只读，不提交）；需任务正在运行。 */
  async countOrders(): Promise<void> {
    await this.request('/api/v1/orders/count', http.RequestMethod.POST, '{}');
  }

  async logs(cursor: number): Promise<LogsResponse> {
    const text: string = await this.request('/api/v1/logs?cursor=' + cursor, http.RequestMethod.GET);
    return JSON.parse(text) as LogsResponse;
  }

  /** Gate 14G：真正清空服务端 500 条全局循环日志（Web 与 App 共用同一接口）。 */
  async clearLogs(): Promise<LogsResponse> {
    const text: string = await this.request('/api/v1/logs/clear', http.RequestMethod.POST, '{}');
    return JSON.parse(text) as LogsResponse;
  }

  async unbind(): Promise<void> {
    try {
      await this.request('/api/v1/unbind', http.RequestMethod.POST, '{}');
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'unbind failed: %{public}s', Redactor.clean(String(error)));
    }
  }

  /** 顶部看板：隧道 / 在线 / 并行 / 当前操作 / 总开关 / 地块。 */
  async metrics(): Promise<Metrics> {
    const text: string = await this.request('/api/v1/metrics', http.RequestMethod.GET);
    return Metrics.normalize(JSON.parse(text) as Metrics);
  }

  /** 作物清单：来自 /api/v1/farm/schema（真实 13 种 + 自定义）。 */
  async farmSchema(): Promise<FarmSchema> {
    const text: string = await this.request('/api/v1/farm/schema', http.RequestMethod.GET);
    const parsed: FarmSchema = JSON.parse(text) as FarmSchema;
    const safe: FarmSchema = new FarmSchema();
    const crops = parsed.crops === undefined || parsed.crops === null ? [] : parsed.crops;
    for (const item of crops) {
      const choice: CropChoice = new CropChoice();
      choice.name = item.name === undefined || item.name === null ? '' : String(item.name);
      choice.minutes = Number(item.minutes || 0);
      choice.template = item.template === undefined || item.template === null ? '' : String(item.template);
      choice.crop_code = item.crop_code === undefined || item.crop_code === null ? '' : String(item.crop_code);
      choice.unlocked = item.unlocked === true;
      safe.crops.push(choice);
    }
    safe.custom = parsed.custom === undefined || parsed.custom === null ? '自定义作物' : String(parsed.custom);
    return safe;
  }

  /** 读模块配置。 */
  async moduleConfig(module: string): Promise<ModuleConfig> {
    const text: string = await this.request('/api/v1/config/' + module, http.RequestMethod.GET);
    const parsed: ModuleConfigResponse = JSON.parse(text) as ModuleConfigResponse;
    return parsed.config;
  }

  /** 读模块配置（完整响应：farm 模块额外带 crops 列表与默认成熟时间）。 */
  async moduleConfigFull(module: string): Promise<ModuleConfigResponse> {
    const text: string = await this.request('/api/v1/config/' + module, http.RequestMethod.GET);
    return JSON.parse(text) as ModuleConfigResponse;
  }

  /** 设备心跳：上报增量统计与本机版本（服务端据此判断是否有新版本可升级）。 */
  async linkPing(onlineSeconds: number, downBytes: number,
    versionCode: number = 0, versionName: string = '', rttMs: number = 0): Promise<void> {
    const sec: number = Math.max(0, Math.min(86400, Math.round(onlineSeconds)));
    const bytes: number = Math.max(0, Math.round(downBytes));
    const payload: PingBody = new PingBody();
    payload.online_seconds = sec;
    payload.down_bytes = bytes;
    payload.app_version_code = Math.max(0, Math.round(versionCode));
    payload.app_version_name = versionName;
    // Gate 7C：上报真实往返耗时，供服务端绘制 Uptime Kuma 风格延迟条
    payload.rtt_ms = Math.max(0, Math.min(60000, Math.round(rttMs)));
    const body: string = JSON.stringify(payload);
    await this.request('/api/v1/link/ping', http.RequestMethod.POST, body);
  }

  /** 测量一次真实往返延迟（毫秒）：调用 link/status 并计时；失败返回 -1。 */
  async pingRtt(): Promise<number> {
    const started: number = Date.now();
    try {
      await this.request('/api/v1/link/status', http.RequestMethod.GET);
    } catch (error) {
      return -1;
    }
    return Math.max(0, Date.now() - started);
  }

  /** 触发服务端把最新客户端推送到本机（两段式异步安装）。 */
  async pushUpgrade(): Promise<UpgradePushResponse> {
    const text: string = await this.request('/api/v1/app/upgrade/push',
      http.RequestMethod.POST, '{}');
    return JSON.parse(text) as UpgradePushResponse;
  }

  /** 写模块配置。409 时抛带 current 的错误，由 UI 提示并刷新。 */
  async saveModuleConfig(module: string, value: FarmConfig, revision: number): Promise<ModuleConfig> {
    const body: string = JSON.stringify({
      value: value,
      expected_revision: revision,
      source: 'app',
      client_id: this.clientId,
    });
    const text: string = await this.request('/api/v1/config/' + module, http.RequestMethod.PUT, body);
    const parsed: ModuleConfigResponse = JSON.parse(text) as ModuleConfigResponse;
    return parsed.config;
  }

  /** Gate 24B：切换种植策略（与 Web /app/farm 同一接口 PUT /api/v1/twin/policy）。 */
  async updatePolicyMode(mode: string): Promise<void> {
    const body: string = JSON.stringify({ mode: mode });
    await this.request('/api/v1/twin/policy', http.RequestMethod.PUT, body);
  }

  /** Gate 24B：farm 模块局部字段保存（服务端字段级合并，不覆盖其他种植参数）。 */
  async patchFarmFields(options: FarmPatchOptions): Promise<ModuleConfig> {
    const body: string = JSON.stringify({
      value: options,
      source: 'app',
      client_id: this.clientId,
    });
    const text: string = await this.request('/api/v1/config/farm', http.RequestMethod.PUT, body);
    const parsed: ModuleConfigResponse = JSON.parse(text) as ModuleConfigResponse;
    return parsed.config;
  }

  /** Gate 24B：自动好友采集开关（与 Web /app/collect 同一接口 PATCH /api/v1/collect/config）。 */
  async patchCollectEnabled(enabled: boolean): Promise<void> {
    const body: string = JSON.stringify({ enabled: enabled });
    await this.request('/api/v1/collect/config', http.RequestMethod.PATCH, body);
  }

  /** Gate 24B：单作物循环候选（仅返回 tag=unlocked 的由 FarmTab 过滤使用）。 */

  /**
   * 前台长轮询事件（Gate 7B）：有变更立即返回，否则服务端挂起至多 timeout 秒。
   * 必须在 AppLifecycle 前台期间调用，切后台立即停止。
   */
  async pollEvents(sinceRev: number, timeoutSec: number = 25): Promise<EventPollResponse> {
    const text: string = await this.request(
      '/api/v1/events/poll?since_rev=' + sinceRev + '&timeout=' + timeoutSec,
      http.RequestMethod.GET);
    return JSON.parse(text) as EventPollResponse;
  }

  /** 一键重置隧道凭证（旧 tunnel_token 立即作废）。 */
  async resetTunnelToken(): Promise<string> {
    const text: string = await this.request('/api/v1/link/reset-token',
      http.RequestMethod.POST, '{}');
    const parsed: ResetTokenResponse = JSON.parse(text) as ResetTokenResponse;
    return parsed.tunnel_token;
  }

  sseUrl(cursor: number): string {
    return this.base + '/api/v1/logs/stream?cursor=' + cursor;
  }

  authHeader(): string {
    return this.token.length > 0 ? 'Bearer ' + this.token : '';
  }
}
