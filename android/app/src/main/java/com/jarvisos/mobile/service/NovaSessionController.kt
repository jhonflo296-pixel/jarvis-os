package com.jarvisos.mobile.service

import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import com.jarvisos.mobile.config.JarvisPrefs
import com.jarvisos.mobile.memory.MemorySyncHelper
import com.jarvisos.mobile.memory.NovaMemoryDb
import com.jarvisos.mobile.tools.PhoneToolExecutor
import com.jarvisos.mobile.voice.GeminiLiveClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Process-scoped holder for NOVA mobile so Live voice, local SQLite memory,
 * manual laptop bridge state, and transcripts survive Activity backgrounding
 * and app restarts cleanly.
 */
class NovaSessionController private constructor(private val appContext: Context) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    val prefs = JarvisPrefs(appContext)
    val laptopBridge = LaptopBridgeClient()
    val memoryDb = NovaMemoryDb(appContext)
    val phoneTools = PhoneToolExecutor(appContext, laptopBridge, memoryDb)

    private val _voiceActive = MutableStateFlow(false)
    val voiceActive: StateFlow<Boolean> = _voiceActive.asStateFlow()

    private val _voiceStatus = MutableStateFlow("Voz en espera")
    val voiceStatus: StateFlow<String> = _voiceStatus.asStateFlow()

    private val _chatLines = MutableStateFlow(loadInitialLines())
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
        memoryContextProvider = { memoryDb.buildPromptContext() },
    ).also {
        it.setVoiceGain(prefs.voiceGain)
    }

    private fun loadInitialLines(): List<String> {
        val restored = try {
            memoryDb.recentTurns(40).map { (spk, txt) -> "[$spk]: $txt" }
        } catch (_: Throwable) {
            emptyList()
        }
        if (restored.isNotEmpty()) {
            return restored + "[Sistema]: Memoria local restaurada (${memoryDb.countMemories()} recuerdos). Modo SOLO CELULAR activo."
        }
        return listOf(
            "[Sistema]: NOVA móvil listo en modo SOLO CELULAR con memoria local permanente. Toca '🎙 Hablar con NOVA' para voz en vivo o 'Conectar con laptop' cuando quieras enlazar tu PC.",
        )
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

    /**
     * Strictly manual bidirectional sync with the laptop's `/v1/memory`.
     * Refuses with zero network traffic unless the user already tapped "Conectar con laptop".
     */
    fun syncMemoryManuallyWithLaptop(): Result<String> {
        if (!laptopBridge.isConnected()) {
            return Result.failure(
                IllegalStateException("Laptop desconectada. Toca primero 'Conectar con laptop' para sincronizar."),
            )
        }
        val unsynced = memoryDb.listUnsynced(limit = 60)
        val pushedKeys = mutableListOf<String>()
        for (rec in unsynced) {
            if (laptopBridge.pushMemoryToLaptop(rec)) {
                pushedKeys.add(rec.key)
            }
        }
        if (pushedKeys.isNotEmpty()) {
            memoryDb.markSynced(pushedKeys)
        }

        val fetchedRes = laptopBridge.fetchLaptopMemories()
        val incoming = fetchedRes.getOrElse { exc ->
            return Result.failure(exc)
        }
        val toStore = MemorySyncHelper.dedupeIncomingMemories(memoryDb.allKeyContentMap(), incoming)
        for (rec in toStore) {
            memoryDb.upsertMemory(
                key = rec.key,
                content = rec.content,
                layer = rec.layer,
                source = "laptop",
                synced = true,
            )
        }
        if (liveClient.isActive() && toStore.isNotEmpty()) {
            liveClient.reconnectIfVoiceActive()
        }
        val total = memoryDb.countMemories()
        return Result.success(
            "Sincronización manual lista: ${pushedKeys.size} enviados a la laptop, ${toStore.size} traídos al celular (total local: $total).",
        )
    }

    fun appendChatLine(speaker: String, message: String) {
        val clean = message.trim()
        if (clean.isEmpty()) return
        if (speaker != "Sistema") {
            try {
                memoryDb.appendTurn(speaker, clean)
            } catch (_: Throwable) {
            }
        }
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
