package com.mozuiapp.sfa.domain

/**
 * 与后端 /api/v1/bind/claim 的契约（字段名以 2026-12-15 生产响应为准）：
 *
 * {"device_id":1,"device_name":"我的手机","device_token":"...","api_base":"https://sky.mozuiapp.com",
 *  "tunnel":{"mode":"plugin","server":"129.225.138.42","server_port":10001,"user":"u1",
 *            "remote_port":10002,"local_ip":"127.0.0.1","hdc_port":null,
 *            "secret":"...","token":"...","tls":true,
 *            "proxy_metadatas":{"user":"u1","secret":"..."}}}
 *
 * 注意：后端字段是 `server`，而 frpcbridge 收的是 `server_addr`，映射在 [toBridgeJson] 里做。
 */
object TicketParser {
    private val PAYLOAD = Regex("^sfa://bind/([A-Za-z0-9_-]{16,128})$")
    private val BARE = Regex("^[A-Za-z0-9_-]{16,128}$")

    /** 接受三种输入：完整 `sfa://bind/<t>`、裸票据、以及任意包含前者的文本（相册识别结果）。 */
    fun parse(raw: String?): String? {
        val text = raw?.trim().orEmpty()
        if (text.isEmpty()) return null
        PAYLOAD.find(text)?.let { return it.groupValues[1] }
        if (BARE.matches(text)) return text
        val embedded = Regex("sfa://bind/([A-Za-z0-9_-]{16,128})").find(text)
        return embedded?.groupValues?.get(1)
    }
}

data class TunnelConfig(
    val server: String,
    val serverPort: Int,
    val user: String,
    val secret: String,
    val token: String,
    val tls: Boolean,
    val remotePort: Int,
    val localIp: String,
    val hdcPort: Int?,
    // frpc 的 Login 回调只读 content.metas，secret 必须放在顶层 metadatas；
    // 代理级 metadatas 只在 NewProxy 生效，两者都要写。
    val metadatas: Map<String, String>,
    val proxyMetadatas: Map<String, String>,
) {
    /**
     * 生成 frpcbridge.Start 所需的 JSON。本机地址与端口由用户在连接页选择，
     * 远端端口与密钥只进内存，不落到任何可序列化状态类里。
     */
    fun toBridgeJson(localPort: Int, cacheDir: String): String {
        val fields = linkedMapOf<String, Any?>(
            "server_addr" to server,
            "server_port" to serverPort,
            "user" to user,
            "secret" to secret,
            "token" to token,
            "tls" to tls,
            "remote_port" to remotePort,
            "local_ip" to localIp.ifBlank { "127.0.0.1" },
            "local_port" to localPort,
            "cache_dir" to cacheDir,
            "metadatas" to metadatas,
            "proxy_metadatas" to proxyMetadatas,
        )
        return MiniJson.encode(fields)
    }
}

/** 极小的 JSON 编码器：只需支持字符串/数字/布尔/字符串映射，避免为传参引入序列化库。 */
object MiniJson {
    fun encode(map: Map<String, Any?>): String =
        map.entries.joinToString(prefix = "{", postfix = "}") { (key, value) ->
            "\"" + escape(key) + "\":" + encodeValue(value)
        }

    private fun encodeValue(value: Any?): String = when (value) {
        null -> "null"
        is String -> "\"" + escape(value) + "\""
        is Boolean -> value.toString()
        is Int -> value.toString()
        is Long -> value.toString()
        is Map<*, *> -> encode(value.entries.associate { entry -> entry.key.toString() to entry.value })
        else -> "\"" + escape(value.toString()) + "\""
    }

    fun escape(text: String): String {
        val out = StringBuilder(text.length + 8)
        for (ch in text) {
            when (ch) {
                '\\' -> out.append("\\\\")
                '"' -> out.append("\\\"")
                '\n' -> out.append("\\n")
                '\r' -> out.append("\\r")
                '\t' -> out.append("\\t")
                else -> if (ch < ' ') out.append(" ") else out.append(ch)
            }
        }
        return out.toString()
    }
}

/** 日志与错误一律先过这里：任何 32 位以上十六进制串、token/secret 字面值都被抹掉。 */
object Redactor {
    private val HEX = Regex("\\b[0-9a-fA-F]{32,}\\b")
    private val KEYS = Regex("(?i)(token|secret|password|passwd)\\s*[=:]\\s*\\S+")

    fun clean(text: String?): String {
        val source = text?.trim().orEmpty()
        if (source.isEmpty()) return ""
        val trimmed = if (source.length > 240) source.substring(0, 240) else source
        return KEYS.replace(HEX.replace(trimmed, "***"), "$1=***")
    }
}

/** 连接页状态：只含枚举与脱敏文本，不含任何连接参数。 */
enum class TunnelState(val label: String) {
    UNBOUND("未绑定"),
    PAIRED("已绑定"),
    CONNECTING("连接中"),
    ONLINE("已在线"),
    ERROR("异常");

    companion object {
        fun fromLink(online: Boolean, unbound: Boolean): TunnelState = when {
            unbound -> UNBOUND
            online -> ONLINE
            else -> PAIRED
        }
    }
}