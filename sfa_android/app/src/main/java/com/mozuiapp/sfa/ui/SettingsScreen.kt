package com.mozuiapp.sfa.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.activity.compose.BackHandler
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp

/** 二级设置页：调试地址、端口、保活、自动重连、解绑。 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsScreen(
    hostIp: String,
    port: String,
    keepAlive: Boolean,
    autoReconnect: Boolean,
    onHostChange: (String) -> Unit,
    onPortChange: (String) -> Unit,
    onKeepAliveChange: (Boolean) -> Unit,
    onAutoReconnectChange: (Boolean) -> Unit,
    onUnbind: () -> Unit,
    onBack: () -> Unit,
) {
    var confirmUnbind by remember { mutableStateOf(false) }
    var toast by remember { mutableStateOf("") }

    // 系统侧滑/物理返回键也要能回主页
    BackHandler { onBack() }

    Scaffold(
        containerColor = androidx.compose.ui.graphics.Color.Transparent,
        topBar = {
            TopAppBar(
                title = { Text("设置", fontWeight = FontWeight.SemiBold) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            Icons.Filled.ArrowBack,
                            contentDescription = "返回连接页",
                            tint = Sky.Comet,
                        )
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = androidx.compose.ui.graphics.Color.Transparent,
                    titleContentColor = Sky.Text,
                    navigationIconContentColor = Sky.Comet,
                ),
            )
        },
    ) { inner ->
    Column(
        Modifier.fillMaxWidth().padding(inner).verticalScroll(rememberScrollState()).padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {

        if (toast.isNotBlank()) {
            Text(toast, style = MaterialTheme.typography.bodySmall, color = Sky.Aurora)
        }

        SectionLabel("宿主机调试地址")
        OutlinedTextField(
            value = hostIp,
            onValueChange = { onHostChange(it.take(64)); toast = "调试地址已保存" },
            label = { Text("调试 IP") },
            placeholder = { Text("留空走 127.0.0.1") },
            singleLine = true,
            shape = RoundedCornerShape(12.dp),
            colors = settingsFieldColors(),
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = port,
            onValueChange = { value -> onPortChange(value.filter { it.isDigit() }.take(5)); toast = "调试端口已保存" },
            label = { Text("调试端口") },
            singleLine = true,
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            shape = RoundedCornerShape(12.dp),
            colors = settingsFieldColors(),
            modifier = Modifier.fillMaxWidth(),
        )
        Text(
            "鸿蒙「无线调试」页显示的是宿主机地址；默认端口 42555。修改后返回会自动重启隧道。",
            style = MaterialTheme.typography.bodySmall,
            color = Sky.TextDim,
        )

        SectionLabel("运行")
        ToggleRow("后台音频保活", "静音前台服务，不占用音频焦点", keepAlive, onKeepAliveChange)
        ToggleRow("自动重连隧道", "断网或切换 Wi-Fi/流量后自动恢复", autoReconnect, onAutoReconnectChange)

        SectionLabel("设备")
        OutlinedButton(
            onClick = { confirmUnbind = true },
            shape = RoundedCornerShape(12.dp),
            modifier = Modifier.fillMaxWidth(),
        ) { Text("解绑设备", color = Sky.Alert) }
        Text(
            "解绑会吊销服务端凭据并清除本机加密存储，需要重新扫码配对。",
            style = MaterialTheme.typography.bodySmall,
            color = Sky.TextDim,
        )
    }
    }

    if (confirmUnbind) {
        AlertDialog(
            onDismissRequest = { confirmUnbind = false },
            title = { Text("确认解绑？") },
            text = { Text("解绑后需要重新扫码才能使用，云端任务会停止。") },
            confirmButton = {
                TextButton(onClick = {
                    confirmUnbind = false
                    onUnbind()
                }) { Text("确认解绑", color = Sky.Alert) }
            },
            dismissButton = {
                TextButton(onClick = { confirmUnbind = false }) { Text("取消") }
            },
            containerColor = Sky.Surface,
        )
    }
}

@Composable
private fun ToggleRow(label: String, hint: String, checked: Boolean, onChange: (Boolean) -> Unit) {
    Row(
        Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f).padding(end = 12.dp)) {
            Text(label, style = MaterialTheme.typography.bodyMedium, color = Sky.Text)
            Text(hint, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
        }
        Switch(
            checked = checked,
            onCheckedChange = onChange,
            colors = SwitchDefaults.colors(checkedThumbColor = Sky.Void, checkedTrackColor = Sky.Star),
        )
    }
}

@Composable
private fun SectionLabel(text: String) {
    Text(text, style = MaterialTheme.typography.labelLarge, color = Sky.Nebula)
}

@Composable
private fun settingsFieldColors() = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = Sky.Star,
    unfocusedBorderColor = Sky.Outline,
    focusedLabelColor = Sky.Star,
    cursorColor = Sky.Star,
)
