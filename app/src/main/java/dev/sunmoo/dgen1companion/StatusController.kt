package dev.sunmoo.dgen1companion

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.Typeface
import android.util.Log
import android.view.MotionEvent
import kotlinx.coroutines.delay
import org.ethereumphone.terminalsdk.TerminalSDK
import org.ethereumphone.terminalsdk.display.MiniDisplayTouchHandler
import java.util.concurrent.atomic.AtomicLong

object StatusController {
    private const val TAG = "Dgen1Companion"

    @Volatile
    private var sdk: TerminalSDK? = null

    private val stateGeneration = AtomicLong(0L)

    @Volatile
    var onBackscreenFocusOrca: (() -> Unit)? = null

    @Volatile
    var onBackscreenAckLed: (() -> Unit)? = null

    @Synchronized
    fun getSdk(context: Context): TerminalSDK {
        return sdk ?: TerminalSDK(context.applicationContext).also { sdk = it }
    }

    suspend fun clearAll(context: Context) {
        stateGeneration.incrementAndGet()
        val terminal = getSdk(context)
        terminal.led?.clear()
        terminal.dismissDisplay()
    }

    fun showLedProgress(context: Context, filledCount: Int, colorHex: String = "#2563EB") {
        val terminal = getSdk(context)
        val count = filledCount.coerceIn(0, 9)
        if (count == 0) {
            terminal.led?.clear()
            return
        }
        val grid = Array(3) { row ->
            Array(3) { col ->
                val idx = row * 3 + col
                if (idx < count) colorHex else "#000000"
            }
        }
        terminal.led?.setCustomPattern(grid)
    }

    fun showLedCenterDot(context: Context, colorHex: String = "#10B981") {
        val terminal = getSdk(context)
        val grid = Array(3) { row ->
            Array(3) { col ->
                if (row == 1 && col == 1) colorHex else "#000000"
            }
        }
        terminal.led?.setCustomPattern(grid)
    }

    suspend fun applyV2State(
        context: Context,
        state: String,
        ledMode: String,
        ledCount: Int,
        colorHex: String,
        title: String = "",
        subtitle: String = "",
    ): String {
        val gen = stateGeneration.incrementAndGet()
        val terminal = getSdk(context)
        val mode = ledMode.trim().lowercase()
        val normalized = state.trim().lowercase()
        val color = colorHex.ifBlank { "#2563EB" }
        val ledOk = terminal.isLedAvailable
        val dispOk = terminal.isDisplayAvailable
        Log.i(TAG, "applyV2State gen=$gen state=$normalized mode=$mode count=$ledCount title=$title")

        val badge = when (normalized) {
            "blocked", "needs_input" -> "NEEDS YOU"
            "working" -> "WORKING"
            "done", "unread_done" -> "DONE"
            "error" -> "ERROR"
            else -> ""
        }

        when (mode) {
            "off" -> {
                terminal.led?.clear()
                terminal.dismissDisplay()
            }
            "all" -> {
                terminal.led?.setAllColor(color)
                showCard(terminal, color, badge.ifBlank { "ALERT" }, title.ifBlank { "Orca" }, subtitle)
            }
            "count" -> {
                showLedProgress(context, ledCount, color)
                showCard(terminal, color, badge.ifBlank { "WORKING" }, title.ifBlank { "Running" }, subtitle)
            }
            "flash_then_dot" -> {
                showCard(terminal, color, badge.ifBlank { "DONE" }, title.ifBlank { "Complete" }, subtitle)
                terminal.led?.flashSuccess()
                delay(1500)
                if (stateGeneration.get() == gen) {
                    showLedCenterDot(context, color)
                }
            }
            "dot" -> {
                showLedCenterDot(context, color)
                showCard(terminal, color, badge.ifBlank { "DONE" }, title.ifBlank { "Complete" }, subtitle)
            }
            else -> {
                return applyState(context, normalized, title, subtitle)
            }
        }
        return "v2 state=$normalized mode=$mode led=$ledOk display=$dispOk"
    }

    suspend fun applyState(
        context: Context,
        state: String,
        title: String = "",
        subtitle: String = "",
    ): String {
        val gen = stateGeneration.incrementAndGet()
        val terminal = getSdk(context)
        val normalized = state.trim().lowercase()
        val ledOk = terminal.isLedAvailable
        val dispOk = terminal.isDisplayAvailable
        Log.i(TAG, "applyState gen=$gen state=$normalized led=$ledOk display=$dispOk title=$title")

        when (normalized) {
            "working" -> {
                terminal.led?.setAllColor("#2563EB")
                showCard(terminal, "#2563EB", "WORKING", title.ifBlank { "Agent Running" }, subtitle)
            }
            "blocked", "needs_input" -> {
                terminal.led?.setAllColor("#F59E0B")
                showCard(terminal, "#F59E0B", "NEEDS YOU", title.ifBlank { "Approval Needed" }, subtitle)
            }
            "done" -> {
                showCard(terminal, "#10B981", "DONE", title.ifBlank { "Task Complete" }, subtitle)
                terminal.led?.flashSuccess()
                delay(1500)
                if (stateGeneration.get() == gen) {
                    terminal.led?.clear()
                }
            }
            "error" -> {
                terminal.led?.setAllColor("#EF4444")
                showCard(terminal, "#EF4444", "ERROR", title.ifBlank { "Action Failed" }, subtitle)
            }
            "clear", "idle", "off" -> {
                terminal.led?.clear()
                terminal.dismissDisplay()
            }
            else -> {
                terminal.led?.setAllColor("#8B5CF6")
                showCard(terminal, "#8B5CF6", normalized.uppercase(), title.ifBlank { "Agent Status" }, subtitle)
            }
        }
        return "state=$normalized led=$ledOk display=$dispOk"
    }

    private suspend fun showCard(
        terminal: TerminalSDK,
        accentHex: String,
        badge: String,
        title: String,
        subtitle: String,
    ) {
        if (!terminal.isDisplayAvailable) return
        val bmp = renderCard(accentHex, badge, title, subtitle)
        val touchListener = MiniDisplayTouchHandler.OnTouchListener { x, _, action ->
            if (action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_DOWN) {
                if (x < TerminalSDK.DISPLAY_WIDTH / 2f) {
                    Log.i(TAG, "Backscreen touch LEFT -> ack & clear LED")
                    stateGeneration.incrementAndGet()
                    terminal.led?.clear()
                    onBackscreenAckLed?.invoke()
                } else {
                    Log.i(TAG, "Backscreen touch RIGHT -> focus Orca")
                    onBackscreenFocusOrca?.invoke()
                }
            }
        }
        terminal.showOnDisplay(bmp, touchListener)
    }

    private fun renderCard(
        accentHex: String,
        badge: String,
        title: String,
        subtitle: String,
    ): Bitmap {
        val w = TerminalSDK.DISPLAY_WIDTH
        val h = TerminalSDK.DISPLAY_HEIGHT
        val bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bmp)
        canvas.drawColor(Color.BLACK)

        val accent = try {
            Color.parseColor(accentHex)
        } catch (_: Exception) {
            Color.WHITE
        }

        val barPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = accent }
        canvas.drawRoundRect(RectF(8f, 10f, 20f, (h - 10).toFloat()), 6f, 6f, barPaint)

        val badgePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = accent
            textSize = 24f
            typeface = Typeface.create(Typeface.MONOSPACE, Typeface.BOLD)
        }
        canvas.drawText(badge.take(18), 34f, 40f, badgePaint)

        val titlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = Color.WHITE
            textSize = 30f
            typeface = Typeface.create(Typeface.SANS_SERIF, Typeface.BOLD)
        }
        canvas.drawText(title.take(24), 34f, 84f, titlePaint)

        if (subtitle.isNotBlank()) {
            val subPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = Color.LTGRAY
                textSize = 21f
                typeface = Typeface.SANS_SERIF
            }
            canvas.drawText(subtitle.take(32), 34f, 120f, subPaint)
        }

        return bmp
    }
}
