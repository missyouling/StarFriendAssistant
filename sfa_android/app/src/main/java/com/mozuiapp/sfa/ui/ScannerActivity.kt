package com.mozuiapp.sfa.ui

import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.os.Bundle
import android.view.View
import com.journeyapps.barcodescanner.CaptureActivity
import com.journeyapps.barcodescanner.DecoratedBarcodeView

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
        val root = findViewById<View>(android.R.id.content)
        val barcode = findViewById<DecoratedBarcodeView>(com.journeyapps.barcodescanner.R.id.zxing_barcode_scanner)
        root.addView(SquareOverlay(barcode))
    }

    private inner class SquareOverlay(private val barcode: DecoratedBarcodeView) : View(this@ScannerActivity) {
        private val dim = Paint().apply { color = Color.parseColor("#CC050914") }
        private val corner = Paint().apply {
            color = Sky.Comet
            style = Paint.Style.STROKE
            strokeWidth = 6f
            isAntiAlias = true
        }
        private val laser = Paint().apply {
            color = Sky.Comet
            strokeWidth = 3f
            isAntiAlias = true
        }
        private val frame = RectF()
        private var phase = 0f
        private val step = 6f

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
            listOf(
                Triple(frame.left, frame.top, 1f to 1f),
                Triple(frame.right, frame.top, -1f to 1f),
                Triple(frame.left, frame.bottom, 1f to -1f),
                Triple(frame.right, frame.bottom, -1f to -1f),
            ).forEach { (x, y, dir) ->
                canvas.drawLine(x, y, x + arm * dir.first, y, corner)
                canvas.drawLine(x, y, x, y + arm * dir.second, corner)
            }

            // 扫描线：在方框内上下往复
            phase += step
            if (phase > side) phase = 0f
            canvas.drawLine(frame.left + 2f, frame.top + phase, frame.right - 2f, frame.top + phase, laser)
            postInvalidateDelayed(16)
        }
    }
}
