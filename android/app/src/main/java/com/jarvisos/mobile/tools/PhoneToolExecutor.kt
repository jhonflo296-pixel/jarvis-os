package com.jarvisos.mobile.tools

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.BatteryManager
import android.provider.AlarmClock
import android.provider.Settings
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import com.jarvisos.mobile.memory.NovaMemoryDb
import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import java.text.Normalizer
import java.time.LocalTime

/**
 * Executes native Android device actions + local persistent memory operations,
 * and checks `Settings.canDrawOverlays` so background app launches work reliably
 * on Android 10–15 once the user grants "Mostrar sobre otras apps".
 */
class PhoneToolExecutor(
    private val context: Context,
    private val laptopBridge: LaptopBridgeClient,
    private val memoryDb: NovaMemoryDb,
) {
    fun execute(toolName: String, args: JSONObject): JSONObject {
        return when (toolName) {
            "open_android_app" -> openAndroidApp(args.optString("app_name"))
            "open_url" -> openUrl(args.optString("url"))
            "set_alarm" -> setAlarm(
                hour = args.optInt("hour", -1),
                minute = args.optInt("minute", 0),
                label = args.optString("label", "Alarma NOVA"),
            )
            "open_whatsapp_chat" -> openWhatsAppChat(
                phoneOrContact = args.optString("phone_or_contact"),
                message = args.optString("message"),
            )
            "dial_number" -> dialNumber(args.optString("phone_number"))
            "save_memory" -> saveMemory(args.optString("topic"), args.optString("content"))
            "recall_memory" -> recallMemory(args.optString("query"))
            "device_status" -> deviceStatus()
            "execute_laptop_mission" -> executeLaptopMission(args.optString("instruction"))
            "stop_laptop" -> stopLaptop()
            else -> JSONObject().put("ok", false).put("error", "Herramienta no reconocida: $toolName")
        }
    }

    private fun saveMemory(topic: String, content: String): JSONObject {
        val cleanContent = content.trim()
        if (cleanContent.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Falta el contenido a guardar en memoria.")
        }
        val rec = memoryDb.upsertMemory(
            key = topic,
            content = cleanContent,
            layer = "semantic",
            source = "mobile",
            synced = false,
        )
        return JSONObject()
            .put("ok", true)
            .put("key", rec.key)
            .put("content", rec.content)
            .put("total_memories", memoryDb.countMemories())
    }

    private fun recallMemory(query: String): JSONObject {
        val items = memoryDb.queryMemories(query, limit = 12)
        val arr = JSONArray()
        for (m in items) {
            arr.put(
                JSONObject()
                    .put("key", m.key)
                    .put("content", m.content)
                    .put("source", m.source),
            )
        }
        return JSONObject()
            .put("ok", true)
            .put("count", items.size)
            .put("memories", arr)
    }

    private fun openAndroidApp(rawName: String): JSONObject {
        val query = foldAccents(rawName).lowercase().trim()
        if (query.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Indica el nombre de la aplicación.")
        }
        val overlayOk = Settings.canDrawOverlays(context)
        val pm = context.packageManager
        val knownPackages = listOf(
            "whatsapp business" to "com.whatsapp.w4b",
            "whatsapp" to "com.whatsapp",
            "chrome" to "com.android.chrome",
            "youtube" to "com.google.android.youtube",
            "maps" to "com.google.android.apps.maps",
            "google maps" to "com.google.android.apps.maps",
            "gmail" to "com.google.android.gm",
            "spotify" to "com.spotify.music",
            "telegram" to "org.telegram.messenger",
            "facebook" to "com.facebook.katana",
            "instagram" to "com.instagram.android",
            "tiktok" to "com.zhiliaoapp.musically",
            "camara" to "com.android.camera",
            "calculadora" to "com.google.android.calculator",
            "reloj" to "com.google.android.deskclock",
            "ajustes" to "com.android.settings",
            "configuracion" to "com.android.settings",
        )
        for ((alias, pkg) in knownPackages) {
            if (query.contains(alias)) {
                val launch = pm.getLaunchIntentForPackage(pkg)
                if (launch != null) {
                    launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED)
                    return startActivitySafely(launch, overlayOk)
                        .put("opened", pkg)
                        .put("app_name", rawName)
                }
            }
        }
        val launcherIntent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val resolved = pm.queryIntentActivities(launcherIntent, 0)
        val match = resolved.firstOrNull { info ->
            val label = foldAccents(info.loadLabel(pm).toString()).lowercase()
            label == query || label.contains(query) || query.contains(label)
        }
        if (match != null) {
            val pkg = match.activityInfo.packageName
            val launch = pm.getLaunchIntentForPackage(pkg)
            if (launch != null) {
                launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED)
                return startActivitySafely(launch, overlayOk)
                    .put("opened", pkg)
                    .put("app_name", match.loadLabel(pm).toString())
            }
        }
        return JSONObject()
            .put("ok", false)
            .put("overlay_permission_granted", overlayOk)
            .put("error", "No encontré la aplicación '$rawName' en el celular.")
    }

    private fun openUrl(rawUrl: String): JSONObject {
        var clean = rawUrl.trim()
        if (clean.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Falta especificar la URL.")
        }
        if (!clean.startsWith("http://") && !clean.startsWith("https://")) {
            clean = "https://$clean"
        }
        val overlayOk = Settings.canDrawOverlays(context)
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(clean))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return startActivitySafely(intent, overlayOk).put("url", clean)
    }

    private fun setAlarm(hour: Int, minute: Int, label: String): JSONObject {
        if (hour !in 0..23 || minute !in 0..59) {
            return JSONObject().put("ok", false).put("error", "Hora inválida ($hour:$minute).")
        }
        return try {
            val intent = Intent(AlarmClock.ACTION_SET_ALARM)
                .putExtra(AlarmClock.EXTRA_HOUR, hour)
                .putExtra(AlarmClock.EXTRA_MINUTES, minute)
                .putExtra(AlarmClock.EXTRA_MESSAGE, label.ifBlank { "NOVA" })
                .putExtra(AlarmClock.EXTRA_SKIP_UI, true)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(intent)
            JSONObject().put("ok", true).put("hour", hour).put("minute", minute).put("label", label)
        } catch (exc: Exception) {
            JSONObject().put("ok", false).put("error", exc.message ?: "No se pudo programar la alarma.")
        }
    }

    private fun openWhatsAppChat(phoneOrContact: String, message: String): JSONObject {
        val digits = phoneOrContact.filter { it.isDigit() }
        val encoded = URLEncoder.encode(message.trim(), "UTF-8")
        val overlayOk = Settings.canDrawOverlays(context)
        val intent = if (digits.length >= 6) {
            Intent(Intent.ACTION_VIEW, Uri.parse("https://wa.me/$digits?text=$encoded"))
        } else {
            Intent(Intent.ACTION_SEND)
                .setType("text/plain")
                .setPackage("com.whatsapp")
                .putExtra(Intent.EXTRA_TEXT, message.trim())
        }
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return startActivitySafely(intent, overlayOk)
            .put("target", phoneOrContact)
            .put("note", "Se abrió WhatsApp en el celular para revisar/confirmar.")
    }

    private fun dialNumber(phoneNumber: String): JSONObject {
        val clean = phoneNumber.filter { it.isDigit() || it == '+' }
        if (clean.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Número telefónico vacío.")
        }
        val overlayOk = Settings.canDrawOverlays(context)
        val intent = Intent(Intent.ACTION_DIAL, Uri.parse("tel:$clean"))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return startActivitySafely(intent, overlayOk).put("dialed", clean)
    }

    private fun startActivitySafely(intent: Intent, overlayOk: Boolean): JSONObject {
        return try {
            context.startActivity(intent)
            JSONObject()
                .put("ok", true)
                .put("overlay_permission_granted", overlayOk)
                .apply {
                    if (!overlayOk) {
                        put(
                            "hint",
                            "Si estabas fuera de NOVA y no se abrió la app, activa 'Mostrar sobre otras apps' en Ajustes (⚙) de NOVA.",
                        )
                    }
                }
        } catch (exc: Exception) {
            JSONObject()
                .put("ok", false)
                .put("overlay_permission_granted", overlayOk)
                .put(
                    "error",
                    if (!overlayOk) {
                        "Android bloqueó abrir la app en segundo plano. Activa 'Mostrar sobre otras apps' en Ajustes (⚙) de NOVA."
                    } else {
                        exc.message ?: "No se pudo abrir la aplicación."
                    },
                )
        }
    }

    private fun deviceStatus(): JSONObject {
        val bm = context.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        val pct = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
        val now = LocalTime.now()
        return JSONObject()
            .put("ok", true)
            .put("battery_percent", pct)
            .put("local_time", String.format("%02d:%02d", now.hour, now.minute))
            .put("saved_memories_count", memoryDb.countMemories())
            .put("overlay_permission_granted", Settings.canDrawOverlays(context))
            .put("laptop_connected", laptopBridge.isConnected())
            .put("laptop_url", laptopBridge.activeUrl)
    }

    private fun executeLaptopMission(instruction: String): JSONObject {
        val res = laptopBridge.executeMission(instruction)
        return JSONObject()
            .put("ok", res.ok)
            .put("status", res.status)
            .put("response", res.responseText)
            .apply {
                if (!res.pendingApprovalId.isNullOrBlank()) {
                    put("pending_approval", res.pendingApprovalId)
                }
            }
    }

    private fun stopLaptop(): JSONObject {
        if (!laptopBridge.isConnected()) {
            return JSONObject()
                .put("ok", false)
                .put("error", "La laptop no está conectada manualmente.")
        }
        val stopped = laptopBridge.stopLaptop()
        return JSONObject().put("ok", stopped)
    }

    private fun foldAccents(value: String): String {
        return Normalizer.normalize(value, Normalizer.Form.NFD)
            .replace(Regex("\\p{InCombiningDiacriticalMarks}+"), "")
    }
}
