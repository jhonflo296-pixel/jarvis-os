package com.jarvisos.mobile.voice

import android.content.Context
import android.util.Base64
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import com.jarvisos.mobile.tools.PhoneToolExecutor
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import java.time.LocalTime
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Manages bidirectional Gemini 3.8 Live voice sessions AND fallback text turns.
 * Adapts registered tool declarations immediately when the user manually connects
 * or disconnects the laptop bridge.
 */
class GeminiLiveClient(
    context: Context,
    private val scope: CoroutineScope,
    private val phoneTools: PhoneToolExecutor,
    private val laptopBridge: LaptopBridgeClient,
    private val onStatusChange: (String) -> Unit,
    private val onTranscript: (speaker: String, text: String) -> Unit,
    private val onActiveChanged: (Boolean) -> Unit,
    private val memoryContextProvider: () -> String = { "" },
) {
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    private val audioEngine = AudioEngine(context)
    private val greetingSpoken = AtomicBoolean(false)
    private val micStarted = AtomicBoolean(false)

    @Volatile
    private var ws: WebSocket? = null

    @Volatile
    private var active = false

    @Volatile
    private var userName = "Richie"

    @Volatile
    private var voiceName = "Leda"

    @Volatile
    private var activeApiKey = ""

    private var watchdogJob: Job? = null
    private val inputBuf = StringBuilder()
    private val outputBuf = StringBuilder()

    fun isActive(): Boolean = active

    fun setVoiceGain(gain: Float) {
        audioEngine.playbackGain = gain
    }

    fun startVoiceSession(apiKey: String, user: String, voice: String, gain: Float = audioEngine.playbackGain) {
        val cleanKey = apiKey.trim()
        if (cleanKey.isEmpty()) {
            onStatusChange("Configura tu Gemini API Key en Ajustes (⚙).")
            onActiveChanged(false)
            return
        }
        stopVoiceSession()
        audioEngine.playbackGain = gain
        activeApiKey = cleanKey
        userName = user.trim().ifEmpty { "Richie" }
        voiceName = voice.trim().ifEmpty { "Leda" }
        active = true
        greetingSpoken.set(false)
        micStarted.set(false)
        onActiveChanged(true)
        onStatusChange("Conectando voz Live…")

        val req = Request.Builder()
            .url(GeminiLiveProtocol.LIVE_WS_URL)
            .addHeader("x-goog-api-key", cleanKey)
            .build()

        ws = httpClient.newWebSocket(
            req,
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    val setupJson = GeminiLiveProtocol.buildSetupJson(
                        userName = userName,
                        voiceName = voiceName,
                        laptopConnected = laptopBridge.isConnected(),
                        memoryContext = memoryContextProvider(),
                    )
                    webSocket.send(setupJson)
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    handleServerPayload(webSocket, text)
                }

                override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                    handleServerPayload(webSocket, bytes.utf8())
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    if (ws === webSocket) {
                        stopVoiceSession()
                    }
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    if (ws === webSocket) {
                        val msg = t.message.orEmpty().take(100)
                        onStatusChange("Error Live: ${t.javaClass.simpleName} $msg")
                        stopVoiceSession()
                    }
                }
            },
        )
    }

    fun reconnectIfVoiceActive() {
        if (!active || activeApiKey.isEmpty()) return
        startVoiceSession(activeApiKey, userName, voiceName)
    }

    fun stopVoiceSession() {
        active = false
        watchdogJob?.cancel()
        watchdogJob = null
        try {
            ws?.close(1000, "client_stop")
        } catch (_: Throwable) {
        }
        ws = null
        audioEngine.stop()
        flushTranscripts()
        onActiveChanged(false)
        onStatusChange("Voz en espera")
    }

    fun sendTextCommand(apiKey: String, text: String) {
        val clean = text.trim()
        if (clean.isEmpty()) return
        onTranscript("Tú", clean)

        val liveWs = ws
        if (active && liveWs != null) {
            liveWs.send(GeminiLiveProtocol.buildRealtimeTextJson(clean))
            return
        }

        val cleanKey = apiKey.trim()
        if (cleanKey.isEmpty()) {
            if (laptopBridge.isConnected()) {
                scope.launch(Dispatchers.IO) {
                    val res = laptopBridge.executeMission(clean)
                    onTranscript("NOVA · Laptop", res.responseText)
                }
            } else {
                onTranscript("NOVA", "Configura tu Gemini API Key en ⚙ para conversar desde el celular.")
            }
            return
        }

        scope.launch(Dispatchers.IO) {
            try {
                val url =
                    "https://generativelanguage.googleapis.com/v1beta/models/${GeminiLiveProtocol.TEXT_MODEL}:generateContent"
                val sysText = GeminiLiveProtocol.buildSystemInstruction(
                    userName,
                    laptopBridge.isConnected(),
                    memoryContextProvider(),
                )
                val bodyJson = JSONObject()
                    .put(
                        "systemInstruction",
                        JSONObject().put("parts", JSONArray().put(JSONObject().put("text", sysText))),
                    )
                    .put(
                        "contents",
                        JSONArray().put(
                            JSONObject()
                                .put("role", "user")
                                .put("parts", JSONArray().put(JSONObject().put("text", clean))),
                        ),
                    )
                    .put(
                        "tools",
                        JSONArray().put(
                            JSONObject().put(
                                "functionDeclarations",
                                GeminiLiveProtocol.buildFunctionDeclarations(laptopBridge.isConnected()),
                            ),
                        ),
                    )
                val req = Request.Builder()
                    .url(url)
                    .addHeader("x-goog-api-key", cleanKey)
                    .post(bodyJson.toString().toRequestBody("application/json; charset=utf-8".toMediaType()))
                    .build()
                httpClient.newCall(req).execute().use { resp ->
                    val raw = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        onTranscript("NOVA", "Error HTTP ${resp.code} al consultar Gemini.")
                        return@use
                    }
                    val parsed = JSONObject(raw)
                    val cands = parsed.optJSONArray("candidates") ?: JSONArray()
                    val first = cands.optJSONObject(0)?.optJSONObject("content")?.optJSONArray("parts") ?: JSONArray()
                    val textReplies = mutableListOf<String>()
                    for (i in 0 until first.length()) {
                        val p = first.optJSONObject(i) ?: continue
                        val fc = p.optJSONObject("functionCall")
                        if (fc != null) {
                            val tName = fc.optString("name")
                            val tArgs = fc.optJSONObject("args") ?: JSONObject()
                            val tOut = phoneTools.execute(tName, tArgs)
                            val summary = tOut.optString("response")
                                .ifBlank { if (tOut.optBoolean("ok")) "Listo ($tName)." else tOut.optString("error", "No completado.") }
                            textReplies.add(summary)
                        } else if (p.has("text")) {
                            textReplies.add(p.optString("text"))
                        }
                    }
                    val finalReply = textReplies.joinToString("\n").trim().ifEmpty { "Listo." }
                    val tag = if (laptopBridge.isConnected()) "NOVA · Híbrido" else "NOVA · Celular"
                    onTranscript(tag, finalReply)
                }
            } catch (exc: Exception) {
                onTranscript("NOVA", "Error de red: ${exc.message.orEmpty().take(120)}")
            }
        }
    }

    private fun handleServerPayload(socket: WebSocket, rawJson: String) {
        if (!active || ws !== socket) return
        val msg = try {
            JSONObject(rawJson)
        } catch (_: Throwable) {
            return
        }

        if (msg.has("setupComplete")) {
            onStatusChange(if (laptopBridge.isConnected()) "En vivo · Híbrido" else "En vivo · Solo celular")
            val hour = LocalTime.now().hour
            val greet = GeminiLiveProtocol.buildStartupGreetingPrompt(
                userName = userName,
                localHour = hour,
                laptopConnected = laptopBridge.isConnected(),
            )
            socket.send(GeminiLiveProtocol.buildRealtimeTextJson(greet))
            scheduleGreetingWatchdogAndMic(socket)
            return
        }

        val sc = msg.optJSONObject("serverContent")
        if (sc != null) {
            if (sc.optBoolean("interrupted", false)) {
                audioEngine.flushPlayback()
                flushTranscripts()
                onStatusChange("Escuchando…")
            }

            val modelTurn = sc.optJSONObject("modelTurn")
            val parts = modelTurn?.optJSONArray("parts")
            if (parts != null) {
                for (i in 0 until parts.length()) {
                    val p = parts.optJSONObject(i) ?: continue
                    val inline = p.optJSONObject("inlineData")
                    val b64 = inline?.optString("data").orEmpty()
                    if (b64.isNotEmpty()) {
                        greetingSpoken.set(true)
                        ensureMicCaptureStarted(socket)
                        onStatusChange("Hablando…")
                        val pcm = Base64.decode(b64, Base64.DEFAULT)
                        audioEngine.enqueuePlayback(pcm)
                    }
                }
            }

            val inTxt = sc.optJSONObject("inputTranscription")?.optString("text").orEmpty()
            if (inTxt.isNotEmpty()) {
                inputBuf.append(inTxt)
            }

            val outTxt = sc.optJSONObject("outputTranscription")?.optString("text").orEmpty()
            if (outTxt.isNotEmpty()) {
                greetingSpoken.set(true)
                outputBuf.append(outTxt)
            }

            if (sc.optBoolean("turnComplete", false)) {
                flushTranscripts()
                ensureMicCaptureStarted(socket)
                onStatusChange(if (laptopBridge.isConnected()) "Escuchando · Híbrido" else "Escuchando · Solo celular")
            }
        }

        val toolCall = msg.optJSONObject("toolCall")
        val calls = toolCall?.optJSONArray("functionCalls")
        if (calls != null && calls.length() > 0) {
            scope.launch(Dispatchers.IO) {
                for (i in 0 until calls.length()) {
                    val fc = calls.optJSONObject(i) ?: continue
                    val id = fc.optString("id")
                    val name = fc.optString("name")
                    val args = fc.optJSONObject("args") ?: JSONObject()
                    onStatusChange("Ejecutando $name…")
                    val result = phoneTools.execute(name, args)
                    if (active && ws === socket) {
                        socket.send(GeminiLiveProtocol.buildToolResponseJson(id, name, result))
                    }
                }
            }
        }
    }

    private fun scheduleGreetingWatchdogAndMic(socket: WebSocket) {
        watchdogJob?.cancel()
        watchdogJob = scope.launch(Dispatchers.IO) {
            delay(1600)
            if (active && ws === socket) {
                ensureMicCaptureStarted(socket)
            }
            delay(4200)
            if (active && ws === socket && !greetingSpoken.get()) {
                onStatusChange("Reintentando saludo…")
                reconnectIfVoiceActive()
            }
        }
    }

    private fun ensureMicCaptureStarted(socket: WebSocket) {
        if (!active || ws !== socket) return
        if (!micStarted.compareAndSet(false, true)) return
        audioEngine.start { frame ->
            if (!active || ws !== socket) return@start
            val b64 = Base64.encodeToString(frame, Base64.NO_WRAP)
            socket.send(GeminiLiveProtocol.buildRealtimeAudioJson(b64))
        }
    }

    private fun flushTranscripts() {
        val u = inputBuf.toString().trim()
        val j = outputBuf.toString().trim()
        inputBuf.setLength(0)
        outputBuf.setLength(0)
        if (u.isNotEmpty()) {
            onTranscript("Tú", u)
        }
        if (j.isNotEmpty()) {
            val spk = if (laptopBridge.isConnected()) "NOVA · Híbrido" else "NOVA · Celular"
            onTranscript(spk, j)
        }
    }
}
