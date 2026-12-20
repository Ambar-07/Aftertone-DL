package com.aftertone.dl

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.MediaScannerConnection
import android.os.Build
import android.os.Environment
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File

class ServerService : Service() {

    interface FileSavedCallback {
        fun onFileSaved(path: String)
    }

    override fun onCreate() {
        super.onCreate()
        createChannel()
        val notification = buildNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        startEmbeddedPython()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startEmbeddedPython()
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        runCatching {
            if (Python.isStarted()) {
                Python.getInstance().getModule("android_entry").callAttr("stop")
            }
        }
        super.onDestroy()
    }

    private fun startEmbeddedPython() {
        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(this))
        }
        val dataDir = File(filesDir, "data").apply { mkdirs() }
        val outputDir = resolveMusicDir().apply { mkdirs() }
        val callback = object : FileSavedCallback {
            override fun onFileSaved(path: String) {
                MediaScannerConnection.scanFile(
                    applicationContext,
                    arrayOf(path),
                    null,
                    null
                )
            }
        }
        Python.getInstance()
            .getModule("android_entry")
            .callAttr("start", dataDir.absolutePath, outputDir.absolutePath, PORT, callback)
    }

    private fun resolveMusicDir(): File {
        val canWriteShared = when {
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.R -> Environment.isExternalStorageManager()
            else -> ContextCompat.checkSelfPermission(
                this,
                android.Manifest.permission.WRITE_EXTERNAL_STORAGE
            ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        }
        if (canWriteShared) {
            val shared = File(
                Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC),
                "Aftertone-DL"
            )
            if (shared.exists() || shared.mkdirs()) {
                return shared
            }
        }
        val appMusic = getExternalFilesDir(Environment.DIRECTORY_MUSIC) ?: filesDir
        return File(appMusic, "Aftertone-DL")
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Aftertone-DL Background Service",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Keeps music downloads active while the screen is off"
                setShowBadge(false)
            }
            getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
        }
    }

    private fun buildNotification(): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pending = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle(getString(R.string.app_name))
            .setContentText("Ready for downloads")
            .setSmallIcon(R.drawable.ic_launcher_fg)
            .setContentIntent(pending)
            .setOngoing(true)
            .setSilent(true)
            .build()
    }

    companion object {
        const val PORT = 8765
        const val CHANNEL_ID = "aftertone_dl_service"
        const val NOTIFICATION_ID = 1001
    }
}
