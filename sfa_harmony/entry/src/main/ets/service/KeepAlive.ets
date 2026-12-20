import { abilityAccessCtrl, common, Permissions, wantAgent, WantAgent } from '@kit.AbilityKit';
import { backgroundTaskManager } from '@kit.BackgroundTasksKit';
import { audio } from '@kit.AudioKit';
import { avSession } from '@kit.AVSessionKit';
import { geoLocationManager } from '@kit.LocationKit';
import { BusinessError } from '@kit.BasicServicesKit';
import { promptAction } from '@kit.ArkUI';
import { hilog } from '@kit.PerformanceAnalysisKit';
import { Redactor } from '../common/Redactor';
import { SettingsStore } from './Storage';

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
const LOCATION_INTERVAL_SECONDS: number = 30;
/** 与 module.json5 backgroundModes / 多模式长时任务 bgModes 字符串一致。 */
const BG_MODE_AUDIO: string = 'audioPlayback';
const BG_MODE_LOCATION: string = 'location';
/** Gate 12A：连续写入失败达到该次数 → 判定渲染器失效并重建整条音频保活链路。 */
const WRITE_FAIL_LIMIT: number = 3;
/**
 * Gate 12C：writeData 回调连续「长时间未触发」阈值（毫秒）。
 *
 * 真机铁证（v0.2.15，Mate 80）：旧实现用 setInterval + 同步 renderer.write(2 秒缓冲)，
 * 锁屏后系统冻结渲染线程，`RendererInClientInner: write data time out` 与
 * `write interval too long cost 27213` 出现，长时任务因 AUDIO_PLAYBACK 未真正在播被挂起/取消
 * （`OnStandbyPlaybackInServer: standby because of being frozen`）。
 *
 * Gate 12C 修正：v0.2.16 把阈值设成 12 秒、巡检 3 秒一次、连续 3 次就重建，叠加看门狗 5 秒
 * 一轮的 `isAlive()` 判定，一旦回调停摆就会每 5~18 秒把 AVSession 与长时任务拆掉重来 ——
 * 这本身就会触发系统取消长时任务并冻结进程（v0.2.16 安装后 frp 每 1~4 分钟重连一次）。
 * 现在阈值放宽到 30 秒、巡检 15 秒一次，并配合重建冷却与单飞锁，绝不周期性拆建。
 */
const WRITE_STALL_MS: number = 30000;
/** Gate 12C：保活健康巡检周期（毫秒）。只读巡检，不写音频帧、不拆建长时任务。 */
const HEALTH_INTERVAL_MS: number = 15000;
/** Gate 12C：两次保活重建之间的最小间隔（毫秒），防止看门狗/巡检反复拆建长时任务。 */
const REBUILD_COOLDOWN_MS: number = 60000;
/**
 * Gate 12C：底噪改为「低幅低频正弦 + ±1 抖动」。
 *
 * v0.2.16 只有 ±1 交替底噪（-90 dBFS），RMS 几乎为 0，系统的播放活跃/静音检测容易把它当作
 * 无效音频流（同 Gate 8A 踩过的「RMS 判成静音流」坑）。改为 220Hz、幅值 32（约 -60 dBFS）
 * 的正弦波叠加 ±1 抖动：音量 0.001 下人耳完全不可闻，但 RMS 明确非零，不会被判静音。
 */
const TONE_FREQUENCY: number = 220;
const TONE_AMPLITUDE: number = 32;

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
  /** audio / location / audio+location / '' */
  mode: string = '';
  audioActive: boolean = false;
  locationActive: boolean = false;
  /** 本次失败/已回弹的模式：audio / location / audio+location / '' */
  failedModes: string = '';
  /** 首个失败的系统错误码（0 表示非系统错误码）。 */
  errorCode: number = 0;
}

/**
 * 后台保活（Gate 8E 真·双独立长任务）：
 *  - 音频长任务与定位长任务是两个完全独立开关，可任意组合：
 *    仅音频 / 仅定位 / 音频 + 定位叠加 / 全关；
 *  - 多模式长时任务统一走 startBackgroundRunning(context, bgModes: string[], agent)，
 *    bgModes 由当前真实就绪的模式动态组装（['audioPlayback'] / ['location'] /
 *    ['audioPlayback','location']）；
 *  - 音频路径（Gate 8G 真保活 + 零打断）：STREAM_USAGE_GAME 流类型（系统默认与音乐/短视频
 *    并发混音、互不打断）+ 8kHz ±1 极微弱底噪 PCM + setVolume(0.001)；起播前激活
 *    AudioSessionManager 的 CONCURRENCY_MIX_WITH_OTHERS 并发混音策略；同时保持
 *    AVSession 激活态与 AUDIO_PLAYBACK 长时任务（AudioSession 管不抢焦点，AVSession +
 *    长时任务管后台不冻结）；禁止调用静音模式开关；收到 INTERRUPT_TYPE_BEGIN 绝不立刻
 *    restart 抢焦点、不释放长时任务与 AVSession，仅在 INTERRUPT_TYPE_END 且
 *    INTERRUPT_HINT_RESUME 时重新确认混音激活并恢复 renderer.start()；
 *  - 定位路径（Gate 8F）：检查系统定位开关 → 立即弹窗仅申请并校验模糊定位
 *    APPROXIMATELY_LOCATION（鸿蒙 NEXT 默认关闭精确位置且无「始终允许」按钮，不再强求
 *    精确位置 ohos.permission.LOCATION）→ geoLocationManager.on('locationChange',
 *    低频低功耗) 真实挂起定位回调（状态栏出现定位图标）；回调仅心跳计数，不读取任何
 *    位置字段、不打印、不落盘、不上报；后台定位受限时通过 requestPermissionOnSetting
 *    温和引导系统设置，绝不以缺少精确位置阻断；
 *  - 零静默吞错：任何失败都通过 promptAction.showToast 展示真实原因（含系统错误码），
 *    并把失败模式持久化回弹为关闭；状态与真实运行态一致。
 */
export class KeepAlive {
  private static status: KeepAliveStatus = new KeepAliveStatus();
  private static context: common.UIAbilityContext | null = null;
  private static renderer: audio.AudioRenderer | null = null;
  private static session: avSession.AVSession | null = null;
  private static writeTimer: number = -1;
  private static buffer: ArrayBuffer = new ArrayBuffer(0);
  private static locationListening: boolean = false;
  private static locationTicks: number = 0;
  private static activeAudio: boolean = false;
  private static activeLocation: boolean = false;
  private static backgroundTaskActive: boolean = false;
  private static audioSessionActive: boolean = false;
  private static interruptedByOther: boolean = false;
  /** Gate 12A：连续写入失败计数；超过阈值视为渲染器已失效，自动重建保活链路。 */
  private static writeFailures: number = 0;
  /** Gate 12B：writeData 回调最近一次触发时间（毫秒），用于判定渲染器是否真在被消费。 */
  private static lastWriteAt: number = 0;
  /** Gate 12B：writeData 累计帧数（可观测性：日志回执里能看到是否真的在喂帧）。 */
  private static writeFrames: number = 0;
  /** Gate 12B：是否已注册长时任务取消/挂起监听（全局只注册一次）。 */
  private static taskListenersBound: boolean = false;
  /** Gate 12B：最近一次长时任务申请结果回执（供诊断/日志核验）。 */
  private static taskReceipt: string = '';
  /** Gate 12C：最近一次保活重建时间（毫秒），冷却期内不重复拆建。 */
  private static lastRebuildAt: number = 0;
  /** Gate 12C：重建单飞锁，避免看门狗与巡检并发触发两次重建。 */
  private static rebuilding: boolean = false;
  /** Gate 12C：底噪正弦波相位（跨回调连续，避免帧边界爆音）。 */
  private static tonePhase: number = 0;
  /** Gate 12C：保活诊断快照（供状态页/日志核验：回调是否真的在喂帧）。 */
  private static healthNote: string = '';

  static current(): KeepAliveStatus {
    return KeepAlive.status;
  }

  /**
   * Gate 12A：保活链路是否真实存活（不是只看状态枚举）。
   *
   * 根因回归：v0.2.14 在锁屏/后台时 `apply()` 只要看到状态枚举是 ACTIVE 就直接早退，
   * 不校验 AVSession / AudioRenderer / 长时任务是否仍被系统持有；一旦系统在后台回收了
   * 长时任务或打断后未恢复，任何隧道重启路径都无法把音频长任务重新拉起。
   * 这里把「状态枚举 + 真实句柄 + 长时任务」一起校验，供 apply / ensure / 看门狗巡检使用。
   */
  static isAlive(): boolean {
    if (KeepAlive.status.state !== KeepAliveState.ACTIVE) {
      return false;
    }
    if (!KeepAlive.backgroundTaskActive) {
      return false;
    }
    if (KeepAlive.activeAudio && (KeepAlive.renderer === null || KeepAlive.session === null)) {
      return false;
    }
    // Gate 12B：音频模式下 writeData 回调长时间未触发 = 系统已不再消费音频帧（冻结/回收），
    // 此时即便句柄仍在也必须判定为失效并重建，否则长时任务会被判「未真正播放」而取消。
    if (KeepAlive.activeAudio && KeepAlive.lastWriteAt > 0
      && (Date.now() - KeepAlive.lastWriteAt) > WRITE_STALL_MS) {
      return false;
    }
    if (KeepAlive.activeLocation && !KeepAlive.locationListening) {
      return false;
    }
    return KeepAlive.activeAudio || KeepAlive.activeLocation;
  }

  /**
   * Gate 12A：幂等确保保活与期望开关一致（手动启动 / 自愈启动 / 看门狗重连 / 周期巡检共用）。
   *  - 开关全关：停止并清理；
   *  - 链路真实存活且模式一致：直接返回（零开销）；
   *  - 否则重新 apply（重建 AVSession + AUDIO_PLAYBACK 长时任务 + STREAM_USAGE_GAME 渲染器 +
   *    CONCURRENCY_MIX_WITH_OTHERS 并发混音）。
   */
  static async ensure(context: common.UIAbilityContext, audioOn: boolean,
                      locationOn: boolean): Promise<KeepAliveStatus> {
    KeepAlive.context = context;
    if (!audioOn && !locationOn) {
      if (KeepAlive.status.state !== KeepAliveState.OFF) {
        await KeepAlive.stop(context);
      }
      return KeepAlive.status;
    }
    if (KeepAlive.isAlive() && KeepAlive.activeAudio === audioOn
      && KeepAlive.activeLocation === locationOn) {
      return KeepAlive.status;
    }
    // Gate 12C：模式未变但链路被判定失效时，冷却期内绝不反复拆建（避免看门狗每 5 秒重建一次）
    if (!KeepAlive.isAlive() && KeepAlive.activeAudio === audioOn
      && KeepAlive.activeLocation === locationOn && !KeepAlive.rebuildAllowed()) {
      hilog.info(DOMAIN, TAG, '保活重建冷却中，本轮巡检不拆建（mode 未变）');
      return KeepAlive.status;
    }
    return KeepAlive.apply(context, audioOn, locationOn);
  }

  private static modeName(audioOn: boolean, locationOn: boolean): string {
    if (audioOn && locationOn) {
      return 'audio+location';
    }
    if (audioOn) {
      return 'audio';
    }
    if (locationOn) {
      return 'location';
    }
    return '';
  }

  private static modeLabel(audioOn: boolean, locationOn: boolean): string {
    if (audioOn && locationOn) {
      return '音频 + 定位保活';
    }
    if (audioOn) {
      return '音频保活';
    }
    if (locationOn) {
      return '定位保活（不打断视频）';
    }
    return '后台保活';
  }

  private static set(state: KeepAliveState, detail: string, audioOn: boolean,
                     locationOn: boolean, failedModes: string, code: number): void {
    const status: KeepAliveStatus = new KeepAliveStatus();
    status.state = state;
    status.detail = detail;
    status.audioActive = audioOn;
    status.locationActive = locationOn;
    status.mode = KeepAlive.modeName(audioOn, locationOn);
    status.failedModes = failedModes;
    status.errorCode = code;
    KeepAlive.status = status;
    KeepAlive.activeAudio = audioOn;
    KeepAlive.activeLocation = locationOn;
    hilog.info(DOMAIN, TAG, 'state=%{public}s mode=%{public}s failed=%{public}s code=%{public}d detail=%{public}s',
      state, status.mode, failedModes, code, detail);
  }

  private static errorCode(error: Object): number {
    const business: BusinessError = error as BusinessError;
    return typeof business.code === 'number' ? business.code : 0;
  }

  private static formatError(scope: string, error: Object): string {
    const business: BusinessError = error as BusinessError;
    const code: number = typeof business.code === 'number' ? business.code : 0;
    const raw: string = typeof business.message === 'string' && business.message.length > 0
      ? business.message : String(error);
    const message: string = Redactor.clean(raw);
    return code !== 0
      ? scope + '失败（错误码 ' + code + '）：' + message
      : scope + '失败：' + message;
  }

  private static showFailureToast(message: string): void {
    if (message.length === 0) {
      return;
    }
    try {
      promptAction.showToast({ message: message, duration: 4000 });
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'toast failed: %{public}s',
        KeepAlive.formatError('失败提示展示', error as Object));
    }
  }

  private static failedModeName(audioFailed: boolean, locationFailed: boolean): string {
    if (audioFailed && locationFailed) {
      return 'audio+location';
    }
    if (audioFailed) {
      return 'audio';
    }
    if (locationFailed) {
      return 'location';
    }
    return '';
  }

  /** 回弹对应开关并 toast；每个失败都带真实原因（含错误码）。 */
  private static async rollbackAndToast(wantAudio: boolean, wantLocation: boolean,
                                        audioOk: boolean, locationOk: boolean,
                                        errors: string[]): Promise<string> {
    const audioFailed: boolean = wantAudio && !audioOk;
    const locationFailed: boolean = wantLocation && !locationOk;
    if (audioFailed) {
      await SettingsStore.put('keep_alive_audio', false);
    }
    if (locationFailed) {
      await SettingsStore.put('keep_alive_location', false);
    }
    if (errors.length > 0) {
      KeepAlive.showFailureToast(errors.join('\n'));
    }
    return KeepAlive.failedModeName(audioFailed, locationFailed);
  }

  /**
   * 应用双独立开关。audio / location 为期望状态；返回真实状态。
   * 失败模式已自动回弹（SettingsStore 写入 false + toast + status.failedModes）。
   */
  static async apply(context: common.UIAbilityContext, audioOn: boolean,
                     locationOn: boolean): Promise<KeepAliveStatus> {
    KeepAlive.context = context;
    if (!audioOn && !locationOn) {
      await KeepAlive.stop(context);
      return KeepAlive.status;
    }
    // Gate 12A：早退必须校验真实存活（句柄 + 长时任务），不能只看状态枚举
    if (KeepAlive.isAlive()
      && KeepAlive.activeAudio === audioOn && KeepAlive.activeLocation === locationOn) {
      return KeepAlive.status;
    }
    // Gate 8G：仅关闭音频而定位长任务独立保持开启：只清理音频资源并降级 bgModes 为 ['location']，
    // 不停止定位监听与定位长任务，避免误伤独立开启的定位保活。
    if (!audioOn && locationOn && KeepAlive.activeAudio && KeepAlive.activeLocation
      && KeepAlive.backgroundTaskActive && KeepAlive.locationListening) {
      await KeepAlive.stopRendererOnly();
      await KeepAlive.destroySessionOnly();
      try {
        await KeepAlive.startBackgroundModes(context, [BG_MODE_LOCATION]);
        KeepAlive.activeAudio = false;
        KeepAlive.set(KeepAliveState.ACTIVE, '已关闭音频保活，定位保活继续运行',
          false, true, '', 0);
        return KeepAlive.status;
      } catch (error) {
        const detail: string = KeepAlive.formatError('定位长时任务更新', error as Object);
        KeepAlive.showFailureToast(detail);
      }
    }
    // 仅关闭定位而音频保活保持开启：注销定位监听并更新 bgModes 为 ['audioPlayback']
    if (audioOn && !locationOn && KeepAlive.activeAudio && KeepAlive.activeLocation
      && KeepAlive.backgroundTaskActive && KeepAlive.renderer !== null) {
      KeepAlive.stopLocationListener();
      try {
        await KeepAlive.startBackgroundModes(context, [BG_MODE_AUDIO]);
        KeepAlive.activeLocation = false;
        KeepAlive.set(KeepAliveState.ACTIVE, '已关闭定位保活，音频保活继续运行',
          true, false, '', 0);
        return KeepAlive.status;
      } catch (error) {
        const detail: string = KeepAlive.formatError('音频长时任务更新', error as Object);
        KeepAlive.showFailureToast(detail);
      }
    }
    await KeepAlive.stop(context);
    return KeepAlive.startCombined(context, audioOn, locationOn);
  }

  private static async startCombined(context: common.UIAbilityContext,
                                     wantAudio: boolean,
                                     wantLocation: boolean): Promise<KeepAliveStatus> {
    KeepAlive.context = context;
    KeepAlive.set(KeepAliveState.STARTING, '正在激活后台保活', false, false, '', 0);
    const errors: string[] = [];
    let firstCode: number = 0;
    let audioPrepared: boolean = false;
    let audioOk: boolean = false;
    let locationOk: boolean = false;

    // 1) 定位模式：先检查系统定位总开关 + 立即弹窗申请权限 + 挂起真实定位回调
    if (wantLocation) {
      try {
        await KeepAlive.prepareLocation(context);
        locationOk = true;
      } catch (error) {
        locationOk = false;
        const failure: string = KeepAlive.formatError('定位保活', error as Object);
        errors.push(failure);
        if (firstCode === 0) {
          firstCode = KeepAlive.errorCode(error as Object);
        }
      }
    }

    // 2) 音频模式：先建立 AVSession（播放状态 PLAY，避免系统判空）
    if (wantAudio) {
      try {
        await KeepAlive.ensureSession(context);
        audioPrepared = true;
      } catch (error) {
        audioPrepared = false;
        const failure: string = KeepAlive.formatError('音频保活', error as Object);
        errors.push(failure);
        if (firstCode === 0) {
          firstCode = KeepAlive.errorCode(error as Object);
        }
      }
    }

    // 3) 动态组装 bgModes：只包含当前真实就绪的模式
    const bgModes: string[] = [];
    if (wantAudio && audioPrepared) {
      bgModes.push(BG_MODE_AUDIO);
    }
    if (wantLocation && locationOk) {
      bgModes.push(BG_MODE_LOCATION);
    }
    if (bgModes.length === 0) {
      await KeepAlive.cleanupResources(context);
      const detail: string = errors.length > 0 ? errors.join('；') : '后台保活启动失败';
      const failed: string = await KeepAlive.rollbackAndToast(
        wantAudio, wantLocation, false, false, errors);
      KeepAlive.set(KeepAliveState.FAILED, detail, false, false, failed, firstCode);
      return KeepAlive.status;
    }

    // 通知/胶囊文案反映当前生效模式
    const label: string = KeepAlive.modeLabel(wantAudio && audioPrepared, locationOk);
    if (audioPrepared) {
      try {
        await KeepAlive.updateSessionMetadata(label + '运行中');
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'session metadata failed: %{public}s',
          KeepAlive.formatError('会话文案更新', error as Object));
      }
    }

    // 4) 多模式长时任务：一次携带组合 bgModes
    try {
      await KeepAlive.startBackgroundModes(context, bgModes);
      KeepAlive.backgroundTaskActive = true;
    } catch (error) {
      const failure: string = KeepAlive.formatError('长时任务申请', error as Object);
      errors.push(failure);
      if (firstCode === 0) {
        firstCode = KeepAlive.errorCode(error as Object);
      }
      if (wantLocation && locationOk) {
        await KeepAlive.guideBackgroundLocationSetting(context);
      }
      await KeepAlive.cleanupResources(context);
      const detail: string = errors.join('；');
      const failed: string = await KeepAlive.rollbackAndToast(
        wantAudio, wantLocation, false, false, errors);
      KeepAlive.set(KeepAliveState.FAILED, detail, false, false, failed, firstCode);
      return KeepAlive.status;
    }

    // 5) 音频：最后启动 8kHz ±1 底噪渲染（沿用 Gate 5 稳定顺序）
    if (wantAudio && audioPrepared) {
      try {
        await KeepAlive.startRenderer();
        audioOk = true;
      } catch (error) {
        audioOk = false;
        const failure: string = KeepAlive.formatError('音频播放流', error as Object);
        errors.push(failure);
        if (firstCode === 0) {
          firstCode = KeepAlive.errorCode(error as Object);
        }
        await KeepAlive.stopRendererOnly();
        await KeepAlive.destroySessionOnly();
        if (locationOk) {
          // 音频失败不影响已就绪的定位：把长时任务降级为仅定位
          try {
            await KeepAlive.startBackgroundModes(context, [BG_MODE_LOCATION]);
          } catch (taskError) {
            locationOk = false;
            errors.push(KeepAlive.formatError('定位长时任务更新', taskError as Object));
            await KeepAlive.guideBackgroundLocationSetting(context);
            await KeepAlive.stopBackgroundSafe(context);
          }
        } else {
          await KeepAlive.stopBackgroundSafe(context);
        }
      }
    }

    const failed: string = await KeepAlive.rollbackAndToast(
      wantAudio, wantLocation, audioOk, locationOk, errors);

    if (audioOk || locationOk) {
      const activeLabel: string = KeepAlive.modeLabel(audioOk, locationOk);
      let detail: string = '已激活（' + activeLabel + '运行中）';
      if (errors.length > 0) {
        detail = activeLabel + '运行中；' + errors.join('；');
      }
      KeepAlive.set(KeepAliveState.ACTIVE, detail, audioOk, locationOk, failed, firstCode);
      return KeepAlive.status;
    }

    await KeepAlive.stopBackgroundSafe(context);
    const detail: string = errors.length > 0 ? errors.join('；') : '后台保活启动失败';
    KeepAlive.set(KeepAliveState.FAILED, detail, false, false, failed, firstCode);
    return KeepAlive.status;
  }

  // ---------------------------------------------------------------- 音频保活（Gate 5 稳定路径）
  private static async ensureSession(context: common.UIAbilityContext): Promise<void> {
    if (KeepAlive.session !== null) {
      return;
    }
    const session: avSession.AVSession = await avSession.createAVSession(context, 'sfa_keepalive', 'audio');
    await session.setAVMetadata({
      assetId: 'sfa-tunnel-keepalive',
      title: '星空助手',
      artist: '后台保活',
      album: 'sfa',
    });
    await session.setAVPlaybackState({
      state: avSession.PlaybackState.PLAYBACK_STATE_PLAY,
      speed: 1.0,
      position: { elapsedTime: 0, updateTime: Date.now() },
    });
    await session.activate();
    KeepAlive.session = session;
    hilog.info(DOMAIN, TAG, 'AVSession PLAY 激活成功 sessionTag=sfa_keepalive');
  }

  private static async updateSessionMetadata(label: string): Promise<void> {
    const session: avSession.AVSession | null = KeepAlive.session;
    if (session === null) {
      return;
    }
    await session.setAVMetadata({
      assetId: 'sfa-tunnel-keepalive',
      title: '星空助手',
      artist: label,
      album: 'sfa',
    });
    await session.setAVPlaybackState({
      state: avSession.PlaybackState.PLAYBACK_STATE_PLAY,
      speed: 1.0,
      position: { elapsedTime: 0, updateTime: Date.now() },
    });
    await session.activate();
    hilog.info(DOMAIN, TAG, 'AVSession 元数据与 PLAY 状态已更新 label=%{public}s', label);
  }

  private static async startBackgroundModes(context: common.UIAbilityContext,
                                            bgModes: string[]): Promise<void> {
    const agent: WantAgent = await wantAgent.getWantAgent({
      wants: [{
        bundleName: context.abilityInfo.bundleName,
        abilityName: context.abilityInfo.name,
      }],
      actionType: wantAgent.OperationType.START_ABILITY,
      requestCode: 0,
      actionFlags: [wantAgent.WantAgentFlags.UPDATE_PRESENT_FLAG],
    });
    try {
      KeepAlive.bindTaskListeners();
      const notification = await backgroundTaskManager.startBackgroundRunning(context, bgModes, agent);
      KeepAlive.taskReceipt = 'OK modes=' + bgModes.join(',');
      hilog.info(DOMAIN, TAG, '长时任务申请成功 modes=%{public}s notificationId=%{public}d',
        bgModes.join(','), notification ? notification.notificationId : 0);
    } catch (error) {
      const code: number = KeepAlive.errorCode(error as Object);
      KeepAlive.taskReceipt = 'FAIL code=' + code;
      hilog.error(DOMAIN, TAG, '长时任务申请失败 modes=%{public}s code=%{public}d detail=%{public}s',
        bgModes.join(','), code, Redactor.clean((error as Error).message || ''));
      throw error as Error;
    }
  }

  /**
   * Gate 12B：注册长时任务取消/挂起/恢复监听（全局一次）。
   *
   * 真机证据：系统在判定 AUDIO_PLAYBACK 未真正在播时会先挂起再取消长时任务
   * （ContinuousTaskCancelReason.SYSTEM_CANCEL_AUDIO_PLAYBACK_NOT_RUNNING=6 /
   *   NOT_USE_AVSESSION=5）。此前代码对取消/挂起一无所知，隧道照常跑直到 frpc 被冻结；
   * 现在收到事件立刻打印回执并自动重建保活链路。
   */
  private static bindTaskListeners(): void {
    if (KeepAlive.taskListenersBound) {
      return;
    }
    KeepAlive.taskListenersBound = true;
    try {
      backgroundTaskManager.on('continuousTaskCancel',
        (info: backgroundTaskManager.ContinuousTaskCancelInfo) => {
          hilog.warn(DOMAIN, TAG, '长时任务被取消 id=%{public}d reason=%{public}d',
            info.id, info.reason);
          KeepAlive.backgroundTaskActive = false;
          KeepAlive.handleTaskLost('cancel reason=' + info.reason);
        });
    } catch (error) {
      hilog.warn(DOMAIN, TAG, '注册 continuousTaskCancel 监听失败：%{public}s',
        Redactor.clean(String(error)));
    }
    try {
      backgroundTaskManager.on('continuousTaskSuspend',
        (info: backgroundTaskManager.ContinuousTaskSuspendInfo) => {
          hilog.warn(DOMAIN, TAG, '长时任务被挂起 id=%{public}d state=%{public}s reason=%{public}d',
            info.continuousTaskId, String(info.suspendState), info.suspendReason);
          if (info.suspendState) {
            KeepAlive.handleTaskLost('suspend reason=' + info.suspendReason);
          }
        });
    } catch (error) {
      hilog.warn(DOMAIN, TAG, '注册 continuousTaskSuspend 监听失败：%{public}s',
        Redactor.clean(String(error)));
    }
  }

  /** Gate 12B：长时任务被系统取消/挂起 → 若仍在期望保活则立即重建整条链路。 */
  private static handleTaskLost(reason: string): void {
    if (!KeepAlive.activeAudio && !KeepAlive.activeLocation) {
      return;
    }
    const ctx: common.UIAbilityContext | null = KeepAlive.context;
    if (ctx === null) {
      return;
    }
    hilog.warn(DOMAIN, TAG, '长时任务丢失（%{public}s），触发保活重建', reason);
    KeepAlive.rebuildAudio('长时任务丢失 ' + reason);
  }

  /** Gate 12B：保活回执（供诊断/日志核验）。 */
  static receipt(): string {
    return KeepAlive.taskReceipt;
  }

  /** Gate 12C：保活健康快照（供状态页/日志核验 writeData 是否真在喂帧）。 */
  static health(): string {
    return KeepAlive.healthNote;
  }

  /**
   * Gate 12C：是否允许重建保活链路（冷却期外且无重建在途）。
   * 看门狗每 5 秒巡检一次，若不设冷却，回调短暂停摆就会被反复拆建长时任务。
   */
  static rebuildAllowed(): boolean {
    if (KeepAlive.rebuilding) {
      return false;
    }
    return KeepAlive.lastRebuildAt === 0
      || (Date.now() - KeepAlive.lastRebuildAt) >= REBUILD_COOLDOWN_MS;
  }

  /** 起播前激活并发混音策略：AudioSession 负责不抢其他应用焦点，AVSession/长时任务负责后台存活。 */
  private static async activateMixSession(): Promise<void> {
    const manager: audio.AudioManager = audio.getAudioManager();
    const sessionManager: audio.AudioSessionManager = manager.getSessionManager();
    const strategy: audio.AudioSessionStrategy = {
      concurrencyMode: audio.AudioConcurrencyMode.CONCURRENCY_MIX_WITH_OTHERS,
    };
    await sessionManager.activateAudioSession(strategy);
    KeepAlive.audioSessionActive = true;
  }

  /** 仅在音频保活关闭/失败清理时释放混音会话，不影响独立定位保活。 */
  private static async deactivateMixSession(): Promise<void> {
    if (!KeepAlive.audioSessionActive) {
      return;
    }
    KeepAlive.audioSessionActive = false;
    try {
      const manager: audio.AudioManager = audio.getAudioManager();
      await manager.getSessionManager().deactivateAudioSession();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'deactivateAudioSession failed: %{public}s',
        KeepAlive.formatError('混音会话释放', error as Object));
    }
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
    // Gate 8G：GAME 流默认与音乐/短视频并发混音、互不打断，同时合法享受 AVSession +
    // AUDIO_PLAYBACK 长时任务保护（旧 STREAM_USAGE_MUSIC 会以媒体焦点抢占并顶停视频）。
    const rendererInfo: audio.AudioRendererInfo = {
      usage: audio.StreamUsage.STREAM_USAGE_GAME,
      rendererFlags: 0,
    };
    const renderer: audio.AudioRenderer = await audio.createAudioRenderer({
      streamInfo: streamInfo,
      rendererInfo: rendererInfo,
    });

    // Gate 12C（P0）：回调必须在 renderer.start() 之前注册。
    // v0.2.16 把 writeData 注册放在 start() 之后：音频服务起播后就开始向缓冲区拉数据，
    // 此时还没有回调，缓冲区只能填零，系统播放活跃检测拿到的是静音流；且 start() 之后才注册
    // 会丢掉最初若干帧的写回执，回调计数与真实播放状态对不上。
    // 打断回调（Gate 8G）：BEGIN 时绝不立刻 restart 强抢焦点、也不释放长时任务与 AVSession；
    // 只有 END + HINT_RESUME 才重新确认混音激活并恢复渲染，其余提示保持现状等待系统调度。
    renderer.on('audioInterrupt', (event: audio.InterruptEvent) => {
      hilog.info(DOMAIN, TAG, 'interrupt eventType=%{public}d hintType=%{public}d',
        event.eventType, event.hintType);
      if (event.eventType === audio.InterruptType.INTERRUPT_TYPE_BEGIN) {
        KeepAlive.interruptedByOther = true;
        return;
      }
      if (event.eventType === audio.InterruptType.INTERRUPT_TYPE_END
        && event.hintType === audio.InterruptHint.INTERRUPT_HINT_RESUME) {
        KeepAlive.interruptedByOther = false;
        KeepAlive.recoverAfterInterrupt();
      }
    });

    // Gate 12B/12C（P0 真机根因修复）：改用 writeData 回调由音频服务按帧率主动拉取 PCM。
    // 真机铁证：v0.2.15 的 setInterval + 同步 renderer.write(2 秒缓冲) 在锁屏后被冻结阻塞
    // 19~27 秒（RendererInClientInner: write data time out / write interval too long cost 27213），
    // 系统据此判定 AUDIO_PLAYBACK 未真正在播 → OnStandbyPlaybackInServer standby because of being
    // frozen → 长时任务被挂起/取消 → 隧道随之掉线。回调模式写入量与帧长由系统掌控，
    // 后台不依赖 JS 定时器唤醒；回调内返回 AudioDataCallbackResult.VALID 明确告知「数据有效」。
    renderer.on('writeData', (data: ArrayBuffer) => {
      const view: Int16Array = new Int16Array(data);
      KeepAlive.fillPcm(view);
      KeepAlive.lastWriteAt = Date.now();
      KeepAlive.writeFrames += 1;
      KeepAlive.writeFailures = 0;
      if (KeepAlive.writeFrames % 600 === 0) {
        hilog.info(DOMAIN, TAG, 'writeData 回调持续喂帧 frames=%{public}d', KeepAlive.writeFrames);
      }
      return audio.AudioDataCallbackResult.VALID;
    });

    try {
      // 必须在 renderer.start() 之前激活 CONCURRENCY_MIX_WITH_OTHERS 并发混音策略
      await KeepAlive.activateMixSession();
      await renderer.setVolume(VOLUME);
      await renderer.start();
    } catch (error) {
      try {
        renderer.off('writeData');
      } catch (offError) {
        // 释放前解绑回调失败可忽略，下面 release 会一并回收
      }
      try {
        await renderer.release();
      } catch (releaseError) {
        hilog.warn(DOMAIN, TAG, 'release failed renderer failed');
      }
      await KeepAlive.deactivateMixSession();
      throw error as Error;
    }

    KeepAlive.renderer = renderer;
    KeepAlive.buildBuffer();
    KeepAlive.scheduleWrite();
    hilog.info(DOMAIN, TAG, '音频渲染器已启动（STREAM_USAGE_GAME + CONCURRENCY_MIX_WITH_OTHERS + writeData 回调）');
  }

  /**
   * Gate 12C：生成保活底噪 PCM —— 220Hz 低幅正弦 + ±1 抖动。
   *
   * 纯 ±1 交替（v0.2.16）RMS 接近 0，易被系统判成静音流；正弦幅值 32（约 -60 dBFS）叠加
   * ±1 抖动后 RMS 明确非零，音量 0.001 下人耳不可闻，同时相位跨帧连续、帧边界不爆音。
   */
  private static fillPcm(view: Int16Array): void {
    const step: number = 2 * Math.PI * TONE_FREQUENCY / SAMPLE_RATE;
    for (let i = 0; i < view.length; i++) {
      view[i] = (i % 2 === 0) ? DITHER_AMPLITUDE : -DITHER_AMPLITUDE;
      view[i] += Math.round(Math.sin(KeepAlive.tonePhase) * TONE_AMPLITUDE);
      KeepAlive.tonePhase += step;
      if (KeepAlive.tonePhase > 2 * Math.PI) {
        KeepAlive.tonePhase -= 2 * Math.PI;
      }
    }
  }

  private static async stopRendererOnly(): Promise<void> {
    if (KeepAlive.writeTimer >= 0) {
      clearInterval(KeepAlive.writeTimer);
      KeepAlive.writeTimer = -1;
    }
    const renderer: audio.AudioRenderer | null = KeepAlive.renderer;
    KeepAlive.renderer = null;
    KeepAlive.interruptedByOther = false;
    KeepAlive.lastWriteAt = 0;
    KeepAlive.writeFrames = 0;
    KeepAlive.writeFailures = 0;
    if (renderer === null) {
      await KeepAlive.deactivateMixSession();
      return;
    }
    try {
      await renderer.stop();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'renderer stop failed: %{public}s',
        KeepAlive.formatError('音频停止', error as Object));
    }
    try {
      await renderer.release();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'renderer release failed: %{public}s',
        KeepAlive.formatError('音频释放', error as Object));
    }
    // 规范清理顺序：停止/释放 renderer 后，仅音频保活关闭时释放 AudioSession 混音会话
    await KeepAlive.deactivateMixSession();
  }

  private static async destroySessionOnly(): Promise<void> {
    const session: avSession.AVSession | null = KeepAlive.session;
    KeepAlive.session = null;
    if (session === null) {
      return;
    }
    try {
      await session.destroy();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'session destroy failed: %{public}s',
        KeepAlive.formatError('会话释放', error as Object));
    }
  }

  /** 预生成底噪缓冲：极小非零值，人耳无感但不会被判定为静音。 */
  private static buildBuffer(): void {
    const frames: number = SAMPLE_RATE * BUFFER_SECONDS;
    const buffer: ArrayBuffer = new ArrayBuffer(frames * 2);
    const view: Int16Array = new Int16Array(buffer);
    // Gate 12C：与 writeData 回调同源（220Hz 低幅正弦 + ±1 抖动），保证 RMS 非零不被判静音
    KeepAlive.fillPcm(view);
    KeepAlive.buffer = buffer;
  }

  /**
   * Gate 12C：保活健康巡检（只读巡检，绝不自己写音频帧）。
   *
   * v0.2.16 的巡检 3 秒一次、停摆 12 秒即连续判定 3 次就重建，叠加看门狗每 5 秒 `isAlive()`
   * 也会因回调停摆而拆建 —— 只要回调短暂停顿，AVSession + 长时任务就被拆掉重来，这反而
   * 触发系统取消长时任务并冻结进程。现在：
   *   1. 巡检周期 15 秒，停摆阈值 30 秒；判定失效必须连续两次（≥30s 与 ≥45s）才重建；
   *   2. 重建走冷却（REBUILD_COOLDOWN_MS=60s）与单飞锁，绝不周期性拆建；
   *   3. 巡检日志每轮打一次（含 frames/lastGap/cooldown），真机 hilog 一眼可核验。
   */
  private static scheduleWrite(): void {
    if (KeepAlive.writeTimer >= 0) {
      clearInterval(KeepAlive.writeTimer);
    }
    KeepAlive.writeFailures = 0;
    KeepAlive.writeFrames = 0;
    KeepAlive.lastWriteAt = Date.now();
    let ticks: number = 0;
    KeepAlive.writeTimer = setInterval(async () => {
      const renderer: audio.AudioRenderer | null = KeepAlive.renderer;
      if (renderer === null) {
        return;
      }
      ticks += 1;
      try {
        const now: number = Date.now();
        const gap: number = now - KeepAlive.lastWriteAt;
        if (gap > WRITE_STALL_MS && KeepAlive.activeAudio) {
          // 回调停摆（冻结/回收/打断未恢复）：先记录，连续两次确认才重建，避免误判拆建
          KeepAlive.writeFailures += 1;
          hilog.warn(DOMAIN, TAG,
            'writeData 回调停摆 %{public}dms，第 %{public}d 次判定失效',
            Math.round(gap), KeepAlive.writeFailures);
          if (KeepAlive.writeFailures >= WRITE_FAIL_LIMIT) {
            KeepAlive.writeFailures = 0;
            await KeepAlive.rebuildAudio('writeData 回调停摆');
          }
        } else if (gap <= WRITE_STALL_MS) {
          KeepAlive.writeFailures = 0;
        }
        const cooling: boolean = (now - KeepAlive.lastRebuildAt) < REBUILD_COOLDOWN_MS;
        KeepAlive.healthNote = 'frames=' + KeepAlive.writeFrames + ' gap=' + Math.round(gap)
          + 'ms cooling=' + String(cooling);
        hilog.info(DOMAIN, TAG,
          '保活巡检 state=%{public}s bgTask=%{public}s frames=%{public}d lastGap=%{public}dms cooling=%{public}s',
          KeepAlive.status.state, String(KeepAlive.backgroundTaskActive),
          KeepAlive.writeFrames, Math.round(gap), String(cooling));
      } catch (error) {
        hilog.warn(DOMAIN, TAG, 'watchdog tick failed: %{public}s',
          KeepAlive.formatError('保活巡检', error as Object));
      }
    }, HEALTH_INTERVAL_MS);
  }

  /**
   * Gate 12A/12C：音频保活链路失效时重建（保留定位保活，不打断独立开启的定位长任务）。
   * Gate 12C：加冷却与单飞锁 —— 冷却期内或已有重建在途时直接忽略，绝不反复拆建长时任务。
   */
  private static async rebuildAudio(reason: string = 'keepalive unhealthy'): Promise<void> {
    const ctx: common.UIAbilityContext | null = KeepAlive.context;
    if (ctx === null) {
      return;
    }
    const now: number = Date.now();
    if (KeepAlive.rebuilding) {
      return;
    }
    if (KeepAlive.lastRebuildAt > 0 && (now - KeepAlive.lastRebuildAt) < REBUILD_COOLDOWN_MS) {
      hilog.info(DOMAIN, TAG, '保活重建冷却中（距上次 %{public}dms），跳过本次重建 reason=%{public}s',
        Math.round(now - KeepAlive.lastRebuildAt), reason);
      return;
    }
    KeepAlive.rebuilding = true;
    KeepAlive.lastRebuildAt = now;
    hilog.warn(DOMAIN, TAG, 'audio keepalive unhealthy, rebuilding reason=%{public}s', reason);
    try {
      await KeepAlive.stopRendererOnly();
      await KeepAlive.destroySessionOnly();
      // backgroundTaskActive 保持原值，交给 apply 内部的 stop() 正常释放旧长时任务后重建
      await KeepAlive.apply(ctx, true, KeepAlive.activeLocation);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'rebuild audio failed: %{public}s',
        KeepAlive.formatError('音频保活重建', error as Object));
    } finally {
      KeepAlive.rebuilding = false;
    }
  }

  private static async recoverAfterInterrupt(): Promise<void> {
    if (!KeepAlive.activeAudio) {
      return;
    }
    try {
      // 仅在 END + HINT_RESUME 后重新确认 AudioSession 混音激活，再恢复渲染
      await KeepAlive.activateMixSession();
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
      if (KeepAlive.context !== null && KeepAlive.backgroundTaskActive) {
        const modes: string[] = [];
        if (KeepAlive.activeAudio) {
          modes.push(BG_MODE_AUDIO);
        }
        if (KeepAlive.activeLocation) {
          modes.push(BG_MODE_LOCATION);
        }
        if (modes.length > 0) {
          await KeepAlive.startBackgroundModes(KeepAlive.context, modes);
        }
      }
      KeepAlive.set(KeepAliveState.ACTIVE, '已从打断中恢复',
        KeepAlive.activeAudio, KeepAlive.activeLocation, '', 0);
    } catch (error) {
      KeepAlive.set(KeepAliveState.FAILED,
        KeepAlive.formatError('打断恢复', error as Object),
        KeepAlive.activeAudio, KeepAlive.activeLocation, '', KeepAlive.errorCode(error as Object));
    }
  }

  // ---------------------------------------------------------------- 定位长任务保活
  private static async requestLocationPermissions(context: common.UIAbilityContext): Promise<void> {
    const manager: abilityAccessCtrl.AtManager = abilityAccessCtrl.createAtManager();
    // Gate 8F：只申请并校验模糊定位 APPROXIMATELY_LOCATION。
    // 鸿蒙 NEXT 弹窗默认关闭「精确位置」且无「始终允许」按钮；定位长任务只需模糊定位即可工作，
    // 不再强求精确位置 ohos.permission.LOCATION（用户选「仅使用期间允许」或「始终允许」均视为通过）。
    const approximate: Permissions[] = ['ohos.permission.APPROXIMATELY_LOCATION'];
    const result = await manager.requestPermissionsFromUser(context, approximate);
    const granted: boolean = result.authResults.length > 0 && result.authResults[0] === 0;
    if (!granted) {
      throw new Error('需要授予「模糊定位」权限（选择「仅使用期间允许」或「始终允许」即可）');
    }
  }

  /** 后台定位受限时的温和引导：仅尝试拉起系统设置页，不作为阻断条件。 */
  private static async guideBackgroundLocationSetting(context: common.UIAbilityContext): Promise<void> {
    try {
      const manager: abilityAccessCtrl.AtManager = abilityAccessCtrl.createAtManager();
      await manager.requestPermissionOnSetting(context, ['ohos.permission.LOCATION_IN_BACKGROUND']);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'requestPermissionOnSetting failed: %{public}s',
        KeepAlive.formatError('后台定位设置引导', error as Object));
    }
  }

  private static async prepareLocation(context: common.UIAbilityContext): Promise<void> {
    const enabled: boolean = geoLocationManager.isLocationEnabled();
    if (!enabled) {
      throw new Error('系统定位总开关未开启，请先在系统设置中打开定位');
    }
    await KeepAlive.requestLocationPermissions(context);
    if (KeepAlive.locationListening) {
      return;
    }
    KeepAlive.locationTicks = 0;
    const request: geoLocationManager.ContinuousLocationRequest = {
      interval: LOCATION_INTERVAL_SECONDS,
      locationScenario: geoLocationManager.PowerConsumptionScenario.LOW_POWER_CONSUMPTION,
    };
    // 仅用于维持 LOCATION 长时任务处于"正在使用定位"状态（触发状态栏定位图标）；
    // 回调内只做心跳计数，不读取任何位置字段、不打印、不落盘、不上报。
    const listener = (_location: geoLocationManager.Location): void => {
      KeepAlive.locationTicks += 1;
      if (KeepAlive.locationTicks === 1) {
        hilog.info(DOMAIN, TAG, '定位回调已激活（仅心跳计数，不读取坐标）');
      }
    };
    try {
      geoLocationManager.on('locationChange', request, listener);
    } catch (error) {
      // 后台定位限制：温和拉起系统设置页引导，随后仍按真实错误 toast 并回弹开关
      await KeepAlive.guideBackgroundLocationSetting(context);
      throw error as Error;
    }
    KeepAlive.locationListening = true;
  }

  private static stopLocationListener(): void {
    if (!KeepAlive.locationListening) {
      return;
    }
    KeepAlive.locationListening = false;
    KeepAlive.locationTicks = 0;
    try {
      geoLocationManager.off('locationChange');
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'off locationChange failed: %{public}s',
        KeepAlive.formatError('取消定位监听', error as Object));
    }
  }

  private static async stopBackgroundSafe(context: common.UIAbilityContext): Promise<void> {
    try {
      await backgroundTaskManager.stopBackgroundRunning(context);
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'stopBackgroundRunning failed: %{public}s',
        KeepAlive.formatError('停止长时任务', error as Object));
    }
    KeepAlive.backgroundTaskActive = false;
  }

  private static async cleanupResources(context: common.UIAbilityContext): Promise<void> {
    // 立即注销定位监听：绝不在停止后继续持有定位。
    KeepAlive.stopLocationListener();
    await KeepAlive.stopRendererOnly();
    await KeepAlive.destroySessionOnly();
    if (KeepAlive.backgroundTaskActive) {
      await KeepAlive.stopBackgroundSafe(context);
    }
    KeepAlive.activeAudio = false;
    KeepAlive.activeLocation = false;
  }

  static async stop(context: common.UIAbilityContext): Promise<void> {
    await KeepAlive.cleanupResources(context);
    KeepAlive.context = null;
    KeepAlive.set(KeepAliveState.OFF, '已关闭', false, false, '', 0);
  }
}
