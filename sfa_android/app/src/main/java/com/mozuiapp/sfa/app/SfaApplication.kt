package com.mozuiapp.sfa.app

import android.app.Application
import android.os.Build
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 兜底崩溃记录。
 *
 * 真机（卓易通兼容层）闪退时拿不到 logcat，只能靠落盘留痕：
 * 把最近一次未捕获异常的脱敏摘要写到 filesDir/crash-last.txt，
 * 下次启动由连接页读取并可展开查看。
 * 只保留异常类型、首行消息与最相关的前几帧，不写任何 token/密钥。
 */
class SfaApplication : Application() {

    override fun onCreate() {
        super.onCreate()
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            runCatching { record(error) }
            previous?.uncaughtException(thread, error)
        }
    }

    private fun record(error: Throwable) {
        val buffer = StringWriter()
        error.printStackTrace(PrintWriter(buffer))
        val lines = buffer.toString().lines()
        // 只留异常头 + 前 8 帧，避免文件过大；同时抹掉可能的敏感串
        val digest = buildString {
            appendLine("time=" + SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date()))
            appendLine("device=" + Build.MANUFACTURER + " " + Build.MODEL + " / API " + Build.VERSION.SDK_INT)
            appendLine("type=" + error.javaClass.name)
            lines.take(10).forEach { line ->
                if (line.isNotBlank()) appendLine(Redact.apply(line.trim()))
            }
        }
        File(filesDir, FILE_NAME).writeText(digest)
    }

    companion object {
        const val FILE_NAME = "crash-last.txt"

        /** 读取最近一次崩溃摘要；没有则返回 null。 */
        fun lastCrash(app: Application): String? {
            val file = File(app.filesDir, FILE_NAME)
            if (!file.isFile) return null
            return runCatching { file.readText() }.getOrNull()?.ifBlank { null }
        }

        fun clear(app: Application) {
            runCatching { File(app.filesDir, FILE_NAME).delete() }
        }
    }
}

/** 极简脱敏：抹掉长十六进制串与 key=value 形式的密钥。 */
private object Redact {
    private val HEX = Regex("[0-9a-fA-F]{32,}")
    private val KEY = Regex("(?i)(token|secret|password)\\s*[=:]\\s*\\S+")

    fun apply(text: String): String =
        KEY.replace(HEX.replace(text, "***"), "$1=***")
}
