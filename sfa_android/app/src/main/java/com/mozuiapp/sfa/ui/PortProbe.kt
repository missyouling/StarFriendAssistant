package com.mozuiapp.sfa.ui

import java.net.ConnectException
import java.net.InetSocketAddress
import java.net.NoRouteToHostException
import java.net.Socket
import java.net.SocketTimeoutException
import java.net.UnknownHostException

/**
 * Kotlin 侧独立的本机端口探测。
 *
 * 为什么不经 Go：v0.1.7 把探测结果塞进 Start() 的返回值，再经 TunnelStateHolder
 * 转一手，任何一次 sync()/重建都可能把它冲掉，真机上就表现为"根本没有探测文案"。
 * 这里直接用原生 Socket 在 IO 线程测，结果只存在 UI 自己的状态里，
 * 与隧道状态机完全解耦，不会被任何轮询覆盖。
 */
data class ProbeResult(
    val target: String,
    val reachable: Boolean,
    val elapsedMs: Long,
    val detail: String,
) {
    fun render(): String = if (reachable) {
        "$target 可达 (${elapsedMs}ms)"
    } else {
        "$target 不可达：$detail"
    }
}

object PortProbe {

    private const val TIMEOUT_MS = 1500

    /** 探测单个目标；异常按类型翻译成真机上能看懂的完整描述。 */
    fun probe(host: String, port: Int): ProbeResult {
        val target = "$host:$port"
        val started = System.nanoTime()
        return try {
            Socket().use { socket ->
                socket.connect(InetSocketAddress(host, port), TIMEOUT_MS)
            }
            ProbeResult(target, true, elapsedMs(started), "connected")
        } catch (error: ConnectException) {
            // ConnectException 覆盖 ECONNREFUSED：端口没人监听
            ProbeResult(target, false, elapsedMs(started), "ConnectException: ECONNREFUSED（端口未监听）")
        } catch (error: NoRouteToHostException) {
            ProbeResult(target, false, elapsedMs(started), "NoRouteToHostException: EHOSTUNREACH（主机不可达）")
        } catch (error: SocketTimeoutException) {
            ProbeResult(target, false, elapsedMs(started), "SocketTimeoutException: ETIMEDOUT（${TIMEOUT_MS}ms 超时）")
        } catch (error: UnknownHostException) {
            ProbeResult(target, false, elapsedMs(started), "UnknownHostException: 地址无法解析")
        } catch (error: SecurityException) {
            ProbeResult(target, false, elapsedMs(started), "SecurityException: 缺少网络权限")
        } catch (error: Exception) {
            ProbeResult(target, false, elapsedMs(started), error.javaClass.simpleName + ": " + (error.message ?: "无详情"))
        }
    }

    private fun elapsedMs(startedNano: Long): Long = (System.nanoTime() - startedNano) / 1_000_000
}
