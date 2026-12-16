package com.mozuiapp.sfa.frp

import android.content.Context
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONObject

/**
 * 隧道运行态的唯一真实来源。
 *
 * 之前把状态放在 ConnectScreen 的 remember 里，进设置页或切 Tab 就丢，
 * 于是每次回来都显示"未启动"、需要手动重启。现在：
 *  - 状态是进程级单例，随进程存活；
 *  - 每次读取都回问 FrpcBridge.status()，以 Go 侧实际状态为准；
 *  - UI 只订阅 StateFlow，不再自己维护真值。
 */
object TunnelStateHolder {

    enum class Phase { STOPPED, STARTING, RUNNING, FAILED }

    data class Snapshot(
        val phase: Phase = Phase.STOPPED,
        val since: Long = 0,
        val error: String = "",
        val probe: String = "",
    )

    private val _state = MutableStateFlow(Snapshot())
    val state: StateFlow<Snapshot> = _state.asStateFlow()

    private val engine: TunnelEngine = FrpcBridge()

    /** 从 Go 侧回读真实状态；UI 每次回到前台或切回连接页都调一次。 */
    fun sync() {
        val raw = runCatching { engine.status() }.getOrNull() ?: return
        val body = runCatching { JSONObject(raw) }.getOrNull() ?: return
        val running = body.optBoolean("running", false)
        val since = body.optLong("since", 0)
        val error = body.optString("error")
        val current = _state.value
        _state.value = when {
            running -> current.copy(phase = Phase.RUNNING, since = since, error = error)
            current.phase == Phase.STARTING -> current
            current.phase == Phase.RUNNING -> Snapshot(Phase.STOPPED, 0, error, current.probe)
            else -> current.copy(phase = if (error.isBlank()) Phase.STOPPED else Phase.FAILED, error = error)
        }
    }

    fun markStarting() {
        _state.value = Snapshot(Phase.STARTING, 0, "", _state.value.probe)
    }

    fun markRunning(probe: String) {
        _state.value = Snapshot(Phase.RUNNING, System.currentTimeMillis() / 1000, "", probe)
    }

    fun markFailed(reason: String, probe: String = _state.value.probe) {
        _state.value = Snapshot(Phase.FAILED, 0, reason, probe)
    }

    fun markStopped() {
        _state.value = Snapshot(Phase.STOPPED)
    }

    fun start(context: Context, configJson: String): Result<String> = runCatching {
        markStarting()
        val raw = engine.start(configJson)
        val probe = runCatching {
            JSONObject(raw).optJSONObject("probe")?.let { describeProbe(it) }
        }.getOrNull() ?: ""
        markRunning(probe)
        raw
    }.onFailure { markFailed(it.message ?: "启动失败") }

    fun stop() {
        runCatching { engine.stop() }
        markStopped()
    }

    fun recentLog(context: Context, lines: Int = 40): String =
        runCatching { engine.recentLog(context.cacheDir.absolutePath, lines) }.getOrNull() ?: ""

    /**
     * 只挑出与"拨号本机端口"相关的行。
     *
     * frpc 收到 frps 转来的连接后会去 dial 本机端口，失败只写进自己的日志；
     * 这一段比 App 自己的 Socket 探测更权威，因为它就是实际转发时的报错。
     */
    fun dialSummary(context: Context): String {
        val raw = recentLog(context, 200)
        if (raw.isBlank()) return ""
        val keys = listOf("dial", "refused", "start error", "proxy", "connect to local")
        val hits = raw.lines()
            .filter { line -> keys.any { line.contains(it, ignoreCase = true) } }
            .takeLast(6)
        return hits.joinToString("\n")
    }

    private fun describeProbe(probe: JSONObject): String {
        val target = probe.optString("target")
        val ok = probe.optBoolean("ok")
        val cost = probe.optLong("elapsed")
        val reason = probe.optString("error")
        return if (ok) {
            "本机探测 $target 可达（${cost}ms）"
        } else {
            "本机探测 $target 失败：$reason（${cost}ms）"
        }
    }
}
