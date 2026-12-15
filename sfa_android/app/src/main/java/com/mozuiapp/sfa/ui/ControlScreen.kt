package com.mozuiapp.sfa.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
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
import androidx.compose.ui.unit.dp
import com.mozuiapp.sfa.domain.Redactor
import com.mozuiapp.sfa.net.ApiClient
import com.mozuiapp.sfa.net.SecureStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

@Composable
fun ControlScreen() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }

    var online by remember { mutableStateOf(false) }
    var taskStatus by remember { mutableStateOf("未运行") }
    var taskMessage by remember { mutableStateOf("") }
    var note by remember { mutableStateOf("") }

    fun refresh() {
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    val link = api.linkStatus()
                    val task = api.task()
                    Pair(link.optBoolean("online", false), task.optJSONObject("task"))
                }
            }
            result.onSuccess { (isOnline, task) ->
                online = isOnline
                if (task != null) {
                    taskStatus = task.optString("status", "idle")
                    taskMessage = task.optString("message", "")
                }
            }.onFailure { note = Redactor.clean(it.message) }
        }
    }

    val paired = store.paired()
    if (!paired) {
        UnpairedHint()
        return
    }
    LaunchedEffect(Unit) {
        while (true) {
            refresh()
            delay(5000)
        }
    }

    Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("启动", style = MaterialTheme.typography.headlineSmall)
        Text("隧道：${if (online) "已在线" else "离线"}")
        Text("任务：$taskStatus")
        if (taskMessage.isNotBlank()) Text(taskMessage, style = MaterialTheme.typography.bodySmall)
        if (!online) Text("隧道未在线，请先回连接页完成配对与连接后再启动任务。",
            style = MaterialTheme.typography.bodySmall)
        if (note.isNotBlank()) Text(note, style = MaterialTheme.typography.bodySmall)

        Button(
            onClick = {
                if (!online) {
                    note = "隧道未在线，已拦截启动"
                    return@Button
                }
                scope.launch {
                    val result = withContext(Dispatchers.IO) { runCatching { api.startTask() } }
                    result.onSuccess { note = "已发送启动请求" }
                        .onFailure { note = "启动失败：" + Redactor.clean(it.message) }
                    refresh()
                }
            },
            enabled = online,
            modifier = Modifier.fillMaxWidth(),
        ) { Text("启动任务") }

        OutlinedButton(
            onClick = {
                scope.launch {
                    val result = withContext(Dispatchers.IO) { runCatching { api.stopTask() } }
                    result.onSuccess { note = "已发送停止请求" }
                        .onFailure { note = "停止失败：" + Redactor.clean(it.message) }
                    refresh()
                }
            },
            modifier = Modifier.fillMaxWidth(),
        ) { Text("停止任务") }
    }
}
