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
import com.mozuiapp.sfa.data.ApiClient
import com.mozuiapp.sfa.data.SecureStore
import com.mozuiapp.sfa.domain.Redactor
import com.mozuiapp.sfa.domain.TicketParser
import com.mozuiapp.sfa.domain.TunnelConfig
import com.mozuiapp.sfa.domain.TunnelState
import com.mozuiapp.sfa.frp.FrpcBridge
import com.mozuiapp.sfa.service.TunnelService
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private object EngineHolder {
    val engine = FrpcBridge()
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
    var state by remember { mutableStateOf(if (store.paired()) TunnelState.PAIRED else TunnelState.UNBOUND) }
    var detail by remember { mutableStateOf("") }

    fun refreshStatus() {
        scope.launch {
            val text = withContext(Dispatchers.IO) {
                runCatching {
                    val body: JSONObject = api.linkStatus()
                    val online = body.optBoolean("online", false)
                    val unbound = body.optString("state") == "unbound"
                    TunnelState.fromLink(online, unbound)
                }.getOrElse { error -> TunnelState.ERROR.also { detail = Redactor.clean(error.message) } }
            }
            state = text
        }
    }

    fun connect(ticket: String) {
        state = TunnelState.CONNECTING
        detail = ""
        scope.launch {
            val outcome = withContext(Dispatchers.IO) {
                runCatching {
                    val (token, tunnelJson) = api.claim(ticket)
                    store.savePairing(token, tunnelJson)
                    val tunnelObj = JSONObject(tunnelJson)
                    val tunnel = TunnelConfig(
                        server = tunnelObj.optString("server"),
                        serverPort = tunnelObj.optInt("server_port"),
                        user = tunnelObj.optString("user"),
                        secret = tunnelObj.optString("secret"),
                        token = tunnelObj.optString("token"),
                        tls = tunnelObj.optBoolean("tls"),
                        remotePort = tunnelObj.optInt("remote_port"),
                        localIp = if (wlanMode) localWlanIp() else "127.0.0.1",
                        hdcPort = null,
                        proxyMetadatas = mapOf("user" to tunnelObj.optString("user"),
                                               "secret" to tunnelObj.optString("secret")),
                    )
                    val local = port.toIntOrNull() ?: 15555
                    EngineHolder.engine.start(tunnel.toBridgeJson(local, context.cacheDir.absolutePath))
                    if (keepAlive) TunnelService.start(context)
                    "ok"
                }
            }
            outcome.onSuccess {
                state = TunnelState.ONLINE
                prefs.edit().putString("hdc_port", port).apply()
                refreshStatus()
            }.onFailure { error ->
                state = TunnelState.ERROR
                detail = Redactor.clean(error.message) + "｜若一直失败，请在下方切换到 WLAN 地址后重试"
            }
        }
    }

    val scanner = rememberLauncherForActivityResult(ScanContract()) { result ->
        val ticket = TicketParser.parse(result.contents)
        if (ticket != null) connect(ticket) else detail = "二维码里没有配对票据"
    }
    val gallery = rememberLauncherForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri == null) return@rememberLauncherForActivityResult
        scope.launch {
            val ticket = withContext(Dispatchers.IO) {
                runCatching { TicketParser.parse(decodeQr(context, uri)) }.getOrNull()
            }
            if (ticket != null) connect(ticket) else detail = "图片里没有识别到配对码"
        }
    }

    LaunchedEffect(store.paired()) { refreshStatus() }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .verticalScroll(rememberScrollState())
            .padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text("连接", style = MaterialTheme.typography.headlineSmall)
        Text("状态：${state.label}")
        if (detail.isNotBlank()) Text(detail, style = MaterialTheme.typography.bodySmall)

        Button(
            onClick = {
                scanner.launch(
                    ScanOptions()
                        .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                        .setPrompt("对准网页上的配对码")
                        .setBeepEnabled(false)
                )
            },
            modifier = Modifier.fillMaxWidth(),
        ) { Text("扫描配对码") }

        OutlinedButton(
            onClick = { gallery.launch("image/*") },
            modifier = Modifier.fillMaxWidth(),
        ) { Text("从相册选择二维码") }

        OutlinedTextField(
            value = port,
            onValueChange = { port = it.filter { ch -> ch.isDigit() }.take(5) },
            label = { Text("无线调试端口") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            modifier = Modifier.fillMaxWidth(),
        )
        Text("留空则用上次成功的端口；鸿蒙调试端口每次可能不同，失败时改这里。",
            style = MaterialTheme.typography.bodySmall)

        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text("使用本机 WLAN 地址")
            Switch(checked = wlanMode, onCheckedChange = {
                wlanMode = it
                prefs.edit().putBoolean("wlan_mode", it).apply()
            })
        }
        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text("后台音频保活")
            Switch(checked = keepAlive, onCheckedChange = {
                keepAlive = it
                prefs.edit().putBoolean("keep_alive", it).apply()
                if (!it) TunnelService.stop(context)
            })
        }

        OutlinedButton(
            onClick = {
                scope.launch {
                    withContext(Dispatchers.IO) {
                        runCatching { EngineHolder.engine.stop() }
                        api.unbind()
                        store.clear()
                    }
                    TunnelService.stop(context)
                    state = TunnelState.UNBOUND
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
            .first { !it.isLoopbackAddress && it is java.net.Inet4Address }
            .hostAddress
    }.getOrDefault("127.0.0.1")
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
    val bitmapImage = BinaryBitmap(HybridBinarizer(source))
    return runCatching { MultiFormatReader().decode(bitmapImage).text }.getOrNull()
}
