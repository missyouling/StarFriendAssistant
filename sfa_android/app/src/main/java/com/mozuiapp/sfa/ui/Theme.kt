package com.mozuiapp.sfa.ui

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable

/**
 * A1 阶段只给一套浅色配色，深色适配随四模块一起做（设计文档第 5 节）。
 * 刻意不引入动态取色：卓易通下的壁纸/主题服务不一定可用。
 */
@Composable
fun SfaTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = lightColorScheme(), content = content)
}