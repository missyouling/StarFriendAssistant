package com.mozuiapp.sfa.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.sp
import kotlin.math.sin
import kotlin.random.Random

/**
 * 深空星海主题。
 *
 * 配色取"夜空 + 星辉"：底色近黑的深蓝，主色为星蓝，次色为星云紫，点缀青色星芒。
 * 对比度按 WCAG 正文 4.5:1 设计：正文 #E8ECF8 对底 #070B18 约 15:1；
 * 次要文字 #93A1BF 约 6.2:1，仍在阈值以上。
 * 刻意不引入图片资源：星野由 Canvas 确定性绘制，包体与启动开销都可控。
 */
object Sky {
    val Void = Color(0xFF070B18)
    val Deep = Color(0xFF0B1224)
    val Surface = Color(0xFF111A31)
    val SurfaceAlt = Color(0xFF16203C)
    val Outline = Color(0xFF2A3859)
    val Star = Color(0xFF6C8CFF)
    val Nebula = Color(0xFFA78BFA)
    val Comet = Color(0xFF22D3EE)
    val Aurora = Color(0xFF34D399)
    val Alert = Color(0xFFFF7B72)
    val Text = Color(0xFFE8ECF8)
    val TextDim = Color(0xFF93A1BF)
}

private val CosmicColors = darkColorScheme(
    primary = Sky.Star,
    onPrimary = Color(0xFF06101F),
    primaryContainer = Color(0xFF1B2A55),
    onPrimaryContainer = Sky.Text,
    secondary = Sky.Nebula,
    onSecondary = Color(0xFF120A24),
    secondaryContainer = Color(0xFF2A1F4A),
    onSecondaryContainer = Sky.Text,
    tertiary = Sky.Comet,
    onTertiary = Color(0xFF04141A),
    background = Sky.Void,
    onBackground = Sky.Text,
    surface = Sky.Surface,
    onSurface = Sky.Text,
    surfaceVariant = Sky.SurfaceAlt,
    onSurfaceVariant = Sky.TextDim,
    outline = Sky.Outline,
    error = Sky.Alert,
    onError = Color(0xFF2A0A08),
)

private val CosmicType = Typography().let { base ->
    base.copy(
        headlineSmall = base.headlineSmall.copy(fontSize = 22.sp, letterSpacing = 0.6.sp),
        titleMedium = base.titleMedium.copy(letterSpacing = 0.3.sp),
        bodySmall = base.bodySmall.copy(lineHeight = 18.sp),
    )
}

@Composable
fun SfaTheme(content: @Composable () -> Unit) {
    // 星野主题固定走深色；系统浅色下也保持深空观感（品牌一致性优先于跟随系统）
    val dark = isSystemInDarkTheme()
    MaterialTheme(
        colorScheme = CosmicColors,
        typography = CosmicType,
    ) {
        Box(Modifier.fillMaxSize()) {
            StarField(dim = !dark)
            // 关键：用 Surface 提供 contentColor。
            // 设置页等二级页面不经过 Scaffold，若没有这层 Surface，
            // LocalContentColor 会退化成默认黑色，叠在深空底色上就是"深底黑字"。
            androidx.compose.material3.Surface(
                color = Color.Transparent,
                contentColor = Sky.Text,
            ) {
                content()
            }
        }
    }
}

/** 确定性星野：固定种子保证每次渲染一致，避免闪烁。 */
@Composable
private fun StarField(dim: Boolean) {
    val stars = remember {
        val random = Random(20261215)
        List(90) { Triple(random.nextFloat(), random.nextFloat(), 0.4f + random.nextFloat() * 1.4f) }
    }
    Canvas(Modifier.fillMaxSize()) {
        drawRect(
            Brush.verticalGradient(
                listOf(Sky.Void, Sky.Deep, Color(0xFF0A0F1E)),
            )
        )
        // 顶部一层极淡的星云光晕，模拟银河边缘
        drawRect(
            Brush.radialGradient(
                colors = listOf(Sky.Nebula.copy(alpha = 0.10f), Color.Transparent),
                center = Offset(size.width * 0.78f, size.height * 0.08f),
                radius = size.minDimension * 0.85f,
            )
        )
        stars.forEachIndexed { index, (fx, fy, radius) ->
            // 用正弦错开亮度，形成轻微的呼吸感（不依赖动画，减少功耗）
            val twinkle = 0.55f + 0.45f * sin(index.toFloat())
            drawCircle(
                color = if (index % 7 == 0) Sky.Comet.copy(alpha = 0.55f * twinkle)
                else Color.White.copy(alpha = (if (dim) 0.30f else 0.55f) * twinkle),
                radius = radius,
                center = Offset(fx * size.width, fy * size.height),
            )
        }
    }
}
