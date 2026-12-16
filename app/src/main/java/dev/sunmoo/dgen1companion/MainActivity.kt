package dev.sunmoo.dgen1companion

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Color
import android.os.Bundle
import android.text.InputType
import android.util.Log
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.view.inputmethod.InputMethodManager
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
import java.net.HttpURLConnection
import java.net.URL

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

    private inner class HardwareBridge {
        @JavascriptInterface
        fun syncV2(
            state: String,
            ledMode: String,
            ledCount: Int,
            colorHex: String,
            title: String,
            subtitle: String,
            syncKey: String,
        ) {
            if (syncKey.isBlank() || syncKey == lastHardwareSyncKey) return
            lastHardwareSyncKey = syncKey
            scope.launch(Dispatchers.IO) {
                StatusController.applyV2State(
                    this@MainActivity,
                    state,
                    ledMode,
                    ledCount,
                    colorHex,
                    title,
                    subtitle,
                )
            }
        }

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
            lastHardwareSyncKey = ""
            scope.launch(Dispatchers.IO) {
                StatusController.clearAll(this@MainActivity)
            }
        }

        @JavascriptInterface
        fun hideKeyboard() {
            runOnUiThread {
                val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
                val token = currentFocus?.windowToken ?: webView.windowToken
                imm?.hideSoftInputFromWindow(token, 0)
                window.insetsController?.hide(WindowInsets.Type.ime())
                applyImmersiveMode()
            }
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

        StatusController.onBackscreenFocusOrca = {
            scope.launch(Dispatchers.IO) {
                postSimpleAction("focus_orca")
            }
        }
        StatusController.onBackscreenAckLed = {
            scope.launch(Dispatchers.IO) {
                postSimpleAction("ack_led")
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
        root.setOnApplyWindowInsetsListener { view, insets ->
            val imeBottom = insets.getInsets(WindowInsets.Type.ime()).bottom
            view.setPadding(0, 0, 0, imeBottom)
            insets
        }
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
                            webView.evaluateJavascript("window.onRedKeyPress && window.onRedKeyPress()", null)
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
        StatusController.onBackscreenAckLed = null
        redKeySingleTapJob?.cancel()
        loadJob?.cancel()
        retryJob?.cancel()
        scope.cancel()
        webView.stopLoading()
        webView.destroy()
        super.onDestroy()
    }
}
