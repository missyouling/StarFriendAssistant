package com.mozuiapp.sfa.frp

/** 抽象出接口，ViewModel 与单测可以注入假实现，JVM 测试不会触发 JNI。 */
interface TunnelEngine {
    fun start(configJson: String): String
    fun stop(): String
    fun status(): String

    /** frpc 最近日志（已脱敏），用于在界面上直接看到 dial 失败原因。 */
    fun recentLog(cacheDir: String, lines: Int): String
}

/**
 * 真实实现：调用 gomobile 生成的 `frpcbridge.Frpcbridge.start/stop/status`。
 *
 * 用反射而不是直接引用，原因有两点：
 *  1. gomobile 的方法名/类名与 Go 包名绑定，直接引用会把编译期绑死；
 *  2. 单测环境没有 AAR，反射失败可以安全降级而不影响编译。
 */
class FrpcBridge : TunnelEngine {

    private val clazz: Class<*>? = runCatching {
        Class.forName("frpcbridge.Frpcbridge")
    }.getOrNull()

    override fun start(configJson: String): String = invoke("start", configJson) ?: error("隧道组件不可用")

    override fun stop(): String = invoke("stop") ?: "{\"ok\":true}"

    override fun status(): String = invoke("status") ?: "{\"running\":false}"

    override fun recentLog(cacheDir: String, lines: Int): String =
        invokeInt("recentLog", cacheDir, lines) ?: ""

    /**
     * gomobile 把 Go 的 int 参数绑定成 Java 的 long（javap 实测：
     * `recentLog(java.lang.String, long)`），所以反射必须按 Long 找。
     * 早期版本按 Int 找，方法永远匹配不到、静默返回空串——
     * 这就是真机上"隧道诊断日志一直暂无"的直接原因。
     */
    private fun invokeInt(name: String, text: String, number: Int): String? = runCatching {
        val method = clazz?.methods?.firstOrNull {
            it.name == name && it.parameterCount == 2 &&
                it.parameterTypes[0] == String::class.java &&
                (it.parameterTypes[1] == Long::class.javaPrimitiveType ||
                    it.parameterTypes[1] == Int::class.javaPrimitiveType)
        } ?: return null
        method.invoke(null, text, number.toLong()) as? String
    }.getOrNull()

    private fun invoke(name: String, vararg args: Any): String? = runCatching {
        val method = clazz?.methods?.firstOrNull {
            it.name == name && it.parameterCount == args.size
        } ?: return null
        method.invoke(null, *args) as? String
    }.getOrNull()
}
