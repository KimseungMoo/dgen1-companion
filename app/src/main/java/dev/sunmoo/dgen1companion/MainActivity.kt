package dev.sunmoo.dgen1companion

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Color
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Bundle
import android.speech.tts.TextToSpeech
import android.text.InputType
import android.util.Log
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.webkit.JavascriptInterface
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean

class MainActivity : Activity() {
    companion object {
        private const val PREFS_NAME = "dgen1_hud_prefs"
        private const val KEY_CUSTOM_URL = "custom_url"
        private val DEFAULT_ENDPOINTS = listOf(
            "http://100.90.188.79:8765/",
            "http://192.168.0.232:8765/",
            "http://127.0.0.1:8765/",
        )
        private const val BG_COLOR = "#0C0C0B"
        private const val RETRY_INTERVAL_MS = 5_000L
        private const val PROBE_TIMEOUT_MS = 900
        private const val SAMPLE_RATE = 16000
        private const val MAX_RECORD_BYTES = SAMPLE_RATE * 2 * 30 // 30s 16-bit mono
    }

    private val scope = CoroutineScope(Dispatchers.Main + SupervisorJob())
    private var loadJob: Job? = null
    private var retryJob: Job? = null
    private var redKeySingleTapJob: Job? = null
    private var lastRedKeyDownMs: Long = 0L
    private var isOffline = false
    private var loadFailedForCurrentAttempt = false
    private var activeUrl: String = DEFAULT_ENDPOINTS.first()
    @Volatile
    private var lastHardwareSyncKey: String = ""
    private val isRecordingAudio = AtomicBoolean(false)
    private var recordJob: Job? = null
    private val pcmBufferLock = Any()
    private var pcmStream: ByteArrayOutputStream? = null
    private var tts: TextToSpeech? = null
    @Volatile
    private var ttsReady = false

    private inner class HardwareBridge {
        @JavascriptInterface
        fun syncState(state: String, title: String, subtitle: String, syncKey: String) {
            if (syncKey.isBlank() || syncKey == lastHardwareSyncKey) return
            lastHardwareSyncKey = syncKey
            scope.launch(Dispatchers.IO) {
                StatusController.applyState(this@MainActivity, state, title, subtitle)
            }
        }

        @JavascriptInterface
        fun clearLed() {
            scope.launch(Dispatchers.IO) {
                StatusController.getSdk(this@MainActivity).led?.clear()
            }
        }

        @JavascriptInterface
        fun setLedProgress(filled: Int, colorHex: String) {
            scope.launch(Dispatchers.IO) {
                StatusController.showLedProgress(
                    this@MainActivity,
                    filled,
                    colorHex.ifBlank { "#FF4D1F" },
                )
            }
        }

        @JavascriptInterface
        fun speakText(text: String) {
            val clean = text.trim()
            if (clean.isEmpty() || !ttsReady) return
            runOnUiThread {
                tts?.speak(clean.take(240), TextToSpeech.QUEUE_FLUSH, null, "dgen1_reply")
            }
        }

        @JavascriptInterface
        fun openOrcaApp() {
            runOnUiThread {
                val launch = packageManager.getLaunchIntentForPackage("dev.orca.app")
                if (launch != null) {
                    startActivity(launch)
                }
            }
        }

        @JavascriptInterface
        fun startRecording() {
            runOnUiThread { beginAudioRecording() }
        }

        @JavascriptInterface
        fun stopRecordingAndTranscribe() {
            runOnUiThread { finishRecordingAndTranscribe() }
        }

        @JavascriptInterface
        fun cancelRecording() {
            runOnUiThread { abortAudioRecording() }
        }
    }

    private lateinit var webView: WebView
    private lateinit var offlineOverlay: LinearLayout
    private lateinit var statusView: TextView
    private lateinit var endpointHintView: TextView
    private lateinit var urlInput: EditText

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        tts = TextToSpeech(this) { status ->
            if (status == TextToSpeech.SUCCESS) {
                tts?.language = Locale.KOREAN
                ttsReady = true
            }
        }
        StatusController.onBackscreenFocusOrca = {
            scope.launch(Dispatchers.IO) {
                postSimpleAction("focus_orca")
            }
        }

        val bgColor = Color.parseColor(BG_COLOR)
        val root = FrameLayout(this).apply {
            setBackgroundColor(bgColor)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
        }

        webView = WebView(this).apply {
            setBackgroundColor(bgColor)
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            )
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                cacheMode = WebSettings.LOAD_NO_CACHE
            }
            addJavascriptInterface(HardwareBridge(), "Dgen1Hardware")
            webViewClient = object : WebViewClient() {
                override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                    super.onPageStarted(view, url, favicon)
                    if (url?.startsWith("http") == true) {
                        loadFailedForCurrentAttempt = false
                    }
                }

                override fun onReceivedError(
                    view: WebView?,
                    request: WebResourceRequest?,
                    error: WebResourceError?,
                ) {
                    super.onReceivedError(view, request, error)
                    if (request?.isForMainFrame == true) {
                        loadFailedForCurrentAttempt = true
                        showOfflineState("Failed: $activeUrl")
                    }
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (!loadFailedForCurrentAttempt && url?.startsWith("http") == true) {
                        showOnlineState()
                    }
                }
            }
        }
        root.addView(webView)

        offlineOverlay = buildOfflineOverlay(bgColor)
        offlineOverlay.visibility = View.GONE
        root.addView(offlineOverlay)

        setContentView(root)
        applyImmersiveMode()
        probeAndLoadDashboard()
    }

    private fun normalizeEndpoint(raw: String): String {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return ""
        val withScheme = if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
            trimmed
        } else {
            "http://$trimmed"
        }
        val withoutTrail = withScheme.trimEnd('/')
        val hasPort = withoutTrail.substringAfter("://").contains(":")
        return if (hasPort) "$withoutTrail/" else "$withoutTrail:8765/"
    }

    private fun candidateEndpoints(): List<String> {
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val saved = normalizeEndpoint(prefs.getString(KEY_CUSTOM_URL, "") ?: "")
        val list = mutableListOf<String>()
        if (saved.isNotEmpty()) list.add(saved)
        for (ep in DEFAULT_ENDPOINTS) {
            if (ep !in list) list.add(ep)
        }
        return list
    }

    private fun probeHealth(baseUrl: String): Boolean {
        return try {
            val url = URL("${baseUrl.trimEnd('/')}/health")
            val conn = (url.openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = PROBE_TIMEOUT_MS
                readTimeout = PROBE_TIMEOUT_MS
                useCaches = false
            }
            try {
                conn.responseCode in 200..299
            } finally {
                conn.disconnect()
            }
        } catch (_: Exception) {
            false
        }
    }

    private fun buildOfflineOverlay(bgColor: Int): LinearLayout {
        val sdk = StatusController.getSdk(this)
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val saved = prefs.getString(KEY_CUSTOM_URL, "") ?: ""

        val overlay = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(bgColor)
            setPadding(32, 28, 32, 28)
            gravity = Gravity.CENTER
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            )
        }

        val title = TextView(this).apply {
            text = "Orca Offline"
            textSize = 22f
            setTextColor(Color.parseColor("#F3F2EC"))
            gravity = Gravity.CENTER
            setPadding(0, 0, 0, 6)
        }
        overlay.addView(title)

        endpointHintView = TextView(this).apply {
            text = "Tailscale 100.90.188.79:8765 / LAN 192.168.0.232:8765"
            textSize = 13f
            setTextColor(Color.parseColor("#96948C"))
            gravity = Gravity.CENTER
            setPadding(0, 0, 0, 10)
        }
        overlay.addView(endpointHintView)

        statusView = TextView(this).apply {
            text = "LED ${sdk.isLedAvailable}  |  Backscreen ${sdk.isDisplayAvailable}"
            textSize = 13f
            setTextColor(Color.parseColor("#96948C"))
            gravity = Gravity.CENTER
            setPadding(0, 0, 0, 14)
        }
        overlay.addView(statusView)

        val inputRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply {
                bottomMargin = 14
            }
        }

        urlInput = EditText(this).apply {
            hint = "IP or URL (e.g. 100.90.188.79:8765)"
            setText(saved)
            textSize = 13f
            setTextColor(Color.parseColor("#F3F2EC"))
            setHintTextColor(Color.parseColor("#6E6C66"))
            setBackgroundColor(Color.parseColor("#181816"))
            setPadding(16, 12, 16, 12)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            isSingleLine = true
            layoutParams = LinearLayout.LayoutParams(
                0,
                LinearLayout.LayoutParams.WRAP_CONTENT,
                1f,
            ).apply {
                marginEnd = 8
            }
        }
        inputRow.addView(urlInput)

        val connectBtn = Button(this).apply {
            text = "Connect"
            isAllCaps = false
            setOnClickListener {
                val normalized = normalizeEndpoint(urlInput.text?.toString() ?: "")
                prefs.edit().putString(KEY_CUSTOM_URL, normalized).apply()
                probeAndLoadDashboard()
            }
        }
        inputRow.addView(connectBtn)
        overlay.addView(inputRow)

        val testButtons = listOf(
            "Working" to Triple("working", "Antigravity", "Running task"),
            "Blocked" to Triple("blocked", "Needs Approval", "Check Orca"),
            "Done" to Triple("done", "Task Complete", "Ready"),
            "Clear" to Triple("clear", "", ""),
        )

        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            )
        }

        for ((label, payload) in testButtons) {
            val btn = Button(this).apply {
                text = label
                textSize = 12f
                isAllCaps = false
                layoutParams = LinearLayout.LayoutParams(
                    0,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    1f,
                ).apply {
                    marginStart = 4
                    marginEnd = 4
                }
                setOnClickListener {
                    scope.launch {
                        val res = withContext(Dispatchers.IO) {
                            StatusController.applyState(
                                this@MainActivity,
                                payload.first,
                                payload.second,
                                payload.third,
                            )
                        }
                        statusView.text = res
                    }
                }
            }
            row.addView(btn)
        }
        overlay.addView(row)

        return overlay
    }

    private fun applyImmersiveMode() {
        window.insetsController?.apply {
            hide(WindowInsets.Type.statusBars() or WindowInsets.Type.navigationBars())
            systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }
    }

    private fun probeAndLoadDashboard() {
        retryJob?.cancel()
        retryJob = null
        loadJob?.cancel()
        loadFailedForCurrentAttempt = false

        val candidates = candidateEndpoints()
        loadJob = scope.launch {
            val reachable = withContext(Dispatchers.IO) {
                candidates.firstOrNull { probeHealth(it) }
            }
            if (reachable != null) {
                activeUrl = reachable
                webView.loadUrl(reachable)
            } else {
                showOfflineState("Tried: ${candidates.joinToString(", ") { it.removePrefix("http://").trimEnd('/') }}")
            }
        }
    }

    private fun showOfflineState(detail: String) {
        isOffline = true
        endpointHintView.text = detail
        webView.visibility = View.INVISIBLE
        offlineOverlay.visibility = View.VISIBLE
        scheduleAutoRetry()
    }

    private fun showOnlineState() {
        isOffline = false
        retryJob?.cancel()
        retryJob = null
        offlineOverlay.visibility = View.GONE
        webView.visibility = View.VISIBLE
    }

    private fun scheduleAutoRetry() {
        retryJob?.cancel()
        retryJob = scope.launch {
            delay(RETRY_INTERVAL_MS)
            if (isOffline) {
                probeAndLoadDashboard()
            }
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) {
            Log.i("Dgen1Companion", "dispatchKeyEvent keyCode=${event.keyCode} scanCode=${event.scanCode}")
            if (
                event.keyCode == KeyEvent.KEYCODE_F2 ||
                event.keyCode == KeyEvent.KEYCODE_F9 ||
                event.keyCode == KeyEvent.KEYCODE_F11
            ) {
                val now = android.os.SystemClock.uptimeMillis()
                if (now - lastRedKeyDownMs <= 450L) {
                    // Double-press reserved for dGEN1 native laser; cancel pending single-tap.
                    redKeySingleTapJob?.cancel()
                    redKeySingleTapJob = null
                    lastRedKeyDownMs = 0L
                } else {
                    lastRedKeyDownMs = now
                    redKeySingleTapJob?.cancel()
                    redKeySingleTapJob = scope.launch {
                        delay(420L)
                        if (!isOffline) {
                            webView.evaluateJavascript("window.openVoiceNote && window.openVoiceNote()", null)
                        }
                    }
                }
            }
        }
        return super.dispatchKeyEvent(event)
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) {
            applyImmersiveMode()
        }
    }

    override fun onResume() {
        super.onResume()
        applyImmersiveMode()
        if (isOffline) {
            probeAndLoadDashboard()
        }
    }

    override fun onPause() {
        super.onPause()
        retryJob?.cancel()
        retryJob = null
    }

    private fun notifyVoiceStatus(status: String) {
        webView.evaluateJavascript("window.onVoiceStatus && window.onVoiceStatus(${JSONObject.quote(status)})", null)
    }

    private fun notifyVoiceTranscribed(text: String, error: String = "") {
        webView.evaluateJavascript(
            "window.onVoiceTranscribed && window.onVoiceTranscribed(${JSONObject.quote(text)}, ${JSONObject.quote(error)})",
            null,
        )
    }

    @SuppressLint("MissingPermission")
    private fun beginAudioRecording() {
        if (isRecordingAudio.get()) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            notifyVoiceTranscribed("", "Mic permission required")
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 101)
            return
        }
        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        if (minBuf <= 0) {
            notifyVoiceTranscribed("", "Mic init failed")
            return
        }
        val recorder = AudioRecord(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            minBuf * 2,
        )
        if (recorder.state != AudioRecord.STATE_INITIALIZED) {
            recorder.release()
            notifyVoiceTranscribed("", "Mic unavailable")
            return
        }

        val out = ByteArrayOutputStream()
        synchronized(pcmBufferLock) { pcmStream = out }
        isRecordingAudio.set(true)
        notifyVoiceStatus("recording")

        recordJob = scope.launch(Dispatchers.IO) {
            try {
                StatusController.getSdk(this@MainActivity).led?.setAllColor("#FF4D1F")
                recorder.startRecording()
                val buf = ByteArray(minBuf)
                while (isRecordingAudio.get()) {
                    val read = recorder.read(buf, 0, buf.size)
                    if (read > 0) {
                        synchronized(pcmBufferLock) {
                            if (out.size() + read <= MAX_RECORD_BYTES) {
                                out.write(buf, 0, read)
                            } else {
                                isRecordingAudio.set(false)
                            }
                        }
                    }
                }
            } catch (e: Exception) {
                Log.e("Dgen1Companion", "AudioRecord error", e)
            } finally {
                try {
                    if (recorder.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                        recorder.stop()
                    }
                } catch (_: Exception) {
                }
                recorder.release()
                StatusController.getSdk(this@MainActivity).led?.clear()
            }
        }
    }

    private fun abortAudioRecording() {
        isRecordingAudio.set(false)
        recordJob?.cancel()
        recordJob = null
        synchronized(pcmBufferLock) { pcmStream = null }
        notifyVoiceStatus("idle")
    }

    private fun finishRecordingAndTranscribe() {
        if (!isRecordingAudio.getAndSet(false)) return
        notifyVoiceStatus("transcribing")
        val jobToJoin = recordJob
        recordJob = null

        scope.launch {
            jobToJoin?.join()
            val pcmBytes = synchronized(pcmBufferLock) {
                val data = pcmStream?.toByteArray() ?: ByteArray(0)
                pcmStream = null
                data
            }
            if (pcmBytes.size < 1600) {
                notifyVoiceTranscribed("", "Recording too short")
                return@launch
            }
            val wavBytes = wrapPcmAsWav(pcmBytes, SAMPLE_RATE, 1, 16)
            val (text, err) = withContext(Dispatchers.IO) {
                uploadWavForTranscription(wavBytes)
            }
            notifyVoiceTranscribed(text, err)
        }
    }

    private fun wrapPcmAsWav(pcm: ByteArray, sampleRate: Int, channels: Int, bitsPerSample: Int): ByteArray {
        val byteRate = sampleRate * channels * bitsPerSample / 8
        val blockAlign = (channels * bitsPerSample / 8).toShort()
        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN).apply {
            put("RIFF".toByteArray())
            putInt(36 + pcm.size)
            put("WAVE".toByteArray())
            put("fmt ".toByteArray())
            putInt(16)
            putShort(1) // PCM
            putShort(channels.toShort())
            putInt(sampleRate)
            putInt(byteRate)
            putShort(blockAlign)
            putShort(bitsPerSample.toShort())
            put("data".toByteArray())
            putInt(pcm.size)
        }.array()
        return ByteArray(44 + pcm.size).also {
            System.arraycopy(header, 0, it, 0, 44)
            System.arraycopy(pcm, 0, it, 44, pcm.size)
        }
    }

    private fun uploadWavForTranscription(wav: ByteArray): Pair<String, String> {
        return try {
            val url = URL("${activeUrl.trimEnd('/')}/api/transcribe?lang=ko")
            val conn = (url.openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 5000
                readTimeout = 25000
                setRequestProperty("Content-Type", "audio/wav")
                setFixedLengthStreamingMode(wav.size)
            }
            try {
                conn.outputStream.use { it.write(wav) }
                val stream = if (conn.responseCode in 200..299) conn.inputStream else conn.errorStream
                val body = stream?.bufferedReader()?.use { it.readText() } ?: ""
                val json = JSONObject(body)
                if (json.optBoolean("ok", false)) {
                    json.optString("text", "") to ""
                } else {
                    "" to json.optString("error", "Transcribe failed (${conn.responseCode})")
                }
            } finally {
                conn.disconnect()
            }
        } catch (e: Exception) {
            "" to "STT error: ${e.message ?: "network"}"
        }
    }

    private fun postSimpleAction(action: String) {
        try {
            val url = URL("${activeUrl.trimEnd('/')}/api/action")
            val body = JSONObject().put("action", action).toString().toByteArray(Charsets.UTF_8)
            val conn = (url.openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 2500
                readTimeout = 2500
                setRequestProperty("Content-Type", "application/json")
                setFixedLengthStreamingMode(body.size)
            }
            try {
                conn.outputStream.use { it.write(body) }
                conn.responseCode
            } finally {
                conn.disconnect()
            }
        } catch (_: Exception) {
        }
    }

    override fun onDestroy() {
        StatusController.onBackscreenFocusOrca = null
        tts?.stop()
        tts?.shutdown()
        tts = null
        isRecordingAudio.set(false)
        redKeySingleTapJob?.cancel()
        recordJob?.cancel()
        loadJob?.cancel()
        retryJob?.cancel()
        scope.cancel()
        webView.stopLoading()
        webView.destroy()
        super.onDestroy()
    }
}
