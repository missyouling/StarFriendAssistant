"""Gate 8G：音频保活 STREAM_USAGE_GAME + AudioSession 并发混音（真保活且不打断视频/音乐，v0.2.9）。

覆盖：
  1. KeepAlive 音频路径：STREAM_USAGE_GAME + 8kHz ±1 底噪 + setVolume(0.001)，
     起播前激活 CONCURRENCY_MIX_WITH_OTHERS，保留 AVSession + AUDIO_PLAYBACK 长时任务；
  2. audioInterrupt 回调：BEGIN 绝不抢焦点/不释放长时任务，仅 END + HINT_RESUME 恢复；
  3. 停止清理：renderer → deactivateAudioSession（仅音频关闭）→ 按双开关更新/停止长时任务；
  4. 版本 0.2.9 / 1000010 与手册 01 同步。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _start_renderer_block(src: str) -> str:
    start = src.index("private static async startRenderer()")
    end = src.index("private static async stopRendererOnly()")
    return src[start:end]


def test_keepalive_game_stream_and_mix_session_before_start():
    src = _text(ETS / "service" / "KeepAlive.ets")
    block = _start_renderer_block(src)
    assert "usage: audio.StreamUsage.STREAM_USAGE_GAME," in block
    assert "usage: audio.StreamUsage.STREAM_USAGE_MUSIC" not in block
    # 底噪流与极小音量保留
    assert "SAMPLE_RATE: number = 8000" in src
    assert "DITHER_AMPLITUDE: number = 1" in src
    assert "renderer.setVolume(VOLUME);" in block
    # AudioSession 混音并发在 renderer.start() 之前激活
    assert "audio.AudioConcurrencyMode.CONCURRENCY_MIX_WITH_OTHERS" in src
    assert "activateAudioSession(strategy)" in src
    assert block.index("await KeepAlive.activateMixSession();") < block.index("await renderer.start();")
    # 严禁静音模式开关（注释不计）
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith(("//", "*", "/*")))
    assert "setSilentModeAndMixWithOthers" not in code
    # AVSession + AUDIO_PLAYBACK 长时任务仍保留
    for token in ("avSession.createAVSession", "BG_MODE_AUDIO: string = 'audioPlayback'",
                  "startBackgroundRunning(context, bgModes, agent)",
                  "setAVPlaybackState", "session.activate()"):
        assert token in src, f"KeepAlive.ets 缺少 {token}"


def test_keepalive_interrupt_never_steals_focus_on_begin():
    src = _text(ETS / "service" / "KeepAlive.ets")
    block = _start_renderer_block(src)
    callback = block[block.index("renderer.on('audioInterrupt'"):]
    begin_idx = callback.index("audio.InterruptType.INTERRUPT_TYPE_BEGIN")
    resume_idx = callback.index("audio.InterruptHint.INTERRUPT_HINT_RESUME")
    assert begin_idx < resume_idx
    begin_branch = callback[begin_idx:resume_idx]
    # BEGIN 分支只标记状态并 return，绝不恢复渲染/不释放长时任务与 AVSession
    assert "KeepAlive.interruptedByOther = true;" in begin_branch
    assert "return;" in begin_branch
    assert "recoverAfterInterrupt" not in begin_branch
    assert "renderer.start" not in begin_branch
    assert "stopBackgroundRunning" not in begin_branch
    assert "destroy" not in begin_branch
    # 只有 END + RESUME 才恢复
    assert "INTERRUPT_TYPE_END" in callback[:resume_idx]
    resume_branch = callback[resume_idx:]
    assert "KeepAlive.recoverAfterInterrupt();" in resume_branch
    recover = src[src.index("private static async recoverAfterInterrupt()"):]
    recover = recover[:recover.index("// ---------------------------------------------------------------- 定位长任务保活")]
    assert "await KeepAlive.activateMixSession();" in recover
    assert recover.index("await KeepAlive.activateMixSession();") < recover.index("await renderer.start();")


def test_keepalive_stop_and_partial_switch_cleanup():
    src = _text(ETS / "service" / "KeepAlive.ets")
    stop_block = src[src.index("private static async stopRendererOnly()"):src.index("private static async destroySessionOnly()")]
    assert "await renderer.stop();" in stop_block
    assert "await renderer.release();" in stop_block
    assert "await KeepAlive.deactivateMixSession();" in stop_block
    assert stop_block.index("await renderer.release();") < stop_block.rindex("await KeepAlive.deactivateMixSession();")
    deactivate = src[src.index("private static async deactivateMixSession()"):src.index("private static async startRenderer()")]
    assert "deactivateAudioSession()" in deactivate
    # 仅关闭音频时定位长任务独立保留：降级 bgModes 为 location，不注销定位监听
    apply_block = src[src.index("static async apply("):src.index("private static async startCombined(")]
    assert "startBackgroundModes(context, [BG_MODE_LOCATION])" in apply_block
    assert "已关闭音频保活，定位保活继续运行" in apply_block
    audio_off_branch = apply_block[:apply_block.index("已关闭音频保活，定位保活继续运行")]
    assert "stopLocationListener" not in audio_off_branch
    assert "stopBackgroundSafe" not in audio_off_branch
    # 定位关闭转音频时降级为 audioPlayback
    assert "startBackgroundModes(context, [BG_MODE_AUDIO])" in apply_block
    # 全关清理仍停长时任务
    cleanup = src[src.index("private static async cleanupResources("):src.index("static async stop(")]
    assert "stopBackgroundSafe(context)" in cleanup


def test_version_0_2_9_and_manual_synced():
    app = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    assert '"versionCode": 1000019' in app
    assert '"versionName": "0.2.18"' in app
    doc = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 8G", "STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS",
                  "AVSession", "不打断", "INTERRUPT_HINT_RESUME", "deactivateAudioSession",
                  "setSilentModeAndMixWithOthers(true)"):
        assert token in doc, f"手册 01 缺少 {token}"
