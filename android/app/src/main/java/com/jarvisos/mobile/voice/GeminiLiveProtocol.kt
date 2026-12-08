package com.jarvisos.mobile.voice

import org.json.JSONArray
import org.json.JSONObject

/**
 * Pure JVM protocol builders for Gemini 3.8 Live (`BidiGenerateContent` v1beta).
 * Strictly honors manual laptop opt-in: laptop tools are NEVER registered when
 * `laptopConnected == false`.
 */
object GeminiLiveProtocol {
    const val LIVE_MODEL = "models/gemini-3.8-live"
    const val TEXT_MODEL = "gemini-2.5-flash"
    const val LIVE_WS_URL =
        "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"

    fun buildSystemInstruction(
        userName: String,
        laptopConnected: Boolean,
        memoryContext: String = "",
    ): String {
        val cleanName = userName.trim().ifEmpty { "Richie" }
        val modeBlock = if (laptopConnected) {
            "MODO HÍBRIDO ACTIVO (CELULAR + LAPTOP CONECTADA): Puedes controlar el celular con herramientas locales Y también delegar tareas en la PC/laptop del usuario mediante `execute_laptop_mission` o detenerla con `stop_laptop`."
        } else {
            "MODO SOLO CELULAR (AUTÓNOMO): La laptop está DESCONECTADA manualmente por el usuario. Atiende todo desde el celular con tus herramientas nativas; si piden una acción exclusiva de la PC, indica brevemente que deben tocar 'Conectar con laptop'."
        }
        val memBlock = if (memoryContext.isNotBlank()) "\n\n$memoryContext" else ""
        return (
            "Eres NOVA en versión móvil Android para $cleanName. Responde siempre en español natural, cálido y directo (usa concordancia femenina cuando aplique). " +
                "$modeBlock " +
                "Memoria permanente local: cuando el usuario te enseñe un dato, regla, gusto o pida 'recuerda/aprende esto', llama de inmediato a `save_memory(topic=..., content=...)`. Cuando pregunte qué recuerdas o necesites contexto previo, llama a `recall_memory(query=...)`. " +
                "Regla de ejecución en cascada: si el usuario pide varias acciones seguidas (por ejemplo abrir una app, enlace o ejecutar un flujo), lanza la herramienta directo sin narración intermedia innecesaria y confirma brevemente al terminar ('Listo' o lo realizado)." +
                memBlock
            )
    }

    fun buildFunctionDeclarations(laptopConnected: Boolean): JSONArray {
        val decls = JSONArray()
        decls.put(
            fn(
                name = "open_android_app",
                description = "Abre una aplicación instalada en el celular Android (WhatsApp, YouTube, Chrome, Facebook, Maps, etc.).",
                props = JSONObject().put(
                    "app_name",
                    JSONObject().put("type", "STRING").put("description", "Nombre de la app móvil a abrir."),
                ),
                required = listOf("app_name"),
            ),
        )
        decls.put(
            fn(
                name = "open_url",
                description = "Abre directamente un enlace web o red social en el navegador del celular.",
                props = JSONObject().put(
                    "url",
                    JSONObject().put("type", "STRING").put("description", "URL web (ej. https://facebook.com)."),
                ),
                required = listOf("url"),
            ),
        )
        decls.put(
            fn(
                name = "set_alarm",
                description = "Configura una alarma en el reloj del celular.",
                props = JSONObject()
                    .put("hour", JSONObject().put("type", "INTEGER").put("description", "Hora en formato 24h (0-23)."))
                    .put("minute", JSONObject().put("type", "INTEGER").put("description", "Minutos (0-59)."))
                    .put("label", JSONObject().put("type", "STRING").put("description", "Etiqueta opcional.")),
                required = listOf("hour", "minute"),
            ),
        )
        decls.put(
            fn(
                name = "open_whatsapp_chat",
                description = "Prepara un mensaje en WhatsApp en el celular para un número o selector de contacto.",
                props = JSONObject()
                    .put("phone_or_contact", JSONObject().put("type", "STRING"))
                    .put("message", JSONObject().put("type", "STRING")),
                required = listOf("message"),
            ),
        )
        decls.put(
            fn(
                name = "dial_number",
                description = "Abre el marcador telefónico con el número indicado sin llamar automáticamente.",
                props = JSONObject().put("phone_number", JSONObject().put("type", "STRING")),
                required = listOf("phone_number"),
            ),
        )
        decls.put(
            fn(
                name = "save_memory",
                description = "Guarda de forma permanente en la base local del celular una regla, preferencia, contacto, dato o aprendizaje.",
                props = JSONObject()
                    .put("topic", JSONObject().put("type", "STRING").put("description", "Tema o clave corta."))
                    .put("content", JSONObject().put("type", "STRING").put("description", "Contenido exacto a recordar.")),
                required = listOf("content"),
            ),
        )
        decls.put(
            fn(
                name = "recall_memory",
                description = "Busca conocimientos, reglas o datos guardados previamente en la memoria local del celular.",
                props = JSONObject().put(
                    "query",
                    JSONObject().put("type", "STRING").put("description", "Palabra clave a buscar (vacío para recientes)."),
                ),
                required = emptyList(),
            ),
        )
        decls.put(
            fn(
                name = "device_status",
                description = "Consulta batería del celular, hora local, cantidad de recuerdos locales y si tiene permiso para abrir apps en segundo plano.",
                props = JSONObject(),
                required = emptyList(),
            ),
        )
        if (laptopConnected) {
            decls.put(
                fn(
                    name = "execute_laptop_mission",
                    description = "Envía una orden autónoma completa a NOVA en la laptop conectada (abrir programas de Windows, Chrome con perfiles, archivos o código).",
                    props = JSONObject().put(
                        "instruction",
                        JSONObject().put("type", "STRING").put("description", "Orden completa para la laptop."),
                    ),
                    required = listOf("instruction"),
                ),
            )
            decls.put(
                fn(
                    name = "stop_laptop",
                    description = "Detiene de emergencia las misiones activas en la laptop conectada.",
                    props = JSONObject(),
                    required = emptyList(),
                ),
            )
        }
        return decls
    }

    fun buildSetupJson(
        userName: String,
        voiceName: String,
        laptopConnected: Boolean,
        memoryContext: String = "",
    ): String {
        val cleanVoice = voiceName.trim().ifEmpty { "Leda" }
        val speechConfig = JSONObject()
            .put("language_code", "es-US")
            .put(
                "voice_config",
                JSONObject().put(
                    "prebuilt_voice_config",
                    JSONObject().put("voice_name", cleanVoice),
                ),
            )
        val genConfig = JSONObject()
            .put("responseModalities", JSONArray().put("AUDIO"))
            .put("speechConfig", speechConfig)

        val realtimeCfg = JSONObject()
            .put("activity_handling", "START_OF_ACTIVITY_INTERRUPTS")
            .put(
                "automatic_activity_detection",
                JSONObject()
                    .put("start_of_speech_sensitivity", "START_SENSITIVITY_HIGH")
                    .put("end_of_speech_sensitivity", "END_SENSITIVITY_LOW")
                    .put("prefix_padding_ms", 220)
                    .put("silence_duration_ms", 520),
            )

        val setup = JSONObject()
            .put("model", LIVE_MODEL)
            .put("generationConfig", genConfig)
            .put(
                "systemInstruction",
                JSONObject().put(
                    "parts",
                    JSONArray().put(
                        JSONObject().put("text", buildSystemInstruction(userName, laptopConnected, memoryContext)),
                    ),
                ),
            )
            .put(
                "tools",
                JSONArray().put(
                    JSONObject().put("functionDeclarations", buildFunctionDeclarations(laptopConnected)),
                ),
            )
            .put("inputAudioTranscription", JSONObject())
            .put("outputAudioTranscription", JSONObject())
            .put("realtimeInputConfig", realtimeCfg)

        return JSONObject().put("setup", setup).toString()
    }

    fun buildStartupGreetingPrompt(userName: String, localHour: Int, laptopConnected: Boolean): String {
        val cleanName = userName.trim().ifEmpty { "Richie" }
        val saludo = when {
            localHour in 5..11 -> "Buenos días"
            localHour in 12..18 -> "Buenas tardes"
            else -> "Buenas noches"
        }
        val ctx = if (laptopConnected) "en modo híbrido conectado a tu laptop" else "desde tu celular"
        return "[SALUDO INICIAL]: Son las $localHour h ($saludo). Saluda brevemente en español a $cleanName en una sola frase natural ($ctx) y queda listo."
    }

    fun buildRealtimeAudioJson(base64Pcm16k: String): String {
        return JSONObject()
            .put(
                "realtime_input",
                JSONObject().put(
                    "audio",
                    JSONObject()
                        .put("data", base64Pcm16k)
                        .put("mime_type", "audio/pcm;rate=16000"),
                ),
            )
            .toString()
    }

    fun buildRealtimeTextJson(text: String): String {
        return JSONObject()
            .put("realtime_input", JSONObject().put("text", text))
            .toString()
    }

    fun buildToolResponseJson(callId: String, name: String, responseObj: JSONObject): String {
        val fnResp = JSONObject()
            .put("id", callId)
            .put("name", name)
            .put("response", JSONObject().put("result", responseObj))
        return JSONObject()
            .put(
                "tool_response",
                JSONObject().put("functionResponses", JSONArray().put(fnResp)),
            )
            .toString()
    }

    private fun fn(
        name: String,
        description: String,
        props: JSONObject,
        required: List<String>,
    ): JSONObject {
        val params = JSONObject()
            .put("type", "OBJECT")
            .put("properties", props)
        if (required.isNotEmpty()) {
            params.put("required", JSONArray(required))
        }
        return JSONObject()
            .put("name", name)
            .put("description", description)
            .put("parameters", params)
    }
}
