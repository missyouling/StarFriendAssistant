package com.mozuiapp.sfa.net

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/** 与 sfa_web 的 v1 接口对接；除 claim 外一律 Bearer 鉴权。 */
class ApiClient(private val store: SecureStore) {

    private val http = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .build()

    private var base: String = DEFAULT_BASE

    fun setBase(value: String?) {
        if (!value.isNullOrBlank()) base = value.trimEnd('/')
    }

    private fun request(path: String, method: String = "GET", body: String? = null): JSONObject {
        val builder = Request.Builder().url(base + path)
        when (method) {
            "GET" -> builder.get()
            "POST" -> builder.post((body ?: "{}").toRequestBody(JSON))
            "PATCH" -> builder.patch((body ?: "{}").toRequestBody(JSON))
        }
        store.token()?.let { builder.header("Authorization", "Bearer $it") }
        http.newCall(builder.build()).execute().use { response ->
            val text = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw ApiException(response.code, text.take(200))
            }
            return if (text.isBlank()) JSONObject() else JSONObject(text)
        }
    }

    /** 用一次性票据换凭据；返回 (设备令牌, tunnel 段 JSON)，两者都只进内存与加密存储。 */
    fun claim(ticket: String): Pair<String, String> {
        val payload = JSONObject().put("ticket", ticket).toString()
        val body = request("/api/v1/bind/claim", "POST", payload)
        setBase(body.optString("api_base"))
        val token = body.optString("device_token")
        val tunnel = body.optJSONObject("tunnel") ?: throw ApiException(0, "缺少 tunnel")
        if (token.isBlank()) throw ApiException(0, "缺少设备令牌")
        return token to tunnel.toString()
    }

    fun linkStatus(): JSONObject = request("/api/v1/link/status")

    fun config(): JSONObject = request("/api/v1/config")

    fun saveConfig(values: JSONObject): JSONObject =
        request("/api/v1/config", "PATCH", JSONObject().put("values", values).toString())

    fun task(): JSONObject = request("/api/v1/task")

    fun startTask(): JSONObject = request("/api/v1/task/start", "POST")

    fun stopTask(): JSONObject = request("/api/v1/task/stop", "POST")

    fun restartTask(): JSONObject = request("/api/v1/task/restart", "POST")

    fun logs(cursor: Int): JSONObject = request("/api/v1/logs?cursor=$cursor")

    fun unbind() {
        runCatching { request("/api/v1/unbind", "POST") }
    }

    fun sseUrl(): String = base + "/api/v1/logs/stream"

    fun authHeader(): String? = store.token()?.let { "Bearer $it" }

    fun streamClient(): OkHttpClient = http

    class ApiException(val status: Int, val detail: String) : Exception("HTTP $status")

    companion object {
        const val DEFAULT_BASE = "https://sky.mozuiapp.com"
        private val JSON = "application/json; charset=utf-8".toMediaType()
    }
}
