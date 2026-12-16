import { preferences } from '@kit.ArkData';
import { common } from '@kit.AbilityKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';

const TAG: string = 'SfaStorage';
const DOMAIN: number = 0x0001;
const STORE_NAME: string = 'sfa_settings';

/**
 * 设置项存储（非敏感）。
 *
 * 凭据（device_token / tunnel）走 AssetStore，见 Credential.ets；
 * 这里只放 UI 偏好，用 preferences 即可，重启不丢。
 */
export class SettingsStore {
  private static store: preferences.Preferences | null = null;

  static async init(context: common.Context): Promise<void> {
    if (SettingsStore.store !== null) {
      return;
    }
    SettingsStore.store = await preferences.getPreferences(context, STORE_NAME);
  }

  static getString(key: string, fallback: string): string {
    if (SettingsStore.store === null) {
      return fallback;
    }
    const value: preferences.ValueType = SettingsStore.store.getSync(key, fallback);
    return typeof value === 'string' ? value : fallback;
  }

  static getBool(key: string, fallback: boolean): boolean {
    if (SettingsStore.store === null) {
      return fallback;
    }
    const value: preferences.ValueType = SettingsStore.store.getSync(key, fallback);
    return typeof value === 'boolean' ? value : fallback;
  }

  static async put(key: string, value: string | boolean): Promise<void> {
    if (SettingsStore.store === null) {
      return;
    }
    try {
      await SettingsStore.store.put(key, value);
      await SettingsStore.store.flush();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'put failed: %{public}s', Redactor.clean(String(error)));
    }
  }
}
