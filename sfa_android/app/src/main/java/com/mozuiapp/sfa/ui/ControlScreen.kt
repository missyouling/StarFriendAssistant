package com.mozuiapp.sfa.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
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
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.mozuiapp.sfa.domain.Redactor
import com.mozuiapp.sfa.net.ApiClient
import com.mozuiapp.sfa.net.SecureStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

private val STATUS_LABEL = mapOf(
    "idle" to "未运行",
    "starting" to "启动中",
    "running" to "运行中",
    "stopping" to "停止中",
    "stopped" to "已停止",
    "failed" to "已失败",
)

@Composable
fun ControlScreen() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }

    var online by remember { mutableStateOf(false) }
    var status by remember { mutableStateOf("idle") }
    var message by remember { mutableStateOf("") }
    var capacity by remember { mutableStateOf("") }
    var note by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }

    fun refresh() {
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    val link = api.linkStatus()
                    val task = api.task()
                    Triple(link.optBoolean("online", false), task.optJSONObject("task"),
                           task.optJSONObject("capacity"))
                }
            }
            result.onSuccess { (isOnline, task, cap) ->
                online = isOnline
                task?.let {
                    status = it.optString("status", "idle")
                    message = it.optString("message", "")
                }
                cap?.let { capacity = "${it.optInt("running")} / ${it.optInt("max")}" }
            }.onFailure { note = Redactor.clean(it.message) }
        }
    }

    fun act(path: String, okText: String) {
        busy = true
        note = ""
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    when (path) {
                        "start" -> api.startTask()
                        "stop" -> api.stopTask()
                        else -> api.restartTask()
                    }
                }
            }
            busy = false
            result.onSuccess {
                note = okText
                refresh()
            }.onFailure { note = "操作失败：" + Redactor.clean(it.message) }
        }
    }

    val paired = store.paired()
    if (!paired) {
        UnpairedHint()
        return
    }

    LaunchedEffect(Unit) {
        refresh()
        while (true) {
            delay(5000)
            refresh()
        }
    }

    val running = status in setOf("running", "starting", "stopping")

    Column(
        Modifier.fillMaxWidth().padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp),
    ) {
        Text("控制", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)

        Column(
            Modifier.fillMaxWidth()
                .background(
                    androidx.compose.ui.graphics.Brush.horizontalGradient(
                        listOf(
                            (if (running) Sky.Aurora else Sky.Star).copy(alpha = 0.18f),
                            Sky.Surface,
                        )
                    ),
                    RoundedCornerShape(16.dp),
                )
                .padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Text(
                "任务：" + (STATUS_LABEL[status] ?: status),
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.SemiBold,
            )
            Text(
                "隧道：" + (if (online) "已在线" else "离线") + "　·　并发：" + capacity.ifBlank { "—" },
                style = MaterialTheme.typography.bodySmall,
                color = Sky.TextDim,
            )
            if (message.isNotBlank()) {
                Text(message, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
            }
        }

        if (note.isNotBlank()) {
            Text(note, style = MaterialTheme.typography.bodySmall, color = Sky.TextDim)
        }
        if (!online) {
            Text("隧道未在线，请先在「连接」页完成配对并启动隧道。",
                style = MaterialTheme.typography.bodySmall, color = Sky.Alert)
        }

        Button(
            onClick = { act("start", "已发送启动请求") },
            enabled = online && !busy,
            shape = RoundedCornerShape(14.dp),
            colors = ButtonDefaults.buttonColors(containerColor = Sky.Star),
            modifier = Modifier.fillMaxWidth(),
        ) { Text("启动任务", fontWeight = FontWeight.Medium) }

        OutlinedButton(
            onClick = { act("stop", "已发送停止请求") },
            enabled = !busy,
            shape = RoundedCornerShape(14.dp),
            modifier = Modifier.fillMaxWidth(),
        ) { Text("停止任务") }

        OutlinedButton(
            onClick = { act("restart", "已发送重启请求") },
            enabled = online && !busy,
            shape = RoundedCornerShape(14.dp),
            modifier = Modifier.fillMaxWidth(),
        ) { Text("重启任务") }

        Text(
            "重启会先干净停止再启动，用于任务卡住时恢复；需要隧道在线。",
            style = MaterialTheme.typography.bodySmall,
            color = Sky.TextDim,
        )
    }
}
