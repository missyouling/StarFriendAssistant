import { TunnelPhase } from '../model/Models';
import { KeepAliveState } from './KeepAlive';

/**
 * 全局运行态（单一真相源）。
 *
 * 为什么必须提到这里：ConnectTab 在切 Tab 时会被重建，组件内 @State 全部复位，
 * 但隧道进程仍在跑 —— 于是出现「主卡片说连接正常、三栏说未启动」的分裂。
 * 把 bound / localPhase / serverOnline / keepAlive 提升到全局单例后，
 * 任何页面重建都能立刻读到真实状态。
 */
export class RuntimeState {
  private static instance: RuntimeState = new RuntimeState();

  static get(): RuntimeState {
    return RuntimeState.instance;
  }

  /** 是否已绑定设备（AssetStore 有 token + tunnel）。 */
  bound: boolean = false;
  /** 本地隧道真实相位，来自 frpcbridge.status()。 */
  localPhase: TunnelPhase = TunnelPhase.STOPPED;
  /** 服务端是否在线，来自 /api/v1/link/status。 */
  serverOnline: boolean = false;
  /** 保活是否已激活。 */
  keepAlive: KeepAliveState = KeepAliveState.OFF;
  /** 保活失败原因（仅失败时有值）。 */
  keepAliveDetail: string = '';
  /** 最近一次操作提示。 */
  notice: string = '';
  /** 最近一次错误（启动链路任一步失败）。 */
  error: string = '';
  /** 状态版本号：每次变更 +1，用于触发订阅者刷新。 */
  revision: number = 0;

  /** 是否处于健康态（三条件同时满足）。 */
  healthy(): boolean {
    return this.bound
      && this.localPhase === TunnelPhase.RUNNING
      && this.serverOnline;
  }

  /** 统一写入并递增版本号，避免各处散落赋值导致漏刷新。 */
  update(mutate: (state: RuntimeState) => void): void {
    mutate(this);
    this.revision += 1;
  }

  /** 从原生层回读真实相位，保证任何页面重建后都能自愈。 */
  syncFromNative(phase: TunnelPhase): void {
    this.localPhase = phase;
    this.revision += 1;
  }
}
