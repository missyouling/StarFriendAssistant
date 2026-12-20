import { asset } from '@kit.AssetStoreKit';
import { util } from '@kit.ArkTS';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';
import { TunnelParams } from '../model/Models';

const TAG: string = 'SfaCredential';
const DOMAIN: number = 0x0001;
const ALIAS_TOKEN: string = 'sfa.device_token';
const ALIAS_TUNNEL: string = 'sfa.tunnel';

/**
 * 凭据存储：device_token 与 tunnel 参数走 AssetStore（系统级加密）。
 *
 * 为什么不用 preferences：这两项含 secret，落盘必须是加密的；
 * AssetStore 由系统托管密钥，App 被卸载即清除，符合最小暴露原则。
 */
export class Credential {
  /**
   * 鉴权世代（Gate 8C 热修 0.2.5）：每次保存新凭证、清空凭证或发起重新扫码前
   * 单调 +1。ApiClient 在请求发起时记录世代，401 KICKED_OUT 返回时若世代已变，
   * 说明是扫码前的过期在途请求，静默丢弃，绝不清空刚保存的新凭据。
   */
  private static authEpoch: number = 0;
  /** 进程内最新凭据镜像，供 ApiClient 二次校验在途请求的 token 是否仍为当前凭证。 */
  private static tokenCache: string = '';
  /**
   * Gate 12A：进程内隧道参数镜像（首次从 AssetStore 读入后缓存）。
   *
   * 根因回归：v0.2.14 的看门狗每 5 秒 tick 调 healTunnelParams() → hasValidTunnel() →
   * Credential.tunnel() → AssetStore query；锁屏/后台时反复查询加密存储（DEVICE_FIRST_UNLOCKED）
   * 会拖慢/阻塞主线程异步任务，叠加看门狗重启路径形成后台保活失效。
   * 这里把隧道参数缓存到内存，tick / heal 判定全部走内存，不再周期访问 AssetStore。
   */
  private static tunnelCache: TunnelParams | null = null;
  private static tunnelLoaded: boolean = false;
  private static tokenLoaded: boolean = false;

  static currentAuthEpoch(): number {
    return Credential.authEpoch;
  }

  static bumpAuthEpoch(): number {
    Credential.authEpoch += 1;
    return Credential.authEpoch;
  }

  static rememberToken(token: string): void {
    Credential.tokenCache = token;
  }

  static latestToken(): string {
    return Credential.tokenCache;
  }

  private static toUint8(text: string): Uint8Array {
    return new util.TextEncoder().encodeInto(text);
  }

  private static toText(data: Uint8Array): string {
    return util.TextDecoder.create('utf-8').decodeToString(data);
  }

  static async save(token: string, tunnel: TunnelParams): Promise<void> {
    // 先推进世代并刷新内存镜像，再落盘：窗口期内旧在途请求的 401 不会误伤新凭据
    Credential.bumpAuthEpoch();
    Credential.rememberToken(token);
    await Credential.put(ALIAS_TOKEN, token);
    await Credential.put(ALIAS_TUNNEL, JSON.stringify(tunnel));
    Credential.tunnelCache = TunnelParams.normalize(tunnel);
    Credential.tunnelLoaded = true;
  }

  private static async put(alias: string, value: string): Promise<void> {
    // 先删后写：AssetStore 对已存在的 alias 会拒绝重复写入
    await Credential.remove(alias);
    const attr: asset.AssetMap = new Map();
    attr.set(asset.Tag.ALIAS, Credential.toUint8(alias));
    attr.set(asset.Tag.SECRET, Credential.toUint8(value));
    attr.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_FIRST_UNLOCKED);
    try {
      await asset.add(attr);
    } catch (error) {
      hilog.error(DOMAIN, TAG, 'asset add failed: %{public}s', Redactor.clean(String(error)));
      throw error as Error;
    }
  }

  private static async get(alias: string): Promise<string | null> {
    const query: asset.AssetMap = new Map();
    query.set(asset.Tag.ALIAS, Credential.toUint8(alias));
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    try {
      const result: asset.AssetMap[] = await asset.query(query);
      if (result.length === 0) {
        return null;
      }
      const secret: Uint8Array | undefined = result[0].get(asset.Tag.SECRET) as Uint8Array;
      return secret === undefined ? null : Credential.toText(secret);
    } catch (error) {
      // 查不到属于正常态（未绑定），不当作异常刷日志
      return null;
    }
  }

  private static async remove(alias: string): Promise<void> {
    const query: asset.AssetMap = new Map();
    query.set(asset.Tag.ALIAS, Credential.toUint8(alias));
    try {
      await asset.remove(query);
    } catch (error) {
      // 不存在时 remove 会抛，忽略即可
    }
  }

  static async token(): Promise<string | null> {
    // Gate 12A：优先走进程内镜像，避免看门狗 tick 每 5 秒查询 AssetStore；
    // 镜像为空时才回落加密存储（首次启动 / 重绑恢复）。
    if (Credential.tokenCache.length > 0) {
      return Credential.tokenCache;
    }
    if (Credential.tokenLoaded) {
      return null;
    }
    const value: string | null = await Credential.get(ALIAS_TOKEN);
    Credential.tokenLoaded = true;
    if (value !== null && value.length > 0) {
      Credential.tokenCache = value;
    }
    return value;
  }

  static async tunnel(): Promise<TunnelParams | null> {
    // Gate 12A：命中进程内缓存直接返回，避免看门狗 tick / 保活巡检周期性查询 AssetStore
    if (Credential.tunnelLoaded) {
      return Credential.tunnelCache;
    }
    const raw: string | null = await Credential.get(ALIAS_TUNNEL);
    if (raw === null || raw.length === 0) {
      Credential.tunnelCache = null;
      Credential.tunnelLoaded = true;
      return null;
    }
    try {
      // 关键（Gate 7C）：旧版 AssetStore 里的 JSON 缺少 tunnel_token/metadatas，
      // 必须经 normalize 补齐默认值，否则 TunnelBridge.start 访问 .length 直接崩溃。
      const parsed: TunnelParams = TunnelParams.normalize(JSON.parse(raw) as TunnelParams);
      Credential.tunnelCache = parsed;
      Credential.tunnelLoaded = true;
      return parsed;
    } catch (error) {
      Credential.tunnelCache = null;
      Credential.tunnelLoaded = true;
      return null;
    }
  }

  /** Gate 12A：同步读取已缓存的隧道参数（仅内存，绝不触碰 AssetStore）。 */
  static cachedTunnel(): TunnelParams | null {
    return Credential.tunnelLoaded ? Credential.tunnelCache : null;
  }

  static async paired(): Promise<boolean> {
    const token: string | null = await Credential.token();
    const tunnel: TunnelParams | null = await Credential.tunnel();
    return token !== null && token.length > 0 && tunnel !== null;
  }

  /** Gate 10H：本地隧道参数是否完整可用（server/server_port/user/remote_port 均非空）。 */
  static isValidTunnel(tunnel: TunnelParams | null): boolean {
    if (tunnel === null || tunnel === undefined) {
      return false;
    }
    return tunnel.server.length > 0 && tunnel.server_port > 0
      && tunnel.user.length > 0 && tunnel.remote_port > 0;
  }

  /** Gate 10H：读取并校验本地隧道参数是否有效。 */
  static async hasValidTunnel(): Promise<boolean> {
    const tunnel: TunnelParams | null = await Credential.tunnel();
    return Credential.isValidTunnel(tunnel);
  }

  /** Gate 10H：仅更新隧道参数（保留现有 device_token），用于服务端自愈刷新。 */
  static async saveTunnel(tunnel: TunnelParams): Promise<void> {
    await Credential.put(ALIAS_TUNNEL, JSON.stringify(tunnel));
    Credential.tunnelCache = TunnelParams.normalize(tunnel);
    Credential.tunnelLoaded = true;
  }

  static async clear(): Promise<void> {
    // 清空前先推进世代：其他在途请求立即变为过期，不会在清理后再次误判/弹窗
    Credential.bumpAuthEpoch();
    Credential.rememberToken('');
    Credential.tunnelCache = null;
    Credential.tunnelLoaded = false;
    Credential.tokenLoaded = false;
    await Credential.remove(ALIAS_TOKEN);
    await Credential.remove(ALIAS_TUNNEL);
  }
}
