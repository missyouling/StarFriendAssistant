package com.mozuiapp.sfa

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Link
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Subject
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.font.FontWeight
import com.mozuiapp.sfa.ui.ConnectScreen
import com.mozuiapp.sfa.ui.ControlScreen
import com.mozuiapp.sfa.ui.LogsScreen
import com.mozuiapp.sfa.ui.SettingsScreen
import com.mozuiapp.sfa.ui.SfaTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // 兜底：即便 Compose 首帧抛异常，也留一个纯文本界面，避免"闪退无从查"
        runCatching {
            setContent { SfaTheme { SfaApp() } }
        }.onFailure { error ->
            setContent {
                androidx.compose.material3.Text(
                    "启动失败：" + (error.javaClass.simpleName) + "\n" +
                        (error.message ?: ""),
                    modifier = Modifier.padding(24.dp),
                    color = androidx.compose.ui.graphics.Color.Red,
                )
            }
        }
    }
}

private enum class SfaTab(val label: String, val icon: ImageVector) {
    Connect("连接", Icons.Filled.Link),
    Control("控制", Icons.Filled.PlayArrow),
    Log("日志", Icons.Filled.Subject),
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun SfaApp() {
    var current by remember { mutableIntStateOf(0) }
    var showSettings by remember { mutableStateOf(false) }
    val prefs = androidx.compose.ui.platform.LocalContext.current
        .getSharedPreferences("sfa_ui", 0)

    var hostIp by remember { mutableStateOf(prefs.getString("host_ip", "") ?: "") }
    var port by remember { mutableStateOf(prefs.getString("hdc_port", "42555") ?: "42555") }
    var keepAlive by remember { mutableStateOf(prefs.getBoolean("keep_alive", true)) }
    var autoReconnect by remember { mutableStateOf(prefs.getBoolean("auto_reconnect", true)) }
    var running by remember { mutableStateOf(false) }
    var settingsNotice by remember { mutableStateOf("") }
    var autoRestartKey by remember { mutableIntStateOf(0) }
    val tabs = SfaTab.entries

    var savedHost by remember { mutableStateOf(hostIp) }
    var savedPort by remember { mutableStateOf(port) }

    fun persist() {
        prefs.edit()
            .putString("host_ip", hostIp)
            .putString("hdc_port", port)
            .putBoolean("keep_alive", keepAlive)
            .putBoolean("auto_reconnect", autoReconnect)
            .apply()
    }

    if (showSettings) {
        SettingsScreen(
            hostIp = hostIp,
            port = port,
            keepAlive = keepAlive,
            autoReconnect = autoReconnect,
            onHostChange = { hostIp = it; persist() },
            onPortChange = { port = it; persist() },
            onKeepAliveChange = { keepAlive = it; persist() },
            onAutoReconnectChange = { autoReconnect = it; persist() },
            onUnbind = { showSettings = false; running = false },
            onBack = {
                showSettings = false
                // 只有地址/端口真的变了才提示需要重启隧道，未修改时保持无感
                val changed = savedHost != hostIp || savedPort != port
                savedHost = hostIp
                savedPort = port
                if (changed && running) {
                    // 自动平滑重启，不再让用户去找不存在的"重启隧道"按钮
                    settingsNotice = "调试地址已更新，正在重连隧道…"
                    autoRestartKey += 1
                } else if (changed) {
                    settingsNotice = "设置已保存"
                }
            },
        )
        return
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("星友助手", fontWeight = FontWeight.SemiBold) },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent),
            )
        },
        bottomBar = {
            NavigationBar(containerColor = Color.Transparent) {
                tabs.forEachIndexed { index, tab ->
                    NavigationBarItem(
                        selected = current == index,
                        onClick = { current = index },
                        icon = { Icon(tab.icon, contentDescription = tab.label) },
                        label = { Text(tab.label) },
                    )
                }
            }
        },
    ) { inner ->
        Box(Modifier.fillMaxSize().padding(inner)) {
            when (current) {
                0 -> ConnectScreen(
                    notice = settingsNotice,
                    autoRestartKey = autoRestartKey,
                    hostIp = hostIp,
                    port = port,
                    keepAlive = keepAlive,
                    autoReconnect = autoReconnect,
                    onOpenSettings = { showSettings = true },
                    onTunnelState = { running = it },
                )
                1 -> ControlScreen()
                else -> LogsScreen()
            }
        }
    }
}
