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
  private static toUint8(text: string): Uint8Array {
    return new util.TextEncoder().encodeInto(text);
  }

  private static toText(data: Uint8Array): string {
    return util.TextDecoder.create('utf-8').decodeToString(data);
  }

  static async save(token: string, tunnel: TunnelParams): Promise<void> {
    await Credential.put(ALIAS_TOKEN, token);
    await Credential.put(ALIAS_TUNNEL, JSON.stringify(tunnel));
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
    return Credential.get(ALIAS_TOKEN);
  }

  static async tunnel(): Promise<TunnelParams | null> {
    const raw: string | null = await Credential.get(ALIAS_TUNNEL);
    if (raw === null || raw.length === 0) {
      return null;
    }
    try {
      // 关键（Gate 7C）：旧版 AssetStore 里的 JSON 缺少 tunnel_token/metadatas，
      // 必须经 normalize 补齐默认值，否则 TunnelBridge.start 访问 .length 直接崩溃。
      return TunnelParams.normalize(JSON.parse(raw) as TunnelParams);
    } catch (error) {
      return null;
    }
  }

  static async paired(): Promise<boolean> {
    const token: string | null = await Credential.token();
    const tunnel: TunnelParams | null = await Credential.tunnel();
    return token !== null && token.length > 0 && tunnel !== null;
  }

  static async clear(): Promise<void> {
    await Credential.remove(ALIAS_TOKEN);
    await Credential.remove(ALIAS_TUNNEL);
  }
}
