import { backgroundTaskManager } from '@kit.BackgroundTasksKit';
import { audio } from '@kit.AudioKit';
import { avSession } from '@kit.AVSessionKit';
import { wantAgent, WantAgent } from '@kit.AbilityKit';
import { common } from '@kit.AbilityKit';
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
}

/**
 * 后台保活：AVSession + AUDIO_PLAYBACK 长时任务 + 极低功耗静音渲染。
 *
 * 硬约束（缺一不可，顺序也不能错）：
 *  1. module.json5 的 abilities 必须声明 backgroundModes: ["audioPlayback"]；
 *  2. 必须先创建并激活 AVSession 并置 PLAYBACK_STATE_PLAY，再申请长时任务，
 *     最后才启动 AudioRenderer —— 顺序颠倒会被系统判定为"无真实播放"而冻结；
 *  3. 必须监听 audioInterrupt，被打断后自动恢复，否则来电/语音后保活失效；
 *  4. 绝不持有 runningLock：待机功耗会失控；
 *  5. **混音防抢焦点（Gate 6B）**：静音流不能把手机正在播放的视频/音乐踢停 ——
 *      - AudioSessionManager.activateAudioSession({ concurrencyMode: CONCURRENCY_MIX_WITH_OTHERS })；
 *      - renderer.setSilentModeAndMixWithOthers(true)（API 12+，失败安全降级）；
 *      - 被打断时只做自身恢复，绝不向系统抢占媒体焦点。
 */
export class KeepAlive {
  private static status: KeepAliveStatus = new KeepAliveStatus();
  private static renderer: audio.AudioRenderer | null = null;
  private static session: avSession.AVSession | null = null;
  private static sessionManager: audio.AudioSessionManager | null = null;
  /** 是否已成功启用混音并发（用于状态文案与停止时反激活）。 */
  private static mixing: boolean = false;
  private static context: common.UIAbilityContext | null = null;
  private static writeTimer: number = -1;
  private static buffer: ArrayBuffer = new ArrayBuffer(0);

  static current(): KeepAliveStatus {
    return KeepAlive.status;
  }

  private static set(state: KeepAliveState, detail: string): void {
    KeepAlive.status = new KeepAliveStatus();
    KeepAlive.status.state = state;
    KeepAlive.status.detail = detail;
    hilog.info(DOMAIN, TAG, 'state=%{public}s detail=%{public}s', state, detail);
  }

  static async start(context: common.UIAbilityContext): Promise<KeepAliveStatus> {
    if (KeepAlive.status.state === KeepAliveState.ACTIVE) {
      return KeepAlive.status;
    }
    KeepAlive.context = context;
    KeepAlive.set(KeepAliveState.STARTING, '正在激活');

    // 步骤 1：AVSession 先就位（系统据此判断"确实在播放"）
    try {
      await KeepAlive.ensureSession(context);
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, 'AVSession 失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    // 步骤 2：申请长时任务
    try {
      await KeepAlive.requestContinuousTask(context);
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, '长时任务申请失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    // 步骤 3：最后启动渲染（先开启混音并发，再启动静音流，避免抢走视频焦点）
    try {
      await KeepAlive.startRenderer();
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, 'AudioRenderer 失败：' + Redactor.clean((error as Error).message));
      return KeepAlive.status;
    }

    KeepAlive.set(KeepAliveState.ACTIVE,
      KeepAlive.mixing ? '已激活（8kHz 静音 · 混音不打断视频）' : '已激活（8kHz 静音）');
    return KeepAlive.status;
  }

  /**
   * 开启混音并发会话：允许本 App 的静音流与其他媒体（视频/音乐）同时播放，
   * 而不是抢占音频焦点把正在播放的视频踢停。不支持的设备安全降级。
   */
  private static async activateMixSession(): Promise<void> {
    try {
      const manager: audio.AudioSessionManager = audio.getAudioManager().getSessionManager();
      const strategy: audio.AudioSessionStrategy = {
        concurrencyMode: audio.AudioConcurrencyMode.CONCURRENCY_MIX_WITH_OTHERS,
      };
      await manager.activateAudioSession(strategy);
      KeepAlive.sessionManager = manager;
      KeepAlive.mixing = true;
      hilog.info(DOMAIN, TAG, 'audio session mix-with-others activated');
    } catch (error) {
      // 旧设备/旧系统不支持时降级为默认会话；setSilentModeAndMixWithOthers 仍会尝试
      KeepAlive.mixing = false;
      hilog.warn(DOMAIN, TAG, 'mix session unavailable: %{public}s',
        Redactor.clean((error as Error).message));
    }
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

  private static async requestContinuousTask(context: common.UIAbilityContext): Promise<void> {
    const agent: WantAgent = await wantAgent.getWantAgent({
      wants: [{
        bundleName: context.abilityInfo.bundleName,
        abilityName: context.abilityInfo.name,
      }],
      actionType: wantAgent.OperationType.START_ABILITY,
      requestCode: 0,
      actionFlags: [wantAgent.WantAgentFlags.UPDATE_PRESENT_FLAG],
    });
    await backgroundTaskManager.startBackgroundRunning(
      context, backgroundTaskManager.BackgroundMode.AUDIO_PLAYBACK, agent);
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

    // 关键（Gate 6B）：静音流不参与音频焦点竞争。
    // 开启后系统会静音该流且不打断其他正在播放的音频（视频/音乐）。
    try {
      renderer.setSilentModeAndMixWithOthers(true);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'setSilentModeAndMixWithOthers unsupported: %{public}s',
        Redactor.clean((error as Error).message));
    }
    await KeepAlive.activateMixSession();

    await renderer.start();

    // 打断恢复：仅在系统确实要求暂停/恢复时处理自身流；绝不反过来抢占媒体焦点。
    renderer.on('audioInterrupt', (event: audio.InterruptEvent) => {
      hilog.info(DOMAIN, TAG, 'interrupt type=%{public}d hint=%{public}d',
        event.forceType, event.hintType);
      if (event.hintType === audio.InterruptHint.INTERRUPT_HINT_NONE) {
        return;
      }
      if (event.hintType === audio.InterruptHint.INTERRUPT_HINT_RESUME
          || event.hintType === audio.InterruptHint.INTERRUPT_HINT_PAUSE
          || event.forceType === audio.InterruptForceType.INTERRUPT_FORCE) {
        KeepAlive.recoverAfterInterrupt();
      }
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
    try {
      const renderer: audio.AudioRenderer | null = KeepAlive.renderer;
      if (renderer !== null) {
        try {
          renderer.setSilentModeAndMixWithOthers(true);
        } catch (error) {
          // 旧系统忽略
        }
        await KeepAlive.activateMixSession();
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
        await KeepAlive.requestContinuousTask(KeepAlive.context);
      }
      KeepAlive.set(KeepAliveState.ACTIVE, '已从打断中恢复（混音模式）');
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED, '打断恢复失败：' + Redactor.clean((error as Error).message));
    }
  }

  static async stop(context: common.UIAbilityContext): Promise<void> {
    if (KeepAlive.writeTimer >= 0) {
      clearInterval(KeepAlive.writeTimer);
      KeepAlive.writeTimer = -1;
    }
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
      if (KeepAlive.sessionManager !== null) {
        await KeepAlive.sessionManager.deactivateAudioSession();
        KeepAlive.sessionManager = null;
      }
      KeepAlive.mixing = false;
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'deactivateAudioSession failed');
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
    KeepAlive.set(KeepAliveState.OFF, '已关闭');
  }
}
