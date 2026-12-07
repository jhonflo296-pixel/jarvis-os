package com.jarvisos.mobile.tools

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.BatteryManager
import android.provider.AlarmClock
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import org.json.JSONObject
import java.net.URLEncoder
import java.time.LocalTime

/**
 * Executes native Android device actions directly on the phone, completely
 * independent of the laptop, plus optional opt-in delegation when the user
 * has manually enabled the laptop bridge.
 */
class PhoneToolExecutor(
    private val context: Context,
    private val laptopBridge: LaptopBridgeClient,
) {
    fun execute(toolName: String, args: JSONObject): JSONObject {
        return when (toolName) {
            "open_android_app" -> openAndroidApp(args.optString("app_name"))
            "open_url" -> openUrl(args.optString("url"))
            "set_alarm" -> setAlarm(
                hour = args.optInt("hour", -1),
                minute = args.optInt("minute", 0),
                label = args.optString("label", "Alarma JARVIS"),
            )
            "open_whatsapp_chat" -> openWhatsAppChat(
                phoneOrContact = args.optString("phone_or_contact"),
                message = args.optString("message"),
            )
            "dial_number" -> dialNumber(args.optString("phone_number"))
            "device_status" -> deviceStatus()
            "execute_laptop_mission" -> executeLaptopMission(args.optString("instruction"))
            "stop_laptop" -> stopLaptop()
            else -> JSONObject().put("ok", false).put("error", "Herramienta no reconocida: $toolName")
        }
    }

    private fun openAndroidApp(rawName: String): JSONObject {
        val query = rawName.trim().lowercase()
        if (query.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Indica el nombre de la aplicación.")
        }
        val pm = context.packageManager
        val knownPackages = listOf(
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
            "cámara" to "com.android.camera",
            "calculadora" to "com.google.android.calculator",
            "reloj" to "com.google.android.deskclock",
            "ajustes" to "com.android.settings",
            "configuracion" to "com.android.settings",
            "configuración" to "com.android.settings",
        )
        for ((alias, pkg) in knownPackages) {
            if (query.contains(alias)) {
                val launch = pm.getLaunchIntentForPackage(pkg)
                if (launch != null) {
                    launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    context.startActivity(launch)
                    return JSONObject().put("ok", true).put("opened", pkg).put("app_name", rawName)
                }
            }
        }
        val launcherIntent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val resolved = pm.queryIntentActivities(launcherIntent, 0)
        val match = resolved.firstOrNull { info ->
            val label = info.loadLabel(pm).toString().lowercase()
            label == query || label.contains(query) || query.contains(label)
        }
        if (match != null) {
            val pkg = match.activityInfo.packageName
            val launch = pm.getLaunchIntentForPackage(pkg)
            if (launch != null) {
                launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                context.startActivity(launch)
                return JSONObject()
                    .put("ok", true)
                    .put("opened", pkg)
                    .put("app_name", match.loadLabel(pm).toString())
            }
        }
        return JSONObject().put("ok", false).put("error", "No encontré la aplicación '$rawName' en el celular.")
    }

    private fun openUrl(rawUrl: String): JSONObject {
        var clean = rawUrl.trim()
        if (clean.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Falta especificar la URL.")
        }
        if (!clean.startsWith("http://") && !clean.startsWith("https://")) {
            clean = "https://$clean"
        }
        return try {
            val intent = Intent(Intent.ACTION_VIEW, Uri.parse(clean))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(intent)
            JSONObject().put("ok", true).put("url", clean)
        } catch (exc: Exception) {
            JSONObject().put("ok", false).put("error", exc.message ?: "No se pudo abrir el enlace.")
        }
    }

    private fun setAlarm(hour: Int, minute: Int, label: String): JSONObject {
        if (hour !in 0..23 || minute !in 0..59) {
            return JSONObject().put("ok", false).put("error", "Hora inválida ($hour:$minute).")
        }
        return try {
            val intent = Intent(AlarmClock.ACTION_SET_ALARM)
                .putExtra(AlarmClock.EXTRA_HOUR, hour)
                .putExtra(AlarmClock.EXTRA_MINUTES, minute)
                .putExtra(AlarmClock.EXTRA_MESSAGE, label.ifBlank { "JARVIS" })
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
        return try {
            val intent = if (digits.length >= 6) {
                Intent(Intent.ACTION_VIEW, Uri.parse("https://wa.me/$digits?text=$encoded"))
            } else {
                Intent(Intent.ACTION_SEND)
                    .setType("text/plain")
                    .setPackage("com.whatsapp")
                    .putExtra(Intent.EXTRA_TEXT, message.trim())
            }
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(intent)
            JSONObject()
                .put("ok", true)
                .put("target", phoneOrContact)
                .put("note", "Se abrió WhatsApp en el celular para revisar/confirmar.")
        } catch (exc: Exception) {
            JSONObject().put("ok", false).put("error", exc.message ?: "No se pudo abrir WhatsApp.")
        }
    }

    private fun dialNumber(phoneNumber: String): JSONObject {
        val clean = phoneNumber.filter { it.isDigit() || it == '+' }
        if (clean.isEmpty()) {
            return JSONObject().put("ok", false).put("error", "Número telefónico vacío.")
        }
        return try {
            val intent = Intent(Intent.ACTION_DIAL, Uri.parse("tel:$clean"))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            context.startActivity(intent)
            JSONObject().put("ok", true).put("dialed", clean)
        } catch (exc: Exception) {
            JSONObject().put("ok", false).put("error", exc.message ?: "No se pudo abrir el marcador.")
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
}
