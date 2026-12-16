import { hilog } from '@kit.PerformanceAnalysisKit';

const TAG: string = 'SfaLifecycle';
const DOMAIN: number = 0x0001;

/**
 * 前后台状态广播。
 *
 * 为什么需要：后台每 2–10 秒轮询 /api/v1/logs 会持续唤醒 5G 基带，
 * 是息屏耗电的主要来源之一。进入后台必须停掉全部 UI 轮询，
 * 回前台立刻恢复并主动同步一次。
 */
export type LifecycleListener = (foreground: boolean) => void;

export class AppLifecycle {
  private static foreground: boolean = true;
  private static listeners: LifecycleListener[] = [];

  static on(listener: LifecycleListener): void {
    if (!AppLifecycle.listeners.includes(listener)) {
      AppLifecycle.listeners.push(listener);
    }
  }

  static off(listener: LifecycleListener): void {
    AppLifecycle.listeners = AppLifecycle.listeners.filter((item: LifecycleListener) => item !== listener);
  }

  static isForeground(): boolean {
    return AppLifecycle.foreground;
  }

  static notify(foreground: boolean): void {
    AppLifecycle.foreground = foreground;
    hilog.info(DOMAIN, TAG, 'foreground=%{public}s listeners=%{public}d',
      String(foreground), AppLifecycle.listeners.length);
    for (const listener of AppLifecycle.listeners) {
      try {
        listener(foreground);
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'listener failed');
      }
    }
  }
}
