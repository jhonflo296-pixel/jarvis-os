package com.jarvisos.mobile.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.jarvisos.mobile.MainActivity
import com.jarvisos.mobile.R

/**
 * Foreground service keeping NOVA's Gemini 3.8 Live WebSocket, microphone capture,
 * and loudspeaker playback active when the user switches apps or turns the screen off.
 */
class NovaVoiceService : Service() {
    private var wakeLock: PowerManager.WakeLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val controller = NovaSessionController.get(applicationContext)
        if (intent?.action == ACTION_STOP) {
            controller.onServiceActiveChanged = null
            controller.liveClient.stopVoiceSession()
            releaseWakeLock()
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }

        ensureNotificationChannel()
        val notif = buildNotification(controller.laptopBridge.isConnected())
        val fgType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        } else {
            0
        }
        ServiceCompat.startForeground(this, NOTIF_ID, notif, fgType)
        acquireWakeLock()

        controller.onServiceActiveChanged = { active ->
            if (!active) {
                releaseWakeLock()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }
        controller.startVoiceNow()
        return START_STICKY
    }

    override fun onDestroy() {
        super.onDestroy()
        val controller = NovaSessionController.get(applicationContext)
        controller.onServiceActiveChanged = null
        releaseWakeLock()
    }

    private fun acquireWakeLock() {
        if (wakeLock?.isHeld == true) return
        try {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "NovaMobile::LiveVoiceWakeLock").apply {
                setReferenceCounted(false)
                acquire(2 * 60 * 60 * 1000L) // 2h safety cap
            }
        } catch (_: Throwable) {
        }
    }

    private fun releaseWakeLock() {
        try {
            if (wakeLock?.isHeld == true) {
                wakeLock?.release()
            }
        } catch (_: Throwable) {
        }
        wakeLock = null
    }

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val existing = nm.getNotificationChannel(CHANNEL_ID)
        if (existing == null) {
            val chan = NotificationChannel(
                CHANNEL_ID,
                "NOVA Voz en Segundo Plano",
                NotificationManager.IMPORTANCE_LOW,
            ).apply {
                description = "Mantiene a NOVA escuchando y hablando cuando cambias de app o apagas la pantalla."
                setSound(null, null)
            }
            nm.createNotificationChannel(chan)
        }
    }

    private fun buildNotification(laptopConnected: Boolean): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val openPi = PendingIntent.getActivity(
            this,
            10,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val stopIntent = Intent(this, NovaVoiceService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPi = PendingIntent.getService(
            this,
            11,
            stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val subtitle = if (laptopConnected) {
            "Escuchando en segundo plano · Modo Híbrido"
        } else {
            "Escuchando en segundo plano · Solo celular"
        }
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentTitle("NOVA activa")
            .setContentText(subtitle)
            .setOngoing(true)
            .setSilent(true)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setContentIntent(openPi)
            .addAction(0, "Detener voz", stopPi)
            .build()
    }

    companion object {
        const val ACTION_START = "com.jarvisos.mobile.action.START_VOICE"
        const val ACTION_STOP = "com.jarvisos.mobile.action.STOP_VOICE"
        private const val CHANNEL_ID = "nova_voice_live"
        private const val NOTIF_ID = 4101
    }
}
