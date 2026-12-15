package com.mozuiapp.sfa.frp

/** 抽象出接口，ViewModel 与单测可以注入假实现，JVM 测试不会触发 JNI。 */
interface TunnelEngine {
    fun start(configJson: String): String
    fun stop(): String
    fun status(): String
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

    private fun invoke(name: String, vararg args: Any): String? = runCatching {
        val method = clazz?.methods?.firstOrNull {
            it.name == name && it.parameterCount == args.size
        } ?: return null
        method.invoke(null, *args) as? String
    }.getOrNull()
}
