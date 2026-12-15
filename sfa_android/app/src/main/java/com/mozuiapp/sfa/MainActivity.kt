package com.mozuiapp.sfa

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Link
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Subject
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.unit.dp
import com.mozuiapp.sfa.ui.ConfigScreen
import com.mozuiapp.sfa.ui.ConnectScreen
import com.mozuiapp.sfa.ui.ControlScreen
import com.mozuiapp.sfa.ui.LogsScreen
import com.mozuiapp.sfa.ui.SfaTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            SfaTheme { SfaApp() }
        }
    }
}

private enum class SfaTab(val label: String, val icon: ImageVector, val hint: String) {
    Connect("连接", Icons.Filled.Link, "扫码配对并保持隧道"),
    Config("配置", Icons.Filled.Settings, "云端应用功能配置"),
    Task("启动", Icons.Filled.PlayArrow, "云端任务启停"),
    Log("日志", Icons.Filled.Subject, "云端运行日志"),
}

/**
 * A1 骨架：只有四个 Tab 与占位说明，不接网络、不接 frpc。
 * 这样能先把「CI 能出 APK」这条链路跑通，再逐个 Tab 填实现。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun SfaApp() {
    var current by remember { mutableIntStateOf(0) }
    val tabs = SfaTab.entries

    Scaffold(
        topBar = { TopAppBar(title = { Text("星友助手") }) },
        bottomBar = {
            NavigationBar {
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
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(inner)
                .padding(24.dp),
            verticalArrangement = Arrangement.Center,
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            when (current) {
                0 -> ConnectScreen()
                1 -> ConfigScreen()
                2 -> ControlScreen()
                3 -> LogsScreen()
                else -> {
                    Text(text = tabs[current].label, style = MaterialTheme.typography.headlineMedium)
                    Text(
                        text = tabs[current].hint,
                        style = MaterialTheme.typography.bodyMedium,
                        modifier = Modifier.padding(top = 8.dp),
                    )
                }
            }
        }
    }
}