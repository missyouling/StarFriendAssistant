package com.mozuiapp.sfa.net

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/**
 * 凭据只存两样：设备令牌与隧道参数 JSON（整体加密）。
 *
 * Keystore 在兼容层里可能损坏（`KeyStoreException`、`AEADBadTagException`），
 * 一旦解密失败就删库重建，避免"启动即闪退"的死循环。
 */
class SecureStore(context: Context) {

    private val app = context.applicationContext
    private var prefs: android.content.SharedPreferences? = null

    /** 惰性初始化：构造期不碰 Keystore，避免兼容层异常直接把界面拖崩。 */
    private fun prefs(): android.content.SharedPreferences? {
        prefs?.let { return it }
        val built = runCatching { open() }.getOrNull() ?: return null
        prefs = built
        return built
    }

    private fun open(): android.content.SharedPreferences {
        val masterKey = MasterKey.Builder(app)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        return EncryptedSharedPreferences.create(
            app,
            FILE_NAME,
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    }

    private fun <T> guarded(block: (android.content.SharedPreferences) -> T): T? {
        val current = prefs() ?: return null
        return try {
            block(current)
        } catch (error: Exception) {
            // 解密链路坏掉：彻底清空后重建，宁可让用户重新配对，也不要崩在启动
            runCatching { app.deleteSharedPreferences(FILE_NAME) }
            val rebuilt = runCatching { open() }.getOrNull()
            if (rebuilt == null) {
                null
            } else {
                prefs = rebuilt
                runCatching { block(rebuilt) }.getOrNull()
            }
        }
    }

    fun savePairing(token: String, tunnelJson: String) {
        guarded {
            it.edit().putString(KEY_TOKEN, token).putString(KEY_TUNNEL, tunnelJson).apply()
        }
    }

    fun token(): String? = guarded { it.getString(KEY_TOKEN, null) }

    fun tunnelJson(): String? = guarded { it.getString(KEY_TUNNEL, null) }

    fun paired(): Boolean = !token().isNullOrBlank() && !tunnelJson().isNullOrBlank()

    fun clear() {
        guarded { it.edit().clear().apply() }
    }

    companion object {
        private const val FILE_NAME = "sfa_secure"
        private const val KEY_TOKEN = "device_token"
        private const val KEY_TUNNEL = "tunnel_json"
    }
}
