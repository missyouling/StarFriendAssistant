package com.mozuiapp.sfa.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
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
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private object EngineHolder {
    val engine = FrpcBridge()
}

private enum class LocalTunnel(val label: String) {
    STOPPED("未启动"),
    STARTING("启动中"),
    RUNNING("运行中"),
    FAILED("启动失败"),
}

private const val DEFAULT_PORT = "42555"

@Composable
fun ConnectScreen() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }
    val prefs = remember { context.getSharedPreferences("sfa_ui", 0) }

    // 端口默认 42555（鸿蒙无线调试默认端口）；调试 IP 由用户手填并记忆
    var port by remember { mutableStateOf(prefs.getString("hdc_port", DEFAULT_PORT) ?: DEFAULT_PORT) }
    var hostIp by remember { mutableStateOf(prefs.getString("host_ip", "") ?: "") }
    var keepAlive by remember { mutableStateOf(prefs.getBoolean("keep_alive", true)) }
    var local by remember { mutableStateOf(LocalTunnel.STOPPED) }
    var serverOnline by remember { mutableStateOf(false) }
    var detail by remember { mutableStateOf("") }
    val detectedIp = remember { detectWlanIp() }

    fun refreshServer() {
        if (!store.paired()) {
            serverOnline = false
            return
        }
        scope.launch {
            serverOnline = withContext(Dispatchers.IO) {
                runCatching { api.linkStatus().optBoolean("online", false) }.getOrDefault(false)
            }
        }
    }

    fun stopTunnel() {
        scope.launch {
            withContext(Dispatchers.IO) { runCatching { EngineHolder.engine.stop() } }
            TunnelService.stop(context)
            local = LocalTunnel.STOPPED
            serverOnline = false
            detail = "隧道已停止"
        }
    }

    fun startTunnel() {
        val localPort = port.toIntOrNull()
        if (localPort == null || localPort !in 1..65535) {
            detail = "请填写有效的调试端口（1–65535）"
            return
        }
        if (!store.paired()) {
            detail = "请先扫描配对码完成绑定"
            return
        }
        val targetIp = hostIp.trim().ifBlank { "127.0.0.1" }
        prefs.edit().putString("hdc_port", port).putString("host_ip", hostIp.trim()).apply()
        local = LocalTunnel.STARTING
        detail = "正在启动隧道…"
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    val raw = store.tunnelJson() ?: error("本机缺少配对信息，请重新扫码")
                    val obj = JSONObject(raw)
                    val secret = obj.optString("secret")
                    val config = TunnelConfig(
                        server = obj.optString("server"),
                        serverPort = obj.optInt("server_port"),
                        user = obj.optString("user"),
                        secret = secret,
                        token = obj.optString("token"),
                        tls = obj.optBoolean("tls"),
                        remotePort = obj.optInt("remote_port"),
                        localIp = targetIp,
                        hdcPort = localPort,
                        metadatas = mapOf("secret" to secret),
                        proxyMetadatas = mapOf("user" to obj.optString("user"), "secret" to secret),
                    )
                    EngineHolder.engine.start(config.toBridgeJson(localPort, context.cacheDir.absolutePath))
                }
            }
            result.onSuccess {
                local = LocalTunnel.RUNNING
                detail = "隧道已启动，正在等待服务端确认"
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
                }
            }
            result.onSuccess {
                detail = "已绑定，点「启动隧道」即可连接"
                refreshServer()
            }.onFailure { error -> detail = "绑定失败：" + Redactor.clean(error.message) }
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

    LaunchedEffect(Unit) {
        refreshServer()
        while (true) {
            delay(8000)
            if (local == LocalTunnel.RUNNING) refreshServer()
        }
    }

    val paired = store.paired()
    val healthy = paired && local == LocalTunnel.RUNNING && serverOnline

    Column(
        Modifier
            .fillMaxWidth()
            .verticalScroll(rememberScrollState())
            .padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp),
    ) {
        Text("连接", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)

        StatusHero(
            headline = when {
                healthy -> "连接正常"
                !paired -> "未绑定设备"
                local == LocalTunnel.STARTING -> "正在建立隧道"
                local == LocalTunnel.FAILED -> "隧道启动失败"
                local == LocalTunnel.RUNNING -> "已连接，等待服务端确认"
                else -> "已绑定，隧道未启动"
            },
            caption = buildString {
                append("绑定：").append(if (paired) "已绑定" else "未绑定")
                append("　·　本地隧道：").append(local.label)
                append("　·　服务端：").append(if (serverOnline) "已在线" else "离线")
            },
            accent = when {
                healthy -> Sky.Aurora
                local == LocalTunnel.FAILED -> Sky.Alert
                else -> Sky.Star
            },
        )

        if (detail.isNotBlank()) {
            Text(detail, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
        }

        Button(
            onClick = { if (local == LocalTunnel.RUNNING) stopTunnel(); startTunnel() },
            enabled = paired,
            shape = RoundedCornerShape(14.dp),
            colors = ButtonDefaults.buttonColors(containerColor = Sky.Star),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                when (local) {
                    LocalTunnel.RUNNING -> "重启隧道"
                    LocalTunnel.STARTING -> "启动中…"
                    else -> "启动隧道"
                },
                fontWeight = FontWeight.Medium,
            )
        }
        if (local == LocalTunnel.RUNNING) {
            OutlinedButton(
                onClick = { stopTunnel() },
                shape = RoundedCornerShape(14.dp),
                modifier = Modifier.fillMaxWidth(),
            ) { Text("停止隧道") }
        }

        SectionTitle("宿主机调试地址")
        OutlinedTextField(
            value = hostIp,
            onValueChange = { hostIp = it.take(64) },
            label = { Text("调试 IP（留空走 127.0.0.1）") },
            placeholder = { Text("例如 192.168.2.70") },
            singleLine = true,
            shape = RoundedCornerShape(12.dp),
            colors = fieldColors(),
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = port,
            onValueChange = { port = it.filter { ch -> ch.isDigit() }.take(5) },
            label = { Text("调试端口") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            singleLine = true,
            shape = RoundedCornerShape(12.dp),
            colors = fieldColors(),
            modifier = Modifier.fillMaxWidth(),
        )
        Text(
            "鸿蒙无线调试页显示的是宿主机地址（如 192.168.2.70:42555）；容器内探测到的 $detectedIp 不可用于直连。",
            style = MaterialTheme.typography.bodySmall,
            color = Sky.TextDim,
        )
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TextButton(onClick = { hostIp = detectedIp }) { Text("填入探测值") }
            TextButton(onClick = { hostIp = ""; port = DEFAULT_PORT }) { Text("恢复默认") }
        }

        SectionTitle("保活")
        Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column {
                Text("后台音频保活", style = MaterialTheme.typography.bodyMedium)
                Text("静音前台服务，不占用音频焦点",
                    style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
            }
            Switch(
                checked = keepAlive,
                onCheckedChange = {
                    keepAlive = it
                    prefs.edit().putBoolean("keep_alive", it).apply()
                    if (it && local == LocalTunnel.RUNNING) TunnelService.start(context)
                    if (!it) TunnelService.stop(context)
                },
                colors = SwitchDefaults.colors(checkedThumbColor = Sky.Void, checkedTrackColor = Sky.Star),
            )
        }

        SectionTitle("配对")
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            OutlinedButton(
                onClick = {
                    scanner.launch(
                        ScanOptions().setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                            .setPrompt("对准网页上的配对码").setBeepEnabled(false)
                    )
                },
                shape = RoundedCornerShape(12.dp),
                modifier = Modifier.weight(1f),
            ) { Text(if (paired) "重新扫码" else "扫码配对") }
            OutlinedButton(
                onClick = { gallery.launch("image/*") },
                shape = RoundedCornerShape(12.dp),
                modifier = Modifier.weight(1f),
            ) { Text("相册识别") }
        }

        TextButton(onClick = {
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
        }) { Text("解绑设备", color = Sky.Alert) }
    }
}

@Composable
private fun StatusHero(headline: String, caption: String, accent: androidx.compose.ui.graphics.Color) {
    Column(
        Modifier
            .fillMaxWidth()
            .background(
                Brush.horizontalGradient(listOf(accent.copy(alpha = 0.18f), Sky.Surface)),
                RoundedCornerShape(16.dp),
            )
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        Text(headline, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
        Text(caption, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
    }
}

@Composable
private fun SectionTitle(text: String) {
    Text(text, style = MaterialTheme.typography.labelLarge, color = Sky.Nebula)
}

@Composable
private fun fieldColors() = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = Sky.Star,
    unfocusedBorderColor = Sky.Outline,
    focusedLabelColor = Sky.Star,
    cursorColor = Sky.Star,
)

@Composable
fun UnpairedHint() {
    Column(
        Modifier.fillMaxWidth().padding(24.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Text("请先在「连接」页扫码绑定设备", style = MaterialTheme.typography.titleMedium)
        Text(
            "绑定后才能启停云端任务与查看运行日志。",
            style = MaterialTheme.typography.bodySmall,
            color = Sky.TextDim,
        )
    }
}

private fun detectWlanIp(): String = runCatching {
    java.net.NetworkInterface.getNetworkInterfaces().toList()
        .flatMap { it.inetAddresses.toList() }
        .firstOrNull { !it.isLoopbackAddress && it is java.net.Inet4Address }
        ?.hostAddress
}.getOrNull() ?: "未探测到"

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
