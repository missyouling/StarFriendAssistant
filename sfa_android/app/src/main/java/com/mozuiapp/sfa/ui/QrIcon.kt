package com.mozuiapp.sfa.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp

/**
 * 手绘扫码图标。
 *
 * 不依赖 material-icons-extended 的 QrCodeScanner（该库已从依赖里移除），
 * 用 Canvas 画四角取景框 + 中间扫描线，语义上比放大镜直观。
 */
@Composable
fun QrScanIcon(
    tint: Color = Sky.Text,
    modifier: Modifier = Modifier,
    description: String = "扫描配对码",
) {
    Canvas(
        modifier = modifier
            .size(24.dp)
            .semantics { contentDescription = description },
    ) {
        val w = size.width
        val h = size.height
        val stroke = w * 0.09f
        val arm = w * 0.26f
        val pad = stroke / 2

        // 四角
        drawLine(tint, Offset(pad, pad), Offset(pad + arm, pad), strokeWidth = stroke)
        drawLine(tint, Offset(pad, pad), Offset(pad, pad + arm), strokeWidth = stroke)
        drawLine(tint, Offset(w - pad, pad), Offset(w - pad - arm, pad), strokeWidth = stroke)
        drawLine(tint, Offset(w - pad, pad), Offset(w - pad, pad + arm), strokeWidth = stroke)
        drawLine(tint, Offset(pad, h - pad), Offset(pad + arm, h - pad), strokeWidth = stroke)
        drawLine(tint, Offset(pad, h - pad), Offset(pad, h - pad - arm), strokeWidth = stroke)
        drawLine(tint, Offset(w - pad, h - pad), Offset(w - pad - arm, h - pad), strokeWidth = stroke)
        drawLine(tint, Offset(w - pad, h - pad), Offset(w - pad, h - pad - arm), strokeWidth = stroke)

        // 中间扫描线
        drawLine(
            tint,
            Offset(w * 0.28f, h * 0.5f),
            Offset(w * 0.72f, h * 0.5f),
            strokeWidth = stroke * 0.8f,
        )
        // 一个极简的方块，暗示"码"
        drawRect(
            tint,
            topLeft = Offset(w * 0.40f, h * 0.60f),
            size = Size(w * 0.20f, h * 0.20f),
            style = Stroke(width = stroke * 0.7f),
        )
    }
}
