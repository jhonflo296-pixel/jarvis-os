package com.jarvisos.mobile.bridge

import com.jarvisos.mobile.memory.MemorySyncHelper
import com.jarvisos.mobile.memory.MobileMemoryRecord
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

enum class BridgeState {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
    ERROR,
}

data class BridgeHealth(
    val mode: String,
    val offlineOnly: Boolean,
    val baseUrl: String,
)

data class LaptopMissionResult(
    val ok: Boolean,
    val status: String,
    val responseText: String,
    val pendingApprovalId: String? = null,
)

/**
 * Manual-only opt-in bridge to the user's JARVIS laptop daemon.
 * Never scans the LAN or connects automatically.
 */
class LaptopBridgeClient(
    private val httpClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(35, TimeUnit.SECONDS)
        .writeTimeout(10, TimeUnit.SECONDS)
        .build(),
) {
    @Volatile
    var state: BridgeState = BridgeState.DISCONNECTED
        private set

    @Volatile
    var activeUrl: String = ""
        private set

    @Volatile
    private var activeToken: String = ""

    @Volatile
    var lastError: String = ""
        private set

    fun isConnected(): Boolean = state == BridgeState.CONNECTED

    fun connectManually(rawBaseUrl: String, rawToken: String): Result<BridgeHealth> {
        val cleanUrl = normalizeUrl(rawBaseUrl)
        val cleanToken = rawToken.trim()
        if (cleanUrl.isEmpty() || cleanToken.isEmpty()) {
            state = BridgeState.ERROR
            lastError = "Configura la URL y el Token de tu laptop en Ajustes (⚙)."
            return Result.failure(IllegalArgumentException(lastError))
        }
        state = BridgeState.CONNECTING
        lastError = ""
        return try {
            val req = Request.Builder()
                .url("$cleanUrl/v1/health")
                .addHeader("X-Jarvis-Token", cleanToken)
                .get()
                .build()
            httpClient.newCall(req).execute().use { resp ->
                val rawBody = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    val err = when (resp.code) {
                        401 -> "Token de laptop inválido (HTTP 401)."
                        else -> "No se pudo enlazar con la laptop (HTTP ${resp.code})."
                    }
                    state = BridgeState.ERROR
                    lastError = err
                    return Result.failure(IllegalStateException(err))
                }
                val json = JSONObject(rawBody)
                if (json.optString("status") != "ok") {
                    state = BridgeState.ERROR
                    lastError = "Respuesta inesperada del puente NOVA en laptop."
                    return Result.failure(IllegalStateException(lastError))
                }
                activeUrl = cleanUrl
                activeToken = cleanToken
                state = BridgeState.CONNECTED
                lastError = ""
                Result.success(
                    BridgeHealth(
                        mode = json.optString("mode", "operator"),
                        offlineOnly = json.optBoolean("offline_only", false),
                        baseUrl = cleanUrl,
                    ),
                )
            }
        } catch (exc: Exception) {
            state = BridgeState.ERROR
            lastError = "Sin conexión con $cleanUrl (${exc.javaClass.simpleName}: ${exc.message.orEmpty().take(90)})."
            Result.failure(exc)
        }
    }

    fun disconnectManually() {
        state = BridgeState.DISCONNECTED
        activeUrl = ""
        activeToken = ""
        lastError = ""
    }

    fun executeMission(instruction: String): LaptopMissionResult {
        if (state != BridgeState.CONNECTED || activeUrl.isEmpty() || activeToken.isEmpty()) {
            return LaptopMissionResult(
                ok = false,
                status = "disconnected",
                responseText = "Laptop desconectada. Activa 'Conectar con laptop' para enviar tareas a tu PC.",
            )
        }
        val cleanInst = instruction.trim()
        if (cleanInst.isEmpty()) {
            return LaptopMissionResult(
                ok = false,
                status = "invalid",
                responseText = "Falta especificar la instrucción para la laptop.",
            )
        }
        return try {
            val payload = JSONObject()
                .put("text", cleanInst)
                .put("source", "android_mobile")
                .toString()
            val req = Request.Builder()
                .url("$activeUrl/v1/missions")
                .addHeader("X-Jarvis-Token", activeToken)
                .post(payload.toRequestBody("application/json; charset=utf-8".toMediaType()))
                .build()
            httpClient.newCall(req).execute().use { resp ->
                val rawBody = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return LaptopMissionResult(
                        ok = false,
                        status = "http_${resp.code}",
                        responseText = "Error ejecutando orden en la laptop (HTTP ${resp.code}).",
                    )
                }
                val json = JSONObject(rawBody)
                val status = json.optString("status", "unknown")
                val aprObj = json.optJSONObject("pending_approval")
                val aprId = aprObj?.optString("approval_id")?.takeIf { it.isNotBlank() }
                LaptopMissionResult(
                    ok = status == "succeeded" || status == "awaiting_approval",
                    status = status,
                    responseText = json.optString("response_text", "Misión enviada a la laptop ($status)."),
                    pendingApprovalId = aprId,
                )
            }
        } catch (exc: Exception) {
            LaptopMissionResult(
                ok = false,
                status = "error",
                responseText = "Falló la comunicación con tu laptop: ${exc.message.orEmpty().take(100)}",
            )
        }
    }

    fun stopLaptop(): Boolean {
        if (state != BridgeState.CONNECTED || activeUrl.isEmpty() || activeToken.isEmpty()) {
            return false
        }
        return try {
            val req = Request.Builder()
                .url("$activeUrl/v1/stop")
                .addHeader("X-Jarvis-Token", activeToken)
                .post("{}".toRequestBody("application/json; charset=utf-8".toMediaType()))
                .build()
            httpClient.newCall(req).execute().use { resp ->
                resp.isSuccessful
            }
        } catch (_: Exception) {
            false
        }
    }

    fun fetchLaptopMemories(query: String = ""): Result<List<MobileMemoryRecord>> {
        if (state != BridgeState.CONNECTED || activeUrl.isEmpty() || activeToken.isEmpty()) {
            return Result.failure(
                IllegalStateException("Laptop desconectada. Conéctala manualmente antes de sincronizar memoria."),
            )
        }
        return try {
            val encodedQ = URLEncoder.encode(query.trim(), "UTF-8")
            val req = Request.Builder()
                .url("$activeUrl/v1/memory?q=$encodedQ")
                .addHeader("X-Jarvis-Token", activeToken)
                .get()
                .build()
            httpClient.newCall(req).execute().use { resp ->
                val rawBody = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    return Result.failure(IllegalStateException("Error consultando memoria en laptop (HTTP ${resp.code})."))
                }
                Result.success(MemorySyncHelper.parseLaptopMemoryList(rawBody))
            }
        } catch (exc: Exception) {
            Result.failure(exc)
        }
    }

    fun pushMemoryToLaptop(record: MobileMemoryRecord): Boolean {
        if (state != BridgeState.CONNECTED || activeUrl.isEmpty() || activeToken.isEmpty()) {
            return false
        }
        return try {
            val payload = MemorySyncHelper.buildPushMemoryPayload(record)
            val req = Request.Builder()
                .url("$activeUrl/v1/memory")
                .addHeader("X-Jarvis-Token", activeToken)
                .post(payload.toRequestBody("application/json; charset=utf-8".toMediaType()))
                .build()
            httpClient.newCall(req).execute().use { resp ->
                resp.isSuccessful
            }
        } catch (_: Exception) {
            false
        }
    }

    companion object {
        fun normalizeUrl(raw: String): String {
            var trimmed = raw.trim().trimEnd('/')
            if (trimmed.isEmpty()) return ""
            if (!trimmed.startsWith("http://") && !trimmed.startsWith("https://")) {
                trimmed = "http://$trimmed"
            }
            return trimmed
        }
    }
}
