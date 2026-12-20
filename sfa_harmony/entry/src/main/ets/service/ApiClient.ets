import { http } from '@kit.NetworkKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';
import { Credential } from './Credential';
import {
  ClaimResult, EventPollResponse, FarmConfig, FarmSchema, LinkStatus, LogsResponse, Metrics,
  ModuleConfig, ModuleConfigResponse, PingBody, ResetTokenResponse, TaskResponse, TunnelParams,
  UpgradePushResponse,
} from '../model/Models';

const TAG: string = 'SfaApi';
const DOMAIN: number = 0x0001;
const DEFAULT_BASE: string = 'https://sky.mozuiapp.com';
const TIMEOUT_MS: number = 15000;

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

  private async request(
    path: string,
    method: http.RequestMethod,
    body?: string,
    acceptSse: boolean = false,
  ): Promise<string> {
    // Gate 8C 热修（0.2.5）：在请求真正发出前固定本次请求所属的鉴权世代与 token。
    // 响应回来时若当前世代/token 已变化，说明这是重绑前的过期在途请求。
    const reqEpoch: number = Credential.currentAuthEpoch();
    const reqToken: string = this.token;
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
        if (response.responseCode === 401 && text.indexOf('KICKED_OUT') >= 0) {
          const epochStale: boolean = reqEpoch !== Credential.currentAuthEpoch();
          const tokenStale: boolean = reqToken.length === 0
            || reqToken !== Credential.latestToken();
          if (epochStale || tokenStale) {
            throw new Error('STALE_AUTH');
          }
          throw new Error('KICKED_OUT');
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
    return parsed;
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
