package com.mozuiapp.sfa.ui

import androidx.compose.foundation.clickable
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
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.mozuiapp.sfa.domain.Redactor
import com.mozuiapp.sfa.net.ApiClient
import com.mozuiapp.sfa.net.SecureStore
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject

@Composable
fun ConfigScreen() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val store = remember { SecureStore(context) }
    val api = remember { ApiClient(store) }

    var groups by remember { mutableStateOf<JSONArray?>(null) }
    var error by remember { mutableStateOf("") }
    var saving by remember { mutableStateOf(false) }
    val values = remember { mutableStateMapOf<String, Any>() }

    fun load() {
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching { api.config() }
            }
            result.onSuccess { body ->
                val config = body.optJSONObject("config") ?: JSONObject()
                config.keys().forEach { key -> values[key] = config.get(key) }
                groups = body.optJSONObject("schema")?.optJSONArray("groups") ?: JSONArray()
            }.onFailure { error = Redactor.clean(it.message) }
        }
    }

    fun save() {
        saving = true
        scope.launch {
            val payload = JSONObject().apply { values.forEach { (k, v) -> put(k, v) } }
            val result = withContext(Dispatchers.IO) { runCatching { api.saveConfig(payload) } }
            saving = false
            result.onSuccess { error = "已保存，下一轮生效" }
                .onFailure { error = "保存失败：" + Redactor.clean(it.message) }
        }
    }

    if (!store.paired()) {
        UnpairedHint()
        return
    }
    LaunchedEffect(Unit) { load() }

    Column(
        Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Text("配置", style = MaterialTheme.typography.headlineSmall)
        Text("仅包含邮件通知；WOL 与备用推送已停用。", style = MaterialTheme.typography.bodySmall)
        if (error.isNotBlank()) Text(error, style = MaterialTheme.typography.bodySmall)

        val json = groups
        if (json == null) {
            Text("加载中…")
            return@Column
        }
        for (gi in 0 until json.length()) {
            val group = json.optJSONObject(gi) ?: continue
            Text(group.optString("title"), style = MaterialTheme.typography.titleMedium)
            val items = group.optJSONArray("items") ?: continue
            for (ii in 0 until items.length()) {
                val item = items.optJSONObject(ii) ?: continue
                ConfigItem(item, values)
            }
        }
        Button(onClick = { save() }, enabled = !saving, modifier = Modifier.fillMaxWidth()) {
            Text(if (saving) "保存中…" else "保存配置")
        }
    }
}

@Composable
private fun ConfigItem(item: JSONObject, values: MutableMap<String, Any>) {
    val key = item.optString("key")
    val label = item.optString("label")
    when (item.optString("type")) {
        "bool" -> Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Text(label)
            Switch(
                checked = values[key] == true,
                onCheckedChange = { values[key] = it },
            )
        }
        "choice" -> {
            Text(label)
            val choices = item.optJSONArray("choices") ?: JSONArray()
            for (ci in 0 until choices.length()) {
                val choice = choices.optString(ci)
                Row(
                    Modifier.fillMaxWidth().clickable { values[key] = choice },
                ) {
                    RadioButton(selected = values[key] == choice, onClick = { values[key] = choice })
                    Text(choice)
                }
            }
        }
        else -> OutlinedTextField(
            value = values[key]?.toString() ?: "",
            onValueChange = { text -> text.toIntOrNull()?.let { values[key] = it } },
            label = { Text(label) },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            modifier = Modifier.fillMaxWidth(),
        )
    }
}

@Composable
fun UnpairedHint() {
    Column(Modifier.fillMaxWidth().padding(24.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text("请先在连接页扫码绑定设备", style = MaterialTheme.typography.titleMedium)
        Text("绑定后才能读写云端配置与启停任务。", style = MaterialTheme.typography.bodySmall)
    }
}
