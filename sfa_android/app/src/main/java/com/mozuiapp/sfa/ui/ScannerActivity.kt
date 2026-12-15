package com.mozuiapp.sfa.ui

import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.os.Bundle
import android.view.View
import android.view.ViewGroup
import com.journeyapps.barcodescanner.CaptureActivity
import com.journeyapps.barcodescanner.DecoratedBarcodeView
import com.mozuiapp.sfa.R

/**
 * 正方形取景的扫码页。
 *
 * zxing-android-embedded 默认是横贯全屏的长条取景框；这里在它之上叠一层自绘遮罩：
 * 居中 1:1 方框、四角高亮、缓慢下移的扫描线，其余区域压暗。
 * 只做视觉，不接管解码逻辑，避免动到库内部行为。
 */
class ScannerActivity : CaptureActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val root = findViewById<ViewGroup>(android.R.id.content)
        val barcode = findViewById<DecoratedBarcodeView>(R.id.zxing_barcode_scanner)
        root.addView(SquareOverlay())
    }

    private inner class SquareOverlay : View(this@ScannerActivity) {
        // 注意：Paint.color 要的是 android.graphics.Color 的 Int，不是 Compose 的 Color
        private val dim = Paint().apply { color = Color.parseColor("#CC050914") }
        private val corner = Paint().apply {
            color = ACCENT
            style = Paint.Style.STROKE
            strokeWidth = 6f
            isAntiAlias = true
        }
        private val laser = Paint().apply {
            color = ACCENT
            strokeWidth = 3f
            isAntiAlias = true
        }
        private val frame = RectF()
        private var phase = 0f

        override fun onDraw(canvas: Canvas) {
            val side = minOf(width, height) * 0.72f
            val left = (width - side) / 2f
            val top = (height - side) / 2f
            frame.set(left, top, left + side, top + side)

            // 四块遮罩，挖出中间方框
            canvas.drawRect(0f, 0f, width.toFloat(), frame.top, dim)
            canvas.drawRect(0f, frame.bottom, width.toFloat(), height.toFloat(), dim)
            canvas.drawRect(0f, frame.top, frame.left, frame.bottom, dim)
            canvas.drawRect(frame.right, frame.top, width.toFloat(), frame.bottom, dim)

            // 四角高亮，每段长 12% 边长
            val arm = side * 0.12f
            canvas.drawLine(frame.left, frame.top, frame.left + arm, frame.top, corner)
            canvas.drawLine(frame.left, frame.top, frame.left, frame.top + arm, corner)
            canvas.drawLine(frame.right, frame.top, frame.right - arm, frame.top, corner)
            canvas.drawLine(frame.right, frame.top, frame.right, frame.top + arm, corner)
            canvas.drawLine(frame.left, frame.bottom, frame.left + arm, frame.bottom, corner)
            canvas.drawLine(frame.left, frame.bottom, frame.left, frame.bottom - arm, corner)
            canvas.drawLine(frame.right, frame.bottom, frame.right - arm, frame.bottom, corner)
            canvas.drawLine(frame.right, frame.bottom, frame.right, frame.bottom - arm, corner)

            // 扫描线：在方框内上下往复
            phase += 6f
            if (phase > side) phase = 0f
            canvas.drawLine(frame.left + 2f, frame.top + phase, frame.right - 2f, frame.top + phase, laser)
            postInvalidateDelayed(16)
        }
    }

    private companion object {
        /** 与主题里的星芒青一致（Sky.Comet = #22D3EE）。 */
        const val ACCENT = 0xFF22D3EE.toInt()
    }
}
