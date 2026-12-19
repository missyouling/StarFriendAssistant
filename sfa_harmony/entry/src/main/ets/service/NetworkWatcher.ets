import { connection } from '@kit.NetworkKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';

const TAG: string = 'SfaNetwork';
const DOMAIN: number = 0x0001;

/**
 * 监听网络切换（Wi-Fi ↔ 5G）。
 *
 * frpc 自身的心跳（10s/30s）只能发现"死连接"；切网后旧 TCP 句柄仍占着，
 * 必须显式重启才能立刻恢复，因此这里只负责"通知"，重连策略交给调用方。
 *
 * Gate 10D：netAvailable / netCapabilitiesChange 携带可用性回调，
 * 供 TunnelWatchdog 做 2 秒防抖静默重连；网络不可用时不触发。
 */
export class NetworkWatcher {
  private static listener: connection.NetConnection | null = null;

  private static available(): boolean {
    try {
      return connection.hasDefaultNetSync();
    } catch (error) {
      return true;
    }
  }

  static start(onChange: (available: boolean) => void): void {
    if (NetworkWatcher.listener !== null) {
      return;
    }
    const net: connection.NetConnection = connection.createNetConnection();
    net.on('netAvailable', () => {
      hilog.info(DOMAIN, TAG, 'network available');
      onChange(true);
    });
    net.on('netLost', () => {
      hilog.info(DOMAIN, TAG, 'network lost');
      onChange(false);
    });
    net.on('netCapabilitiesChange', () => {
      onChange(NetworkWatcher.available());
    });
    try {
      net.register((error) => {
        if (error) {
          hilog.warn(DOMAIN, TAG, 'register failed: %{public}s', Redactor.clean(String(error)));
        }
      });
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'register throw: %{public}s', Redactor.clean(String(error)));
    }
    NetworkWatcher.listener = net;
  }

  static stop(): void {
    if (NetworkWatcher.listener === null) {
      return;
    }
    try {
      NetworkWatcher.listener.unregister((error) => {
        if (error) {
          hilog.warn(DOMAIN, TAG, 'unregister failed');
        }
      });
    } catch (error) {
      // 已注销时忽略
    }
    NetworkWatcher.listener = null;
  }
}
