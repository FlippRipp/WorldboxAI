package com.worldbox.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import com.chaquo.python.Python
import java.util.concurrent.atomic.AtomicBoolean

class EngineService : Service() {

    companion object {
        private const val TAG = "WorldBoxEngine"
        private const val CHANNEL_ID = "worldbox_engine_channel"
        private const val NOTIF_ID = 4201

        const val ACTION_START = "com.worldbox.app.ACTION_START_ENGINE"
        const val ACTION_STOP = "com.worldbox.app.ACTION_STOP_ENGINE"

        const val EXTRA_RELEASE_DIR = "release_dir"
        const val EXTRA_USER_DATA_DIR = "user_data_dir"
        const val EXTRA_OTA_COMMIT = "ota_commit"
        const val EXTRA_PORT = "port"

        val isRunning = AtomicBoolean(false)
        @Volatile var activePort: Int = 8321
        @Volatile var activeCommit: String = ""
        @Volatile var activeReleaseDir: String = ""
        @Volatile var lastFatalError: String? = null
    }

    private var serverThread: Thread? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                terminateCleanly()
                return START_NOT_STICKY
            }
        }

        val notif = buildNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIF_ID, notif)
        }

        val releaseDir = intent?.getStringExtra(EXTRA_RELEASE_DIR) ?: activeReleaseDir
        val userDataDir = intent?.getStringExtra(EXTRA_USER_DATA_DIR) ?: ""
        val otaCommit = intent?.getStringExtra(EXTRA_OTA_COMMIT) ?: ""
        val port = intent?.getIntExtra(EXTRA_PORT, 8321) ?: 8321

        if (isRunning.get() && serverThread?.isAlive == true) {
            return START_NOT_STICKY
        }
        if (releaseDir.isBlank() || userDataDir.isBlank()) {
            Log.w(TAG, "Missing releaseDir or userDataDir; stopping service")
            stopSelf()
            return START_NOT_STICKY
        }

        activePort = port
        activeCommit = otaCommit
        activeReleaseDir = releaseDir
        lastFatalError = null
        isRunning.set(true)

        val nativeLibDir = applicationInfo.nativeLibraryDir ?: ""
        serverThread = Thread({
            try {
                val py = Python.getInstance()
                val mod = py.getModule("android_bootstrap")
                mod.callAttr("start_server", releaseDir, userDataDir, nativeLibDir, otaCommit, port)
            } catch (t: Throwable) {
                Log.e(TAG, "Python server exited with error", t)
                val pyErr = try {
                    Python.getInstance().getModule("android_bootstrap").callAttr("get_last_error").toString()
                } catch (_: Throwable) {
                    ""
                }
                lastFatalError = pyErr.ifBlank { t.message ?: t.toString() }
            } finally {
                isRunning.set(false)
            }
        }, "WorldBox-FastAPI").apply {
            isDaemon = true
            start()
        }

        return START_NOT_STICKY
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        Log.i(TAG, "App swiped away from Recents — shutting down WorldBox engine")
        super.onTaskRemoved(rootIntent)
        terminateCleanly()
    }

    private fun terminateCleanly() {
        shutdownEngine()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
        // Give uvicorn a brief moment to close sockets cleanly, then exit the process
        // so the next launch is a true cold start that checks for updates.
        Thread({
            try {
                Thread.sleep(250)
            } catch (_: InterruptedException) {
            }
            android.os.Process.killProcess(android.os.Process.myPid())
        }, "WorldBox-Shutdown").start()
    }

    private fun shutdownEngine() {
        try {
            val py = Python.getInstance()
            py.getModule("android_bootstrap").callAttr("stop_server")
        } catch (t: Throwable) {
            Log.w(TAG, "Error stopping server cleanly", t)
        }
        isRunning.set(false)
    }

    override fun onDestroy() {
        shutdownEngine()
        super.onDestroy()
    }

    private fun createNotificationChannel() {
        val mgr = getSystemService(NotificationManager::class.java)
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.engine_channel_name),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = getString(R.string.engine_channel_desc)
            setShowBadge(false)
        }
        mgr.createNotificationChannel(channel)
    }

    private fun buildNotification(): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val openPending = PendingIntent.getActivity(
            this, 0, openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val stopIntent = Intent(this, EngineService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPending = PendingIntent.getService(
            this, 1, stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_stat_worldbox)
            .setContentTitle(getString(R.string.engine_notif_title))
            .setContentText(getString(R.string.engine_notif_text))
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(openPending)
            .addAction(0, getString(R.string.action_stop), stopPending)
            .build()
    }
}
