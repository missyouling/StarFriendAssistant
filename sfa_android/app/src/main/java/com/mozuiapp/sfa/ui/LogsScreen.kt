package com.mozuiapp.sfa.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.mozuiapp.sfa.domain.Redactor
import com.mozuiapp.sfa.net.ApiClient
import com.mozuiapp.sfa.net.SecureStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.Request
import okhttp3.sse.EventSource
import okhttp3.sse.EventSourceListener
import okhttp3.sse.EventSources
import org.json.JSONObject

private const val MAX_LINES = 500

@Composable
fun LogsScreen() {
    val context = LocalContext.current
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }
    val lines = remember { mutableStateListOf<String>() }
    val listState = rememberLazyListState()
    val scope = rememberCoroutineScope()
    var cursor by remember { mutableStateOf(0) }
    var autoScroll by remember { mutableStateOf(true) }
    var source by remember { mutableStateOf<EventSource?>(null) }

    fun append(batch: List<String>) {
        lines.addAll(batch.map { Redactor.clean(it) })
        while (lines.size > MAX_LINES) lines.removeAt(0)
    }

    if (!store.paired()) {
        UnpairedHint()
        return
    }

    LaunchedEffect(Unit) {
        withContext(Dispatchers.IO) {
            runCatching {
                val body: JSONObject = api.logs(0)
                val arr = body.optJSONArray("lines")
                val history = buildList {
                    if (arr != null) {
                        for (i in 0 until arr.length()) {
                            add(arr.optJSONObject(i)?.optString("text").orEmpty())
                        }
                    }
                }
                cursor = body.optInt("cursor", 0)
                withContext(Dispatchers.Main) { append(history) }
            }
        }
    }

    DisposableEffect(Unit) {
        val request = Request.Builder()
            .url(api.sseUrl() + "?cursor=" + cursor)
            .header("Accept", "text/event-stream")
            .apply { api.authHeader()?.let { header("Authorization", it) } }
            .build()
        val listener = object : EventSourceListener() {
            override fun onEvent(eventSource: EventSource, id: String?, type: String?, data: String) {
                // 心跳是注释行，okhttp-sse 不会回调；这里只处理 data
                runCatching {
                    val body = JSONObject(data)
                    val arr = body.optJSONArray("lines") ?: return
                    val batch = buildList {
                        for (i in 0 until arr.length()) {
                            add(arr.optJSONObject(i)?.optString("text").orEmpty())
                        }
                    }
                    cursor = body.optInt("cursor", cursor)
                    append(batch)
                }
            }
        }
        source = EventSources.createFactory(api.streamClient()).newEventSource(request, listener)
        onDispose {
            source?.cancel()
            source = null
        }
    }

    LaunchedEffect(lines.size, autoScroll) {
        if (autoScroll && lines.isNotEmpty()) {
            listState.animateScrollToItem(lines.size - 1)
        }
    }

    Column(
        Modifier.fillMaxWidth().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Text("日志", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)

        Column(
            Modifier.fillMaxWidth()
                .background(Sky.Surface, RoundedCornerShape(16.dp))
                .padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Row(
                Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = androidx.compose.ui.Alignment.CenterVertically,
            ) {
                Text(
                    "${lines.size} 条 · 上限 $MAX_LINES",
                    style = MaterialTheme.typography.bodySmall,
                    color = Sky.TextDim,
                )
                Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                    OutlinedButton(
                        onClick = { autoScroll = !autoScroll },
                        shape = RoundedCornerShape(10.dp),
                    ) { Text(if (autoScroll) "暂停滚动" else "恢复滚动") }
                    OutlinedButton(
                        onClick = { lines.clear() },
                        shape = RoundedCornerShape(10.dp),
                    ) { Text("清屏") }
                }
            }
            LazyColumn(
                state = listState,
                modifier = Modifier.fillMaxWidth(),
                verticalArrangement = Arrangement.spacedBy(2.dp),
            ) {
                items(lines) { line ->
                    Text(
                        line,
                        style = MaterialTheme.typography.bodySmall,
                        fontFamily = FontFamily.Monospace,
                        color = Sky.Text,
                    )
                }
            }
        }
    }
}
