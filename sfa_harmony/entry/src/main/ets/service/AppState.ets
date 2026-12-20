import { Metrics } from '../model/Models';

/**
 * Gate 12B：App 级共享状态源（基于 AppStorage 单例）。
 *
 * 为什么必须收口：ConnectTab 与 FarmTab 在切 Tab 时会被重建，组件内 @State 全部复位成
 * 默认值（tunnelOnline=false / taskRunning=false），于是出现「连接 ↔ 种植」来回切换时
 * 徽标与开关「关→开 / 红→绿」反复闪跳。这里把运行态关键字段统一放进 AppStorage，
 * 由唯一轮询者更新，两个页面用 @StorageProp 直接绑定，切页不再复位。
 *
 * 字段：
 *  - sfa_tunnel_online   隧道在线（服务端权威 tunnel_online）
 *  - sfa_task_running    自动种植运行中（服务端 task.running）
 *  - sfa_desired_running 用户期望运行（desired_running）
 *  - sfa_resume_waiting  期望运行但隧道离线/等待恢复
 *  - sfa_metrics_rev     指标版本号（每次轮询 +1，触发绑定方重算派生文案）
 *  - sfa_metrics_json    最新 metrics 快照（JSON 字符串，避免跨页各自请求）
 */
export const KEY_TUNNEL_ONLINE: string = 'sfa_tunnel_online';
export const KEY_TASK_RUNNING: string = 'sfa_task_running';
export const KEY_DESIRED_RUNNING: string = 'sfa_desired_running';
export const KEY_RESUME_WAITING: string = 'sfa_resume_waiting';
export const KEY_METRICS_REV: string = 'sfa_metrics_rev';
export const KEY_METRICS_JSON: string = 'sfa_metrics_json';

export class AppState {
  /** 初始化默认值（仅首次启动调用，避免切页时覆盖已有值）。 */
  static ensureDefaults(): void {
    if (AppStorage.has(KEY_TUNNEL_ONLINE) === false) {
      AppStorage.setOrCreate(KEY_TUNNEL_ONLINE, false);
    }
    if (AppStorage.has(KEY_TASK_RUNNING) === false) {
      AppStorage.setOrCreate(KEY_TASK_RUNNING, false);
    }
    if (AppStorage.has(KEY_DESIRED_RUNNING) === false) {
      AppStorage.setOrCreate(KEY_DESIRED_RUNNING, false);
    }
    if (AppStorage.has(KEY_RESUME_WAITING) === false) {
      AppStorage.setOrCreate(KEY_RESUME_WAITING, false);
    }
    if (AppStorage.has(KEY_METRICS_REV) === false) {
      AppStorage.setOrCreate(KEY_METRICS_REV, 0);
    }
    if (AppStorage.has(KEY_METRICS_JSON) === false) {
      AppStorage.setOrCreate(KEY_METRICS_JSON, '');
    }
  }

  /** 由唯一轮询者写入最新 metrics，并同步派生布尔态。 */
  static publishMetrics(metrics: Metrics): void {
    AppState.ensureDefaults();
    AppStorage.setOrCreate(KEY_TUNNEL_ONLINE, metrics.tunnel_online === true);
    const running: boolean = metrics.task !== undefined && metrics.task !== null
      ? metrics.task.running === true : false;
    AppStorage.setOrCreate(KEY_TASK_RUNNING, running);
    AppStorage.setOrCreate(KEY_DESIRED_RUNNING, metrics.desired_running === true);
    AppStorage.setOrCreate(KEY_RESUME_WAITING, metrics.resume_waiting === true);
    try {
      AppStorage.setOrCreate(KEY_METRICS_JSON, JSON.stringify(metrics));
    } catch (error) {
      // 序列化失败保留旧快照，不影响布尔态
    }
    const rev: number = AppStorage.get<number>(KEY_METRICS_REV) ?? 0;
    AppStorage.setOrCreate(KEY_METRICS_REV, rev + 1);
  }

  /** 乐观更新运行态（用户点击启停开关时立即反映，防抖锁结束后由轮询校正）。 */
  static optimisticRunning(running: boolean): void {
    AppState.ensureDefaults();
    AppStorage.setOrCreate(KEY_TASK_RUNNING, running);
  }

  /** 乐观更新隧道在线（本地隧道相位变化时使用）。 */
  static setTunnelOnline(online: boolean): void {
    AppState.ensureDefaults();
    AppStorage.setOrCreate(KEY_TUNNEL_ONLINE, online);
  }

  /** 读取最新 metrics 快照（无快照返回 null）。 */
  static latestMetrics(): Metrics | null {
    const raw: string = AppStorage.get<string>(KEY_METRICS_JSON) ?? '';
    if (raw.length === 0) {
      return null;
    }
    try {
      return Metrics.normalize(JSON.parse(raw) as Metrics);
    } catch (error) {
      return null;
    }
  }
}
