package com.jarvisos.mobile.service

import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import com.jarvisos.mobile.config.JarvisPrefs
import com.jarvisos.mobile.tools.PhoneToolExecutor
import com.jarvisos.mobile.voice.GeminiLiveClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Process-scoped holder for NOVA mobile so Live voice, audio capture/playback,
 * manual laptop bridge state, and transcripts survive Activity backgrounding
 * and screen-off transitions cleanly.
 */
class NovaSessionController private constructor(private val appContext: Context) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    val prefs = JarvisPrefs(appContext)
    val laptopBridge = LaptopBridgeClient()
    val phoneTools = PhoneToolExecutor(appContext, laptopBridge)

    private val _voiceActive = MutableStateFlow(false)
    val voiceActive: StateFlow<Boolean> = _voiceActive.asStateFlow()

    private val _voiceStatus = MutableStateFlow("Voz en espera")
    val voiceStatus: StateFlow<String> = _voiceStatus.asStateFlow()

    private val _chatLines = MutableStateFlow(
        listOf(
            "[Sistema]: NOVA móvil listo en modo SOLO CELULAR. Toca '🎙 Hablar con NOVA' para voz en vivo (funciona también en segundo plano) o 'Conectar con laptop' cuando quieras controlar tu PC.",
        ),
    )
    val chatLines: StateFlow<List<String>> = _chatLines.asStateFlow()

    @Volatile
    var onServiceActiveChanged: ((Boolean) -> Unit)? = null

    val liveClient: GeminiLiveClient = GeminiLiveClient(
        context = appContext,
        scope = scope,
        phoneTools = phoneTools,
        laptopBridge = laptopBridge,
        onStatusChange = { status ->
            _voiceStatus.value = status
        },
        onTranscript = { speaker, text ->
            appendChatLine(speaker, text)
        },
        onActiveChanged = { active ->
            _voiceActive.value = active
            onServiceActiveChanged?.invoke(active)
        },
    ).also {
        it.setVoiceGain(prefs.voiceGain)
    }

    fun startBackgroundVoice(context: Context = appContext) {
        val intent = Intent(context, NovaVoiceService::class.java).apply {
            action = NovaVoiceService.ACTION_START
        }
        ContextCompat.startForegroundService(context, intent)
    }

    fun stopBackgroundVoice(context: Context = appContext) {
        liveClient.stopVoiceSession()
        val intent = Intent(context, NovaVoiceService::class.java).apply {
            action = NovaVoiceService.ACTION_STOP
        }
        try {
            context.startService(intent)
        } catch (_: Throwable) {
        }
    }

    fun startVoiceNow() {
        liveClient.startVoiceSession(
            apiKey = prefs.geminiApiKey,
            user = prefs.userName,
            voice = prefs.voiceName,
            gain = prefs.voiceGain,
        )
    }

    fun updateGain(gain: Float) {
        prefs.voiceGain = gain
        liveClient.setVoiceGain(prefs.voiceGain)
    }

    fun reconnectIfVoiceActive() {
        liveClient.reconnectIfVoiceActive()
    }

    fun sendText(text: String) {
        liveClient.sendTextCommand(prefs.geminiApiKey, text)
    }

    fun appendChatLine(speaker: String, message: String) {
        val clean = message.trim()
        if (clean.isEmpty()) return
        synchronized(_chatLines) {
            val updated = (_chatLines.value + "[$speaker]: $clean").takeLast(200)
            _chatLines.value = updated
        }
    }

    companion object {
        @Volatile
        private var instance: NovaSessionController? = null

        fun get(context: Context): NovaSessionController {
            return instance ?: synchronized(this) {
                instance ?: NovaSessionController(context.applicationContext).also { instance = it }
            }
        }
    }
}
