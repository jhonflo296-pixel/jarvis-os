package com.jarvisos.mobile.config

import android.content.Context

/**
 * Local settings persisted on the phone.
 *
 * Notice there is intentionally NO persisted auto-connect flag for the laptop:
 * every cold start stays strictly in autonomous phone-only mode until the user
 * explicitly taps "Conectar con laptop".
 */
class JarvisPrefs(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences("jarvis_mobile_prefs", Context.MODE_PRIVATE)

    var geminiApiKey: String
        get() = prefs.getString("gemini_api_key", "")?.trim().orEmpty()
        set(value) = prefs.edit().putString("gemini_api_key", value.trim()).apply()

    var voiceName: String
        get() = prefs.getString("voice_name", "Leda")?.trim().orEmpty().ifEmpty { "Leda" }
        set(value) = prefs.edit().putString("voice_name", value.trim().ifEmpty { "Leda" }).apply()

    var userName: String
        get() = prefs.getString("user_name", "Richie")?.trim().orEmpty().ifEmpty { "Richie" }
        set(value) = prefs.edit().putString("user_name", value.trim().ifEmpty { "Richie" }).apply()

    var laptopUrl: String
        get() = prefs.getString("laptop_url", "")?.trim().orEmpty()
        set(value) = prefs.edit().putString("laptop_url", value.trim()).apply()

    var laptopToken: String
        get() = prefs.getString("laptop_token", "")?.trim().orEmpty()
        set(value) = prefs.edit().putString("laptop_token", value.trim()).apply()

    companion object {
        val VOICE_OPTIONS = listOf("Leda", "Kore", "Aoede", "Puck", "Fenrir")
    }
}
