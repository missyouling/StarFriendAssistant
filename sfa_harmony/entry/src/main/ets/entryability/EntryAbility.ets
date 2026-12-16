import { AbilityConstant, UIAbility, Want } from '@kit.AbilityKit';
import { window } from '@kit.ArkUI';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { AppLifecycle } from '../service/AppLifecycle';

const TAG: string = 'SfaEntry';
const DOMAIN: number = 0x0001;

export default class EntryAbility extends UIAbility {
  onCreate(want: Want, launchParam: AbilityConstant.LaunchParam): void {
    hilog.info(DOMAIN, TAG, 'onCreate');
  }

  onWindowStageCreate(windowStage: window.WindowStage): void {
    windowStage.loadContent('pages/Index', (err) => {
      if (err.code) {
        hilog.error(DOMAIN, TAG, 'loadContent failed: %{public}s', err.message);
      }
    });
  }

  onForeground(): void {
    // 回前台：立刻恢复轮询并主动同步一次，避免看到过期状态
    AppLifecycle.notify(true);
  }

  onBackground(): void {
    // 切后台/息屏：停掉全部 UI 轮询，这是省电的关键一步。
    // 注意：这里绝不能停隧道，隧道靠长时任务维持。
    AppLifecycle.notify(false);
  }
}
