package com.mozuiapp.sfa.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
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

private typealias LocalTunnel = com.mozuiapp.sfa.frp.TunnelStateHolder.Phase

@Composable
fun ConnectScreen(
    notice: String = "",
    autoRestartKey: Int = 0,
    hostIp: String,
    port: String,
    keepAlive: Boolean,
    autoReconnect: Boolean,
    onOpenSettings: () -> Unit,
    onTunnelState: (Boolean) -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }

    // 隧道状态以 TunnelStateHolder 为准，切 Tab / 进设置页都不会丢
    val snapshot by com.mozuiapp.sfa.frp.TunnelStateHolder.state.collectAsState()
    val local = snapshot.phase
    var serverOnline by remember { mutableStateOf(false) }
    var detail by remember { mutableStateOf("") }
    // 独立探测结果：只由「测试本机调试端口」或启动时触发，sync() 不会碰它
    var probeResults by remember { mutableStateOf<List<com.mozuiapp.sfa.ui.ProbeResult>>(emptyList()) }
    var probing by remember { mutableStateOf(false) }
    var diagText by remember { mutableStateOf("") }
    var dialSummary by remember { mutableStateOf("") }
    var diagOpen by remember { mutableStateOf(false) }

    fun runProbe() {
        val localPort = port.toIntOrNull()
        if (localPort == null || localPort !in 1..65535) {
            probeResults = emptyList()
            detail = "调试端口无效，无法探测"
            return
        }
        probing = true
        scope.launch {
            val results = withContext(Dispatchers.IO) {
                val list = mutableListOf(com.mozuiapp.sfa.ui.PortProbe.probe("127.0.0.1", localPort))
                val host = hostIp.trim()
                if (host.isNotBlank() && host != "127.0.0.1") {
                    list += com.mozuiapp.sfa.ui.PortProbe.probe(host, localPort)
                }
                // 对照组：能通说明容器出网正常，那么端口 ECONNREFUSED 就是真的没人监听
                list += com.mozuiapp.sfa.ui.PortProbe.control()
                list
            }
            probeResults = results
            probing = false
            // 探测失败自动展开诊断，省掉手动点这一步
            if (results.any { !it.reachable }) {
                diagOpen = true
                loadDiag()
            }
        }
    }

    fun loadDiag() {
        scope.launch {
            val pair = withContext(Dispatchers.IO) {
                com.mozuiapp.sfa.frp.TunnelStateHolder.recentLog(context, 60) to
                    com.mozuiapp.sfa.frp.TunnelStateHolder.dialSummary(context)
            }
            diagText = pair.first
            dialSummary = pair.second
        }
    }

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

    fun stopTunnel(silent: Boolean = false) {
        scope.launch {
            withContext(Dispatchers.IO) { com.mozuiapp.sfa.frp.TunnelStateHolder.stop() }
            TunnelService.stop(context)
            serverOnline = false
            onTunnelState(false)
            if (!silent) detail = "隧道已停止"
        }
    }

    fun startTunnel() {
        val localPort = port.toIntOrNull()
        if (localPort == null || localPort !in 1..65535) {
            detail = "调试端口无效，请在设置里改为 1–65535"
            com.mozuiapp.sfa.frp.TunnelStateHolder.markFailed(detail)
            return
        }
        if (!store.paired()) {
            detail = "尚未绑定，请点右上角扫描配对码"
            return
        }
        detail = ""
        runProbe()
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
                        localIp = hostIp.trim().ifBlank { "127.0.0.1" },
                        hdcPort = localPort,
                        metadatas = mapOf("secret" to secret),
                        proxyMetadatas = mapOf("user" to obj.optString("user"), "secret" to secret),
                    )
                    com.mozuiapp.sfa.frp.TunnelStateHolder.start(
                        context,
                        config.toBridgeJson(localPort, context.cacheDir.absolutePath),
                    ).getOrThrow()
                }
            }
            result.onSuccess {
                onTunnelState(true)
                if (keepAlive) TunnelService.start(context)
                refreshServer()
            }.onFailure { error ->
                detail = Redactor.clean(error.message).ifBlank { "隧道启动失败" }
                onTunnelState(false)
            }
        }
    }

    val scanner = rememberLauncherForActivityResult(ScanContract()) { result ->
        val ticket = TicketParser.parse(result.contents)
        if (ticket == null) {
            detail = "二维码里没有配对票据"
            return@rememberLauncherForActivityResult
        }
        scope.launch {
            val outcome = withContext(Dispatchers.IO) {
                runCatching {
                    val (token, tunnelJson) = api.claim(ticket)
                    store.savePairing(token, tunnelJson)
                }
            }
            outcome.onSuccess {
                detail = "绑定成功"
                startTunnel()
            }.onFailure { detail = "绑定失败：" + Redactor.clean(it.message) }
        }
    }

    val gallery = rememberLauncherForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri == null) return@rememberLauncherForActivityResult
        scope.launch {
            val ticket = withContext(Dispatchers.IO) {
                runCatching { TicketParser.parse(decodeQr(context, uri)) }.getOrNull()
            }
            if (ticket == null) {
                detail = "图片里没有识别到配对码"
                return@launch
            }
            val outcome = withContext(Dispatchers.IO) {
                runCatching {
                    val (token, tunnelJson) = api.claim(ticket)
                    store.savePairing(token, tunnelJson)
                }
            }
            outcome.onSuccess { detail = "绑定成功"; startTunnel() }
                .onFailure { detail = "绑定失败：" + Redactor.clean(it.message) }
        }
    }

    // 设置页改了地址/端口并返回：若隧道在跑就自动平滑重启，不再提示点不存在的按钮
    LaunchedEffect(autoRestartKey) {
        if (autoRestartKey > 0 && local == LocalTunnel.RUNNING) {
            detail = "调试地址已更新，正在重连隧道…"
            stopTunnel(silent = true)
            delay(400)
            startTunnel()
        }
    }

    // 网络切换后自动重连：仅在「自动重连」开启且隧道处于运行意图时触发，退避 3 次
    androidx.compose.runtime.DisposableEffect(autoReconnect) {
        if (!autoReconnect) {
            return@DisposableEffect onDispose { }
        }
        val receiver = object : android.content.BroadcastReceiver() {
            override fun onReceive(context: android.content.Context?, intent: android.content.Intent?) {
                if (local == LocalTunnel.RUNNING || local == LocalTunnel.STARTING) {
                    scope.launch {
                        var attempt = 0
                        while (attempt < 3) {
                            delay(1500L * (attempt + 1))
                            val alive = withContext(Dispatchers.IO) {
                                runCatching {
                                    com.mozuiapp.sfa.frp.TunnelStateHolder.sync()
                                    com.mozuiapp.sfa.frp.TunnelStateHolder.state.value.phase ==
                                        com.mozuiapp.sfa.frp.TunnelStateHolder.Phase.RUNNING
                                }.getOrDefault(false)
                            }
                            if (alive) {
                                refreshServer()
                                return@launch
                            }
                            startTunnel()
                            attempt += 1
                        }
                    }
                }
            }
        }
        val filter = android.content.IntentFilter(TunnelService.ACTION_NETWORK_CHANGED)
        // targetSdk 34 起必须声明导出性，否则 registerReceiver 直接抛 SecurityException
        // （这就是 v0.1.3 一进首页就闪退的原因）。
        runCatching {
            androidx.core.content.ContextCompat.registerReceiver(
                context, receiver, filter,
                androidx.core.content.ContextCompat.RECEIVER_NOT_EXPORTED,
            )
        }
        onDispose { runCatching { context.unregisterReceiver(receiver) } }
    }

    // 轮询：点击启动后 1.5 秒一次直到在线；已在线则 10 秒低频
    LaunchedEffect(local, serverOnline) {
        if (!store.paired()) return@LaunchedEffect
        while (true) {
            com.mozuiapp.sfa.frp.TunnelStateHolder.sync()
            refreshServer()
            val waiting = local == LocalTunnel.RUNNING && !serverOnline
            delay(if (waiting) 1500 else 10_000)
        }
    }

    LaunchedEffect(Unit) {
        // 切回连接页/重进 App 时以 Go 侧真实状态为准，避免误显示"未启动"
        withContext(Dispatchers.IO) { com.mozuiapp.sfa.frp.TunnelStateHolder.sync() }
        refreshServer()
    }

    val paired = store.paired()
    val healthy = paired && local == LocalTunnel.RUNNING && serverOnline

    var crashText by remember { mutableStateOf<String?>(null) }
    var crashOpen by remember { mutableStateOf(false) }
    LaunchedEffect(Unit) {
        crashText = com.mozuiapp.sfa.app.SfaApplication.lastCrash(
            context.applicationContext as android.app.Application
        )
    }

    Column(
        Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text("连接", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)
            Row {
                IconButton(onClick = {
                    scanner.launch(
                        ScanOptions().setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                            .setPrompt("").setBeepEnabled(false)
                            .setCaptureActivity(ScannerActivity::class.java)
                    )
                }) { QrScanIcon(tint = Sky.Text) }
                IconButton(onClick = { gallery.launch("image/*") }) {
                    Icon(Icons.Filled.Refresh, contentDescription = "从相册识别", tint = Sky.Text)
                }
                IconButton(onClick = onOpenSettings) {
                    Icon(Icons.Filled.Settings, contentDescription = "设置", tint = Sky.Text)
                }
            }
        }

        StatusCard(
            healthy = healthy,
            paired = paired,
            local = local,
            serverOnline = serverOnline,
        )

        // 文案互斥：健康时不再显示"等待确认"这类过程话术
        val message = when {
            healthy -> "服务端已确认在线，可以到「控制」页启停任务。"
            local == LocalTunnel.FAILED -> detail
            local == LocalTunnel.STARTING -> "正在建立隧道…"
            local == LocalTunnel.RUNNING -> "隧道已建立，正在等待服务端确认。"
            paired -> "点下方按钮启动隧道。"
            else -> "点右上角扫描网页上的配对码完成绑定。"
        }
        if (notice.isNotBlank()) {
            Text(notice, style = MaterialTheme.typography.bodySmall, color = Sky.Aurora)
        }
        if (message.isNotBlank()) {
            Text(message, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
        }
        // ---- 本机调试端口探测（Kotlin 原生 Socket，独立于隧道状态机） ----
        Column(
            Modifier.fillMaxWidth()
                .background(Sky.Surface, RoundedCornerShape(12.dp))
                .padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(
                Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(
                    "本机调试端口探测",
                    style = MaterialTheme.typography.bodyMedium,
                    color = Sky.Text,
                )
                Text(
                    if (probing) "探测中…" else "测试",
                    style = MaterialTheme.typography.bodySmall,
                    color = Sky.Comet,
                    modifier = Modifier.clickable { if (!probing) runProbe() },
                )
            }
            if (probeResults.isEmpty()) {
                Text(
                    "点「测试」在手机上直连 127.0.0.1 与宿主机 IP，判断容器能否访问鸿蒙 hdc。",
                    style = MaterialTheme.typography.bodySmall,
                    color = Sky.TextDim,
                )
            } else {
                probeResults.forEach { result ->
                    Text(
                        result.render(),
                        style = MaterialTheme.typography.bodySmall,
                        fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                        color = if (result.reachable) Sky.Aurora else Sky.Alert,
                    )
                }
                val verdict = com.mozuiapp.sfa.ui.PortProbe.verdict(probeResults)
                if (verdict.isNotBlank()) {
                    Text(verdict, style = MaterialTheme.typography.bodySmall, color = Sky.Comet)
                }
                if (dialSummary.isNotBlank()) {
                    Text(
                        "frpc 拨号记录：",
                        style = MaterialTheme.typography.bodySmall,
                        color = Sky.TextDim,
                    )
                    Text(
                        dialSummary,
                        style = MaterialTheme.typography.bodySmall,
                        fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                        color = Sky.Alert,
                    )
                }
            }
        }

        // 隧道诊断：frpc 日志脱敏后折叠展示，是判断 dial 失败的唯一线索
        Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(
                if (diagOpen) "隧道诊断日志（点收起）" else "隧道诊断日志（点展开）",
                style = MaterialTheme.typography.bodySmall,
                color = Sky.Nebula,
                modifier = Modifier.clickable {
                    diagOpen = !diagOpen
                    if (diagOpen && diagText.isBlank()) loadDiag()
                },
            )
            if (diagOpen) {
                Text(
                    "刷新",
                    style = MaterialTheme.typography.bodySmall,
                    color = Sky.TextDim,
                    modifier = Modifier.clickable { loadDiag() },
                )
            }
        }
        if (diagOpen) {
            Column(
                Modifier.fillMaxWidth()
                    .background(Sky.Surface, RoundedCornerShape(12.dp))
                    .padding(12.dp),
            ) {
                Text(
                    diagText.ifBlank { "暂无日志（隧道尚未启动过）" },
                    style = MaterialTheme.typography.bodySmall,
                    fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                    color = Sky.TextDim,
                )
            }
        }

        Button(
            onClick = {
                if (local == LocalTunnel.RUNNING) stopTunnel() else startTunnel()
            },
            shape = RoundedCornerShape(14.dp),
            colors = ButtonDefaults.buttonColors(
                containerColor = if (local == LocalTunnel.RUNNING) Sky.SurfaceAlt else Sky.Star,
                contentColor = if (local == LocalTunnel.RUNNING) Sky.Text else Sky.Void,
            ),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                when (local) {
                    LocalTunnel.RUNNING -> "停止隧道"
                    LocalTunnel.STARTING -> "启动中…"
                    else -> "启动隧道"
                },
                fontWeight = FontWeight.Medium,
            )
        }

    }
}

@Composable
private fun StatusCard(healthy: Boolean, paired: Boolean, local: LocalTunnel, serverOnline: Boolean) {
    val pulse = rememberInfiniteTransition(label = "pulse")
    val breath by pulse.animateFloat(
        initialValue = 0.45f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(tween(1600), RepeatMode.Reverse),
        label = "breath",
    )
    val accent = when {
        healthy -> Sky.Aurora
        local == LocalTunnel.FAILED -> Sky.Alert
        local == LocalTunnel.STARTING -> Sky.Comet
        else -> Sky.Star
    }
    val headline = when {
        healthy -> "连接正常"
        !paired -> "未绑定设备"
        local == LocalTunnel.STARTING -> "正在连接"
        local == LocalTunnel.FAILED -> "连接失败"
        local == LocalTunnel.RUNNING -> "等待服务端确认"
        else -> "隧道未启动"
    }
    val caption = buildString {
        append(if (paired) "已绑定" else "未绑定")
        append("　·　本地 ").append(
            when (local) {
                LocalTunnel.RUNNING -> "运行中"
                LocalTunnel.STARTING -> "启动中"
                LocalTunnel.FAILED -> "失败"
                LocalTunnel.STOPPED -> "未启动"
            }
        )
        append("　·　服务端 ").append(if (serverOnline) "在线" else "离线")
    }

    Column(
        Modifier.fillMaxWidth()
            .background(
                Brush.horizontalGradient(listOf(accent.copy(alpha = 0.20f), Sky.Surface)),
                RoundedCornerShape(18.dp),
            )
            .padding(18.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            // 指示灯：连接中呼吸，健康时常亮
            Box(
                Modifier.size(10.dp)
                    .alpha(if (healthy) 1f else breath)
                    .background(accent, CircleShape),
            )
            Text(
                headline,
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.SemiBold,
                modifier = Modifier.padding(start = 10.dp),
            )
        }
        Text(caption, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
    }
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
