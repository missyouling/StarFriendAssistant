import { abilityAccessCtrl, common, Permissions, wantAgent, WantAgent } from '@kit.AbilityKit';
import { backgroundTaskManager } from '@kit.BackgroundTasksKit';
import { audio } from '@kit.AudioKit';
import { avSession } from '@kit.AVSessionKit';
import { geoLocationManager } from '@kit.LocationKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';

const TAG: string = 'SfaKeepAlive';
const DOMAIN: number = 0x0001;

/** 8000Hz 单声道 S16LE：最低功耗组合，同时避开系统对高采样率的额外开销。 */
const SAMPLE_RATE: number = 8000;
/** 单次写入 2 秒音频，降低回调频率（省电关键）。 */
const BUFFER_SECONDS: number = 2;
/** 极小非零底噪，避免全零 PCM 被系统判定为无效播放而冻结长时任务。 */
const DITHER_AMPLITUDE: number = 1;
const VOLUME: number = 0.001;
/** 定位保活：极低频上报（秒），仅维持 LOCATION 长时任务活跃，不上报坐标。 */
const LOCATION_INTERVAL_SECONDS: number = 10;
const MODE_AUDIO: string = 'audio';
const MODE_LOCATION: string = 'location';

export enum KeepAliveState {
  OFF = 'OFF',
  STARTING = 'STARTING',
  ACTIVE = 'ACTIVE',
  FAILED = 'FAILED',
}

/** 保活状态对外可见，禁止静默吞错。 */
export class KeepAliveStatus {
  state: KeepAliveState = KeepAliveState.OFF;
  detail: string = '';
  mode: string = '';
}

/**
 * 后台保活（Gate 8D 双模式）：
 *  - audio（默认）：恢复 Gate 5 验证过的 AVSession + AUDIO_PLAYBACK 长时任务 + 8kHz ±1 底噪流。
 *    Gate 6B/8A 引入的 AudioSessionManager 混音并发（concurrency 混音）会让鸿蒙 RMS
 *    把本流判成非活跃焦点流，退后台/锁屏后冻结进程导致隧道断联；Gate 8D 彻底移除该路径，
 *    音频模式严格回到默认焦点活跃播放（来电/语音打断后自动恢复）。
 *  - location：动态申请定位权限 → 注册极低频省电定位监听（只维持长时任务活跃，
 *    不读取、不记录、不上报任何坐标）→ BackgroundMode.LOCATION 长时任务；
 *    不占用音频焦点、不打断手机视频/音乐。
 *
 * 注意顺序：音频模式必须先建立 AVSession 并置 PLAYBACK_STATE_PLAY，再申请长时任务，
 * 最后启动 AudioRenderer；定位模式先启动定位监听，再申请 LOCATION 长时任务。
 */
export class KeepAlive {
  private static status: KeepAliveStatus = new KeepAliveStatus();
  private static mode: string = MODE_AUDIO;
  private static activeMode: string = '';
  private static renderer: audio.AudioRenderer | null = null;
  private static session: avSession.AVSession | null = null;
  private static context: common.UIAbilityContext | null = null;
  private static writeTimer: number = -1;
  private static buffer: ArrayBuffer = new ArrayBuffer(0);
  private static locationListening: boolean = false;

  static current(): KeepAliveStatus {
    return KeepAlive.status;
  }

  /** 当前选定的保活模式（audio / location），由设置页持久化后在 Index 初始化。 */
  static getMode(): string {
    return KeepAlive.mode;
  }

  static setMode(mode: string): void {
    KeepAlive.mode = mode === MODE_LOCATION ? MODE_LOCATION : MODE_AUDIO;
  }

  private static set(state: KeepAliveState, detail: string): void {
    KeepAlive.status = new KeepAliveStatus();
    KeepAlive.status.state = state;
    KeepAlive.status.detail = detail;
    KeepAlive.status.mode = KeepAlive.activeMode.length > 0 ? KeepAlive.activeMode : KeepAlive.mode;
    hilog.info(DOMAIN, TAG, 'state=%{public}s mode=%{public}s detail=%{public}s',
      state, KeepAlive.status.mode, detail);
  }

  /**
   * 启动保活。mode 为空时使用 KeepAlive.mode（与设置页持久化的保活方式一致）；
   * 若当前已有另一种模式在运行，会先完整停止旧模式再按新方式平滑重启。
   */
  static async start(context: common.UIAbilityContext, mode: string = ''): Promise<KeepAliveStatus> {
    const target: string = (mode.length > 0 ? mode : KeepAlive.mode) === MODE_LOCATION
      ? MODE_LOCATION : MODE_AUDIO;
    if (KeepAlive.status.state === KeepAliveState.ACTIVE && KeepAlive.activeMode === target) {
      return KeepAlive.status;
    }
    if (KeepAlive.activeMode.length > 0 || KeepAlive.renderer !== null || KeepAlive.session !== null
      || KeepAlive.locationListening) {
      await KeepAlive.stop(context);
    }
    KeepAlive.mode = target;
    KeepAlive.context = context;
    KeepAlive.activeMode = target;
    if (target === MODE_LOCATION) {
      return KeepAlive.startLocation(context);
    }
    return KeepAlive.startAudio(context);
  }

  // ---------------------------------------------------------------- 音频保活（Gate 5 稳定路径）
  private static async startAudio(context: common.UIAbilityContext): Promise<KeepAliveStatus> {
    KeepAlive.set(KeepAliveState.STARTING, '正在激活音频保活');

    // 步骤 1：AVSession 先就位（系统据此判断"确实在播放"）
    try {
      await KeepAlive.ensureSession(context);
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, 'AVSession 失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    // 步骤 2：申请 AUDIO_PLAYBACK 长时任务
    try {
      await KeepAlive.requestContinuousTask(context, backgroundTaskManager.BackgroundMode.AUDIO_PLAYBACK);
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, '长时任务申请失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    // 步骤 3：最后启动 8kHz ±1 底噪渲染
    try {
      await KeepAlive.startRenderer();
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, 'AudioRenderer 失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    KeepAlive.set(KeepAliveState.ACTIVE, '已激活（8kHz 音频保活）');
    return KeepAlive.status;
  }

  private static async ensureSession(context: common.UIAbilityContext): Promise<void> {
    if (KeepAlive.session !== null) {
      return;
    }
    const session: avSession.AVSession = await avSession.createAVSession(context, 'sfa_keepalive', 'audio');
    await session.setAVMetadata({
      assetId: 'sfa-tunnel-keepalive',
      title: '星友助手',
      artist: '隧道保活中',
      album: 'sfa',
    });
    await session.setAVPlaybackState({
      state: avSession.PlaybackState.PLAYBACK_STATE_PLAY,
      speed: 1.0,
      position: { elapsedTime: 0, updateTime: Date.now() },
    });
    await session.activate();
    KeepAlive.session = session;
  }

  private static async requestContinuousTask(
    context: common.UIAbilityContext,
    mode: backgroundTaskManager.BackgroundMode,
  ): Promise<void> {
    const agent: WantAgent = await wantAgent.getWantAgent({
      wants: [{
        bundleName: context.abilityInfo.bundleName,
        abilityName: context.abilityInfo.name,
      }],
      actionType: wantAgent.OperationType.START_ABILITY,
      requestCode: 0,
      actionFlags: [wantAgent.WantAgentFlags.UPDATE_PRESENT_FLAG],
    });
    await backgroundTaskManager.startBackgroundRunning(context, mode, agent);
  }

  private static async startRenderer(): Promise<void> {
    if (KeepAlive.renderer !== null) {
      return;
    }
    const streamInfo: audio.AudioStreamInfo = {
      samplingRate: audio.AudioSamplingRate.SAMPLE_RATE_8000,
      channels: audio.AudioChannel.CHANNEL_1,
      sampleFormat: audio.AudioSampleFormat.SAMPLE_FORMAT_S16LE,
      encodingType: audio.AudioEncodingType.ENCODING_TYPE_RAW,
    };
    const rendererInfo: audio.AudioRendererInfo = {
      usage: audio.StreamUsage.STREAM_USAGE_MUSIC,
      rendererFlags: 0,
    };
    const renderer: audio.AudioRenderer = await audio.createAudioRenderer({
      streamInfo: streamInfo,
      rendererInfo: rendererInfo,
    });
    await renderer.setVolume(VOLUME);
    await renderer.start();

    // 打断恢复：来电/语音结束后必须重新 start 并刷新 AVSession，
    // 否则长时任务会因"无真实播放"被系统撤销。
    renderer.on('audioInterrupt', (event: audio.InterruptEvent) => {
      hilog.info(DOMAIN, TAG, 'interrupt type=%{public}d', event.forceType);
      KeepAlive.recoverAfterInterrupt();
    });

    KeepAlive.renderer = renderer;
    KeepAlive.buildBuffer();
    KeepAlive.scheduleWrite();
  }

  /** 预生成底噪缓冲：极小非零值，人耳无感但不会被判定为静音。 */
  private static buildBuffer(): void {
    const frames: number = SAMPLE_RATE * BUFFER_SECONDS;
    const buffer: ArrayBuffer = new ArrayBuffer(frames * 2);
    const view: Int16Array = new Int16Array(buffer);
    for (let i = 0; i < frames; i++) {
      // 交替 ±1，构成极微弱底噪；全零会被部分系统当作无效播放
      view[i] = (i % 2 === 0) ? DITHER_AMPLITUDE : -DITHER_AMPLITUDE;
    }
    KeepAlive.buffer = buffer;
  }

  /** 循环写入：间隔等于缓冲时长，最大化降低 CPU 唤醒次数。 */
  private static scheduleWrite(): void {
    if (KeepAlive.writeTimer >= 0) {
      clearInterval(KeepAlive.writeTimer);
    }
    KeepAlive.writeTimer = setInterval(async () => {
      const renderer: audio.AudioRenderer | null = KeepAlive.renderer;
      if (renderer === null) {
        return;
      }
      try {
        await renderer.write(KeepAlive.buffer);
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'write failed: %{public}s', Redactor.clean((error as Error).message));
      }
    }, BUFFER_SECONDS * 1000 - 200);
  }

  private static async recoverAfterInterrupt(): Promise<void> {
    if (KeepAlive.activeMode !== MODE_AUDIO) {
      return;
    }
    try {
      const renderer: audio.AudioRenderer | null = KeepAlive.renderer;
      if (renderer !== null) {
        await renderer.start();
      }
      if (KeepAlive.session !== null) {
        await KeepAlive.session.setAVPlaybackState({
          state: avSession.PlaybackState.PLAYBACK_STATE_PLAY,
          speed: 1.0,
          position: { elapsedTime: 0, updateTime: Date.now() },
        });
        await KeepAlive.session.activate();
      }
      if (KeepAlive.context !== null) {
        await KeepAlive.requestContinuousTask(
          KeepAlive.context, backgroundTaskManager.BackgroundMode.AUDIO_PLAYBACK);
      }
      KeepAlive.set(KeepAliveState.ACTIVE, '已从打断中恢复');
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, '打断恢复失败：' + Redactor.clean((error as Error).message));
    }
  }

  // ---------------------------------------------------------------- 定位长任务保活
  private static async requestLocationPermissions(context: common.UIAbilityContext): Promise<boolean> {
    const manager: abilityAccessCtrl.AtManager = abilityAccessCtrl.createAtManager();
    const foreground: Permissions[] = [
      'ohos.permission.APPROXIMATELY_LOCATION',
      'ohos.permission.LOCATION',
    ];
    const foregroundResult = await manager.requestPermissionsFromUser(context, foreground);
    let foregroundGranted: boolean = false;
    for (let i = 0; i < foregroundResult.authResults.length; i++) {
      if (foregroundResult.authResults[i] === 0) {
        foregroundGranted = true;
      }
    }
    if (!foregroundGranted) {
      return false;
    }
    const background: Permissions[] = ['ohos.permission.LOCATION_IN_BACKGROUND'];
    const backgroundResult = await manager.requestPermissionsFromUser(context, background);
    for (let i = 0; i < backgroundResult.authResults.length; i++) {
      if (backgroundResult.authResults[i] === 0) {
        return true;
      }
    }
    return false;
  }

  private static stopLocationListener(): void {
    if (!KeepAlive.locationListening) {
      return;
    }
    KeepAlive.locationListening = false;
    try {
      geoLocationManager.off('locationChange');
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'off locationChange failed: %{public}s',
        Redactor.clean((error as Error).message));
    }
  }

  private static async startLocation(context: common.UIAbilityContext): Promise<KeepAliveStatus> {
    KeepAlive.set(KeepAliveState.STARTING, '正在申请定位权限与定位保活');
    try {
      const granted: boolean = await KeepAlive.requestLocationPermissions(context);
      if (!granted) {
        KeepAlive.set(KeepAliveState.FAILED, '定位权限未授予，无法启用定位保活');
        return KeepAlive.status;
      }
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, '定位权限申请失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    try {
      const request: geoLocationManager.ContinuousLocationRequest = {
        interval: LOCATION_INTERVAL_SECONDS,
        locationScenario: geoLocationManager.PowerConsumptionScenario.LOW_POWER_CONSUMPTION,
      };
      // 仅用于维持 LOCATION 长时任务处于"正在使用定位"状态；
      // 回调内不读取、不记录、不上报任何坐标，系统回调值直接丢弃。
      const listener = (_location: geoLocationManager.Location): void => {
      };
      geoLocationManager.on('locationChange', request, listener);
      KeepAlive.locationListening = true;
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, '定位监听启动失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    try {
      await KeepAlive.requestContinuousTask(context, backgroundTaskManager.BackgroundMode.LOCATION);
    } catch (error) {
      KeepAlive.stopLocationListener();
      KeepAlive.set(KeepAliveState.FAILED, '定位长时任务申请失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    KeepAlive.set(KeepAliveState.ACTIVE, '已激活（定位长时任务 · 不打断视频）');
    return KeepAlive.status;
  }

  static async stop(context: common.UIAbilityContext): Promise<void> {
    if (KeepAlive.writeTimer >= 0) {
      clearInterval(KeepAlive.writeTimer);
      KeepAlive.writeTimer = -1;
    }
    // 立即注销定位监听：绝不在停止后继续持有定位（也避免系统判定持续使用定位）。
    KeepAlive.stopLocationListener();
    try {
      if (KeepAlive.renderer !== null) {
        await KeepAlive.renderer.stop();
        await KeepAlive.renderer.release();
        KeepAlive.renderer = null;
      }
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'renderer stop failed');
    }
    try {
      if (KeepAlive.session !== null) {
        await KeepAlive.session.destroy();
        KeepAlive.session = null;
      }
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'session destroy failed');
    }
    try {
      await backgroundTaskManager.stopBackgroundRunning(context);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'stopBackgroundRunning failed');
    }
    KeepAlive.activeMode = '';
    KeepAlive.set(KeepAliveState.OFF, '已关闭');
  }
}
