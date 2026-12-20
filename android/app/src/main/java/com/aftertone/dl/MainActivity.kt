package com.aftertone.dl

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import com.chaquo.python.Python
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var splashView: LinearLayout
    private lateinit var splashStatus: TextView
    private val mainHandler = Handler(Looper.getMainLooper())
    private var loaded = false

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) {
        startServiceAndLoad()
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun openFolder(path: String) {
            mainHandler.post {
                val display = path.ifBlank { "Music/Aftertone-DL" }
                Toast.makeText(this@MainActivity, "Saved in: $display", Toast.LENGTH_LONG).show()
                runCatching {
                    val intent = Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(
                            Uri.parse("content://com.android.externalstorage.documents/document/primary%3AMusic%2FAftertone-DL"),
                            "vnd.android.document/directory"
                        )
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    }
                    startActivity(intent)
                }
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, true)
        window.statusBarColor = Color.parseColor("#08060D")
        window.navigationBarColor = Color.parseColor("#08060D")

        val root = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#08060D"))
        }

        webView = WebView(this).apply {
            setBackgroundColor(Color.parseColor("#08060D"))
            visibility = View.INVISIBLE
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.loadsImagesAutomatically = true
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            addJavascriptInterface(AndroidBridge(), "AndroidBridge")
            webChromeClient = WebChromeClient()
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(
                    view: WebView?,
                    request: WebResourceRequest?
                ): Boolean {
                    val uri = request?.url ?: return false
                    if (uri.host == "127.0.0.1" || uri.host == "localhost") {
                        return false
                    }
                    runCatching { startActivity(Intent(Intent.ACTION_VIEW, uri)) }
                    return true
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (!loaded) {
                        loaded = true
                        webView.visibility = View.VISIBLE
                        splashView.animate()
                            .alpha(0f)
                            .setDuration(220)
                            .withEndAction { splashView.visibility = View.GONE }
                            .start()
                    }
                }
            }
        }

        splashStatus = TextView(this).apply {
            text = "Starting Aftertone-DL..."
            setTextColor(Color.parseColor("#9894A8"))
            textSize = 14f
            gravity = Gravity.CENTER
            setPadding(0, 24, 0, 0)
        }

        val title = TextView(this).apply {
            text = "Aftertone-DL"
            setTextColor(Color.parseColor("#CCBFFF"))
            textSize = 24f
            gravity = Gravity.CENTER
            setPadding(0, 0, 0, 20)
        }

        splashView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#08060D"))
            addView(title)
            addView(ProgressBar(this@MainActivity))
            addView(splashStatus)
        }

        root.addView(
            webView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        root.addView(
            splashView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        )
        setContentView(root)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                webView.evaluateJavascript(
                    "(window.__aftertoneBack && window.__aftertoneBack()) ? '1' : '0'"
                ) { result ->
                    if (result != "\"1\"") {
                        moveTaskToBack(true)
                    }
                }
            }
        })

        requestRuntimePermissions()
    }

    private fun requestRuntimePermissions() {
        val needed = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            needed += Manifest.permission.POST_NOTIFICATIONS
        }
        if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.Q &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            needed += Manifest.permission.WRITE_EXTERNAL_STORAGE
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R &&
            !Environment.isExternalStorageManager()
        ) {
            val prefs = getSharedPreferences("aftertone", MODE_PRIVATE)
            if (!prefs.getBoolean("asked_storage", false)) {
                prefs.edit().putBoolean("asked_storage", true).apply()
                runCatching {
                    startActivity(
                        Intent(
                            Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                            Uri.parse("package:$packageName")
                        )
                    )
                }
            }
        }

        if (needed.isNotEmpty()) {
            permissionLauncher.launch(needed.toTypedArray())
        } else {
            startServiceAndLoad()
        }
    }

    private fun startServiceAndLoad() {
        val serviceIntent = Intent(this, ServerService::class.java)
        ContextCompat.startForegroundService(this, serviceIntent)
        pollServerReady()
    }

    private fun pollServerReady() {
        thread(isDaemon = true) {
            val targetUrl = "http://127.0.0.1:${ServerService.PORT}/api/status"
            repeat(150) {
                if (isFinishing || isDestroyed) return@thread
                val ok = runCatching {
                    val conn = URL(targetUrl).openConnection() as HttpURLConnection
                    conn.connectTimeout = 400
                    conn.readTimeout = 400
                    conn.requestMethod = "GET"
                    val code = conn.responseCode
                    conn.disconnect()
                    code == 200
                }.getOrDefault(false)
                if (ok) {
                    mainHandler.post {
                        if (!isFinishing && !isDestroyed) {
                            webView.loadUrl("http://127.0.0.1:${ServerService.PORT}/")
                        }
                    }
                    return@thread
                }
                val err = runCatching {
                    if (Python.isStarted()) {
                        Python.getInstance().getModule("android_entry").callAttr("last_error").toString()
                    } else ""
                }.getOrDefault("")
                if (err.isNotBlank()) {
                    mainHandler.post {
                        splashStatus.text = "Startup failed:\n${err.takeLast(320)}"
                    }
                    return@thread
                }
                Thread.sleep(150)
            }
            mainHandler.post {
                splashStatus.text = "Timed out starting local server. Reopen the app to retry."
            }
        }
    }
}
