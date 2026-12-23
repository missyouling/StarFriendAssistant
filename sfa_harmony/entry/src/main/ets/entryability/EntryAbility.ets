import { AbilityConstant, UIAbility, Want } from '@kit.AbilityKit';
import { KeyboardAvoidMode, window } from '@kit.ArkUI';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { AppLifecycle } from '../service/AppLifecycle';
import { ChatNotifier } from '../service/ChatNotifier';

const TAG: string = 'SfaEntry';
const DOMAIN: number = 0x0001;
/** Gate 12C：与 resources/base/element/color.json 的 start_window_background 同值。 */
const START_WINDOW_BG: string = '#0B0B0D';

export default class EntryAbility extends UIAbility {
  onCreate(want: Want, launchParam: AbilityConstant.LaunchParam): void {
    hilog.info(DOMAIN, TAG, 'onCreate');
    // Gate 15A：点击聊天通知拉起时，记录待打开的会话（由 Index / ChatTab 消费）
    ChatNotifier.dispatchWant(want);
  }

  /** Gate 15A：App 已在运行时点击聊天通知（热启动），同样把目标会话写入 AppStorage。 */
  onNewWant(want: Want, launchParam: AbilityConstant.LaunchParam): void {
    hilog.info(DOMAIN, TAG, 'onNewWant');
    ChatNotifier.dispatchWant(want);
  }

  onWindowStageCreate(windowStage: window.WindowStage): void {
    // Gate 12C/13D：首帧前先把窗口底色对齐启动窗底色（#0B0B0D，与星穹温室 canvas 同色），
    // 并绝不在 onWindowStageCreate 里做任何同步阻塞操作 —— 冷启动时从启动窗图标平滑
    // 过渡到首屏，不再出现「方块渐变」或白底闪屏。
    try {
      const mainWindow: window.Window = windowStage.getMainWindowSync();
      mainWindow.setWindowBackgroundColor(START_WINDOW_BG);
      // Gate 15B：系统状态栏 / 导航条文字反色同步（冷启动默认暗夜深色主题：白字）
      mainWindow.setWindowSystemBarProperties({
        statusBarColor: START_WINDOW_BG,
        statusBarContentColor: '#FFFFFF',
        navigationBarColor: START_WINDOW_BG,
        navigationBarContentColor: '#FFFFFF',
      }).catch((error: Object) => {
        hilog.warn(DOMAIN, TAG, 'setWindowSystemBarProperties skipped: %{public}s', String(error));
      });
      // Gate 16B：软键盘弹起时压缩页面高度（RESIZE）而不是顶飞固定顶栏，聊天列表自动锚定底部
      mainWindow.getUIContext().setKeyboardAvoidMode(KeyboardAvoidMode.RESIZE);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'setWindowSystemBarProperties skipped: %{public}s', String(error));
    }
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
