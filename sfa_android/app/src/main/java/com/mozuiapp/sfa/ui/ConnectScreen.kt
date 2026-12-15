package com.mozuiapp.sfa.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.google.zxing.BinaryBitmap
import com.google.zxing.MultiFormatReader
import com.google.zxing.RGBLuminanceSource
import com.google.zxing.common.HybridBinarizer
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import com.mozuiapp.sfa.domain.Redactor
import com.mozuiapp.sfa.domain.TicketParser
import com.mozuiapp.sfa.domain.TunnelConfig
import com.mozuiapp.sfa.frp.FrpcBridge
import com.mozuiapp.sfa.net.ApiClient
import com.mozuiapp.sfa.net.SecureStore
import com.mozuiapp.sfa.service.TunnelService
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private object EngineHolder {
    val engine = FrpcBridge()
}

/** 本地隧道状态与服务器在线状态分开显示，避免"已绑定"被误当成"已连通"。 */
private enum class LocalTunnel(val label: String) {
    STOPPED("未启动"),
    STARTING("启动中"),
    RUNNING("运行中"),
    FAILED("启动失败"),
}

@Composable
fun ConnectScreen() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }
    val prefs = remember { context.getSharedPreferences("sfa_ui", 0) }

    var port by remember { mutableStateOf(prefs.getString("hdc_port", "") ?: "") }
    var wlanMode by remember { mutableStateOf(prefs.getBoolean("wlan_mode", false)) }
    var keepAlive by remember { mutableStateOf(prefs.getBoolean("keep_alive", true)) }
    var local by remember { mutableStateOf(LocalTunnel.STOPPED) }
    var serverOnline by remember { mutableStateOf(false) }
    var detail by remember { mutableStateOf("") }
    val wlanIp = remember { localWlanIp() }

    fun applyPort(value: String) {
        port = value.filter { it.isDigit() }.take(5)
    }

    fun refreshServer() {
        if (!store.paired()) {
            serverOnline = false
            return
        }
        scope.launch {
            val online = withContext(Dispatchers.IO) {
                runCatching { api.linkStatus().optBoolean("online", false) }.getOrDefault(false)
            }
            serverOnline = online
        }
    }

    fun stopTunnel() {
        scope.launch {
            withContext(Dispatchers.IO) { runCatching { EngineHolder.engine.stop() } }
            TunnelService.stop(context)
            local = LocalTunnel.STOPPED
            serverOnline = false
        }
    }

    fun startTunnel() {
        val value = port.toIntOrNull()
        if (value == null || value !in 1..65535) {
            detail = "请先填写有效的无线调试端口（1–65535）"
            return
        }
        if (!store.paired()) {
            detail = "请先扫描配对码完成绑定"
            return
        }
        prefs.edit().putString("hdc_port", port).apply()
        local = LocalTunnel.STARTING
        detail = "正在启动隧道…"
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    val tunnelJson = store.tunnelJson() ?: error("本机缺少配对信息，请重新扫码")
                    val obj = JSONObject(tunnelJson)
                    val config = TunnelConfig(
                        server = obj.optString("server"),
                        serverPort = obj.optInt("server_port"),
                        user = obj.optString("user"),
                        secret = obj.optString("secret"),
                        token = obj.optString("token"),
                        tls = obj.optBoolean("tls"),
                        remotePort = obj.optInt("remote_port"),
                        localIp = if (wlanMode) wlanIp else "127.0.0.1",
                        hdcPort = value,
                        // Login 回调只读 content.metas，必须把 secret 写进顶层 metadatas，
                        // 否则服务端插件判为"凭据无效"（真机首连就是这么被拒的）
                        metadatas = mapOf("secret" to obj.optString("secret")),
                        proxyMetadatas = mapOf(
                            "user" to obj.optString("user"),
                            "secret" to obj.optString("secret"),
                        ),
                    )
                    EngineHolder.engine.start(
                        config.toBridgeJson(
                            value,
                            context.cacheDir.absolutePath,
                            metadatas = mapOf("secret" to obj.optString("secret")),
                        )
                    )
                }
            }
            result.onSuccess {
                local = LocalTunnel.RUNNING
                detail = "隧道已启动，正在等待服务端确认在线"
                if (keepAlive) TunnelService.start(context)
                refreshServer()
            }.onFailure { error ->
                local = LocalTunnel.FAILED
                detail = Redactor.clean(error.message).ifBlank { "隧道启动失败（无更多信息）" }
            }
        }
    }

    fun bind(ticket: String) {
        detail = "正在兑换配对凭据…"
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    val (token, tunnelJson) = api.claim(ticket)
                    store.savePairing(token, tunnelJson)
                    api.setBase(null)
                }
            }
            result.onSuccess {
                detail = if (port.isBlank()) {
                    "已绑定。请填写鸿蒙无线调试端口，然后点「启动隧道」"
                } else {
                    "已绑定，可以点「启动隧道」"
                }
                refreshServer()
            }.onFailure { error ->
                detail = "绑定失败：" + Redactor.clean(error.message)
            }
        }
    }

    val scanner = rememberLauncherForActivityResult(ScanContract()) { result ->
        val ticket = TicketParser.parse(result.contents)
        if (ticket != null) bind(ticket) else detail = "二维码里没有配对票据"
    }
    val gallery = rememberLauncherForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri == null) return@rememberLauncherForActivityResult
        scope.launch {
            val ticket = withContext(Dispatchers.IO) {
                runCatching { TicketParser.parse(decodeQr(context, uri)) }.getOrNull()
            }
            if (ticket != null) bind(ticket) else detail = "图片里没有识别到配对码"
        }
    }

    LaunchedEffect(store.paired()) { refreshServer() }

    val paired = store.paired()

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .verticalScroll(rememberScrollState())
            .padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Text("连接", style = MaterialTheme.typography.headlineSmall)

        Text("绑定状态：${if (paired) "已绑定" else "未绑定"}")
        Text("本地隧道：${local.label}")
        Text(
            when {
                !paired -> "服务端在线：未绑定"
                serverOnline -> "服务端在线：已在线"
                else -> "服务端在线：离线"
            }
        )
        if (detail.isNotBlank()) {
            Text(detail, style = MaterialTheme.typography.bodySmall)
        }

        Button(
            onClick = {
                if (local == LocalTunnel.RUNNING) {
                    stopTunnel()
                }
                startTunnel()
            },
            enabled = paired,
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                when (local) {
                    LocalTunnel.RUNNING -> "重启隧道"
                    LocalTunnel.STARTING -> "启动中…"
                    else -> "启动隧道"
                }
            )
        }
        if (local == LocalTunnel.RUNNING) {
            OutlinedButton(onClick = { stopTunnel() }, modifier = Modifier.fillMaxWidth()) {
                Text("停止隧道")
            }
        }

        OutlinedTextField(
            value = port,
            onValueChange = ::applyPort,
            label = { Text("无线调试端口（1–65535）") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            modifier = Modifier.fillMaxWidth(),
        )
        Text(
            "修改端口或地址模式后，请点「重启隧道」使之生效。",
            style = MaterialTheme.typography.bodySmall,
        )

        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text("使用本机 WLAN 地址")
            Switch(
                checked = wlanMode,
                onCheckedChange = {
                    wlanMode = it
                    prefs.edit().putBoolean("wlan_mode", it).apply()
                    detail = "地址模式已切换，点「重启隧道」生效"
                },
            )
        }
        Text(
            "当前探测 WLAN IP：$wlanIp",
            style = MaterialTheme.typography.bodySmall,
        )

        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text("后台音频保活")
            Switch(
                checked = keepAlive,
                onCheckedChange = {
                    keepAlive = it
                    prefs.edit().putBoolean("keep_alive", it).apply()
                    if (it && local == LocalTunnel.RUNNING) TunnelService.start(context)
                    if (!it) TunnelService.stop(context)
                },
            )
        }

        TextButton(onClick = {
            scanner.launch(
                ScanOptions()
                    .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                    .setPrompt("对准网页上的配对码")
                    .setBeepEnabled(false)
            )
        }) { Text(if (paired) "重新扫描配对码" else "扫描配对码") }

        TextButton(onClick = { gallery.launch("image/*") }) { Text("从相册选择二维码") }

        OutlinedButton(
            onClick = {
                scope.launch {
                    withContext(Dispatchers.IO) {
                        runCatching { EngineHolder.engine.stop() }
                        api.unbind()
                        store.clear()
                    }
                    TunnelService.stop(context)
                    local = LocalTunnel.STOPPED
                    serverOnline = false
                    detail = "已解绑并清除本机凭据"
                }
            },
            modifier = Modifier.fillMaxWidth(),
        ) { Text("解绑设备") }
    }
}

private fun localWlanIp(): String {
    return runCatching {
        java.net.NetworkInterface.getNetworkInterfaces().toList()
            .flatMap { it.inetAddresses.toList() }
            .firstOrNull { !it.isLoopbackAddress && it is java.net.Inet4Address }
            ?.hostAddress
    }.getOrNull() ?: "未探测到有效局域网 IP"
}

private fun decodeQr(context: android.content.Context, uri: android.net.Uri): String? {
    val options = BitmapFactory.Options().apply { inSampleSize = 2 }
    val bitmap: Bitmap = context.contentResolver.openInputStream(uri).use { stream ->
        BitmapFactory.decodeStream(stream, null, options)
    } ?: return null
    val width = bitmap.width
    val height = bitmap.height
    val pixels = IntArray(width * height)
    bitmap.getPixels(pixels, 0, width, 0, 0, width, height)
    val source = RGBLuminanceSource(width, height, pixels)
    val image = BinaryBitmap(HybridBinarizer(source))
    return runCatching { MultiFormatReader().decode(image).text }.getOrNull()
}
