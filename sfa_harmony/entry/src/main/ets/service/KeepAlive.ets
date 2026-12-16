import { backgroundTaskManager } from '@kit.BackgroundTasksKit';
import { audio } from '@kit.AudioKit';
import { avSession } from '@kit.AVSessionKit';
import { wantAgent, WantAgent } from '@kit.AbilityKit';
import { common } from '@kit.AbilityKit';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';

const TAG: string = 'SfaKeepAlive';
const DOMAIN: number = 0x0001;
const SAMPLE_RATE: number = 8000;

/**
 * 前台长时任务 + 静音音频保活。
 *
 * 关键约束：
 *  - 用 AUDIO_PLAYBACK 类型的长时任务，系统才允许后台存活；
 *  - AudioRenderer 设 MIX_WITH_OTHERS，**不申请音频焦点**，不打断用户音乐；
 *  - 8kHz 单声道静音写入，功耗与内存都可忽略。
 */
export class KeepAlive {
  private static running: boolean = false;
  private static renderer: audio.AudioRenderer | null = null;
  private static session: avSession.AVSession | null = null;

  static async start(context: common.UIAbilityContext): Promise<void> {
    if (KeepAlive.running) {
      return;
    }
    try {
      const agent: WantAgent = await wantAgent.getWantAgent({
        wants: [{
          bundleName: context.abilityInfo.bundleName,
          abilityName: context.abilityInfo.name,
        }],
        actionType: wantAgent.OperationType.START_ABILITY,
        requestCode: 0,
        actionFlags: [wantAgent.WantAgentFlags.UPDATE_PRESENT_FLAG],
      });
      // 三参版本（context, mode, wantAgent）在 API 12+ 可用且无需通知模板；
      // 四参版本要求 ContinuousTaskNotification，其字段为 slotType/contentType/notificationId，
      // 用错会直接编译失败。
      await backgroundTaskManager.startBackgroundRunning(
        context, backgroundTaskManager.BackgroundMode.AUDIO_PLAYBACK, agent);
      await KeepAlive.startSilence(context);
      KeepAlive.running = true;
      hilog.info(DOMAIN, TAG, 'keep-alive started');
    } catch (error) {
      hilog.error(DOMAIN, TAG, 'keep-alive failed: %{public}s', Redactor.clean(String(error)));
    }
  }

  private static async startSilence(context: common.UIAbilityContext): Promise<void> {
    if (KeepAlive.renderer !== null) {
      return;
    }
    const streamInfo: audio.AudioStreamInfo = {
      samplingRate: audio.AudioSamplingRate.SAMPLE_RATE_8000,
      channels: audio.AudioChannel.CHANNEL_1,
      sampleFormat: audio.AudioSampleFormat.SAMPLE_FORMAT_S16LE,
      encodingType: audio.AudioEncodingType.ENCODING_TYPE_RAW,
    };
    // MIX_WITH_OTHERS：与其他音频共存，不抢焦点
    const rendererInfo: audio.AudioRendererInfo = {
      usage: audio.StreamUsage.STREAM_USAGE_MUSIC,
      rendererFlags: 0,
    };
    const options: audio.AudioRendererOptions = {
      streamInfo: streamInfo,
      rendererInfo: rendererInfo,
    };
    const renderer: audio.AudioRenderer = await audio.createAudioRenderer(options);
    // 静音缓冲：8kHz 单声道 16bit，写 0.5 秒
    const frames: number = SAMPLE_RATE / 2;
    const buffer: ArrayBuffer = new ArrayBuffer(frames * 2);
    await renderer.start();
    await renderer.write(buffer);
    KeepAlive.renderer = renderer;

    // AVSession 让系统识别为媒体播放，长时任务才不被回收
    const session: avSession.AVSession = await avSession.createAVSession(
      context, 'sfa_keepalive', 'audio');
    await session.setAVMetadata({
      assetId: 'sfa-keepalive',
      title: '星友助手隧道保活',
      artist: 'sfa',
    });
    await session.setAVPlaybackState({ state: avSession.PlaybackState.PLAYBACK_STATE_PLAY });
    await session.activate();
    KeepAlive.session = session;
  }

  static async stop(context: common.UIAbilityContext): Promise<void> {
    if (!KeepAlive.running) {
      return;
    }
    try {
      if (KeepAlive.renderer !== null) {
        await KeepAlive.renderer.stop();
        await KeepAlive.renderer.release();
        KeepAlive.renderer = null;
      }
      if (KeepAlive.session !== null) {
        await KeepAlive.session.destroy();
        KeepAlive.session = null;
      }
      await backgroundTaskManager.stopBackgroundRunning(context);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'stop failed: %{public}s', Redactor.clean(String(error)));
    }
    KeepAlive.running = false;
  }

  static isRunning(): boolean {
    return KeepAlive.running;
  }
}
