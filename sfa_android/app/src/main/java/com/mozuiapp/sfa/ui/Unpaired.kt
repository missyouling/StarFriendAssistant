package com.mozuiapp.sfa.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp

/** 未绑定时的统一占位，避免三个页面各写一份文案。 */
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
