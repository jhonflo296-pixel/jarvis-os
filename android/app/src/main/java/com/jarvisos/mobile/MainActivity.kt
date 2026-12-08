package com.jarvisos.mobile

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import com.jarvisos.mobile.config.JarvisPrefs
import com.jarvisos.mobile.service.NovaSessionController
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class MainActivity : AppCompatActivity() {
    private lateinit var controller: NovaSessionController
    private val prefs: JarvisPrefs
        get() = controller.prefs
    private val laptopBridge: LaptopBridgeClient
        get() = controller.laptopBridge

    private lateinit var txtModeBadge: TextView
    private lateinit var txtBridgeStatus: TextView
    private lateinit var btnToggleLaptop: Button
    private lateinit var layoutBridgeActions: LinearLayout
    private lateinit var btnSyncMemory: Button
    private lateinit var btnStopLaptop: Button
    private lateinit var btnVoiceOrb: Button
    private lateinit var txtVoiceStatus: TextView
    private lateinit var scrollChat: ScrollView
    private lateinit var txtChatLog: TextView
    private lateinit var editPrompt: EditText
    private lateinit var btnSend: Button
    private lateinit var btnSettings: Button

    private val requestPermsLauncher =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { results ->
            val micGranted =
                results[Manifest.permission.RECORD_AUDIO] == true ||
                    ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
                    PackageManager.PERMISSION_GRANTED
            if (micGranted) {
                controller.startBackgroundVoice(this)
            } else {
                controller.appendChatLine(
                    "Sistema",
                    "Permiso de micrófono denegado. Puedes usar el chat de texto o activarlo en Ajustes.",
                )
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        volumeControlStream = AudioManager.STREAM_MUSIC

        controller = NovaSessionController.get(applicationContext)

        txtModeBadge = findViewById(R.id.txtModeBadge)
        txtBridgeStatus = findViewById(R.id.txtBridgeStatus)
        btnToggleLaptop = findViewById(R.id.btnToggleLaptop)
        layoutBridgeActions = findViewById(R.id.layoutBridgeActions)
        btnSyncMemory = findViewById(R.id.btnSyncMemory)
        btnStopLaptop = findViewById(R.id.btnStopLaptop)
        btnVoiceOrb = findViewById(R.id.btnVoiceOrb)
        txtVoiceStatus = findViewById(R.id.txtVoiceStatus)
        scrollChat = findViewById(R.id.scrollChat)
        txtChatLog = findViewById(R.id.txtChatLog)
        editPrompt = findViewById(R.id.editPrompt)
        btnSend = findViewById(R.id.btnSend)
        btnSettings = findViewById(R.id.btnSettings)

        btnSettings.setOnClickListener { showSettingsDialog(connectAfterSave = false) }
        btnToggleLaptop.setOnClickListener { onToggleLaptopClicked() }
        btnSyncMemory.setOnClickListener { onSyncMemoryClicked() }
        btnStopLaptop.setOnClickListener { onStopLaptopClicked() }
        btnVoiceOrb.setOnClickListener { onVoiceOrbClicked() }
        btnSend.setOnClickListener { submitTypedPrompt() }
        editPrompt.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_SEND) {
                submitTypedPrompt()
                true
            } else {
                false
            }
        }

        lifecycleScope.launch {
            controller.voiceActive.collect { isActive ->
                btnVoiceOrb.text = getString(if (isActive) R.string.btn_talk_stop else R.string.btn_talk_start)
                btnVoiceOrb.setBackgroundResource(if (isActive) R.drawable.bg_orb_active else R.drawable.bg_orb_idle)
            }
        }
        lifecycleScope.launch {
            controller.voiceStatus.collect { status ->
                txtVoiceStatus.text = status
            }
        }
        lifecycleScope.launch {
            controller.chatLines.collect { lines ->
                txtChatLog.text = lines.joinToString("\n\n")
                scrollChat.post { scrollChat.fullScroll(View.FOCUS_DOWN) }
            }
        }

        // Strict manual startup: ALWAYS begins in Solo Celular mode, never scanning LAN.
        updateBridgeUi()
    }

    private fun onToggleLaptopClicked() {
        if (laptopBridge.isConnected()) {
            laptopBridge.disconnectManually()
            updateBridgeUi()
            controller.appendChatLine("Sistema", "Laptop desconectada manualmente. NOVA continúa solo en tu celular.")
            controller.reconnectIfVoiceActive()
            return
        }
        if (prefs.laptopUrl.isEmpty() || prefs.laptopToken.isEmpty()) {
            showSettingsDialog(connectAfterSave = true)
            return
        }
        performManualLaptopConnect()
    }

    private fun performManualLaptopConnect() {
        btnToggleLaptop.isEnabled = false
        txtBridgeStatus.text = "Conectando manualmente con ${prefs.laptopUrl}…"
        lifecycleScope.launch {
            val res = withContext(Dispatchers.IO) {
                laptopBridge.connectManually(prefs.laptopUrl, prefs.laptopToken)
            }
            btnToggleLaptop.isEnabled = true
            updateBridgeUi()
            res.onSuccess { health ->
                controller.appendChatLine(
                    "Sistema",
                    "Puente híbrido conectado manualmente a ${health.baseUrl} (modo ${health.mode}). Si quieres compartir recuerdos, toca '🔄 Sincronizar memoria'.",
                )
                controller.reconnectIfVoiceActive()
            }.onFailure {
                controller.appendChatLine("Sistema", laptopBridge.lastError.ifEmpty { "No se pudo conectar con la laptop." })
            }
        }
    }

    private fun onSyncMemoryClicked() {
        if (!laptopBridge.isConnected()) {
            controller.appendChatLine("Sistema", "Toca primero 'Conectar con laptop' para sincronizar memoria manualmente.")
            return
        }
        btnSyncMemory.isEnabled = false
        btnSyncMemory.text = "Sincronizando…"
        lifecycleScope.launch {
            val res = withContext(Dispatchers.IO) {
                controller.syncMemoryManuallyWithLaptop()
            }
            btnSyncMemory.isEnabled = true
            btnSyncMemory.text = getString(R.string.btn_sync_memory)
            res.onSuccess { summary ->
                controller.appendChatLine("Sistema", summary)
            }.onFailure { exc ->
                controller.appendChatLine(
                    "Sistema",
                    "Error al sincronizar memoria: ${exc.message.orEmpty().take(120)}",
                )
            }
        }
    }

    private fun onStopLaptopClicked() {
        if (!laptopBridge.isConnected()) return
        lifecycleScope.launch(Dispatchers.IO) {
            val stopped = laptopBridge.stopLaptop()
            withContext(Dispatchers.Main) {
                controller.appendChatLine(
                    "Sistema",
                    if (stopped) "Señal STOP enviada a la laptop." else "No se pudo detener la laptop.",
                )
            }
        }
    }

    private fun onVoiceOrbClicked() {
        if (controller.voiceActive.value) {
            controller.stopBackgroundVoice(this)
            return
        }
        if (prefs.geminiApiKey.isEmpty()) {
            showSettingsDialog(connectAfterSave = false)
            controller.appendChatLine("Sistema", "Ingresa tu Gemini API Key en Ajustes (⚙) para activar la voz en tu celular.")
            return
        }
        val missing = mutableListOf<String>()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.RECORD_AUDIO)
        }
        if (
            Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            missing.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (missing.isNotEmpty()) {
            requestPermsLauncher.launch(missing.toTypedArray())
            return
        }
        controller.startBackgroundVoice(this)
    }

    private fun submitTypedPrompt() {
        val text = editPrompt.text.toString().trim()
        if (text.isEmpty()) return
        editPrompt.setText("")
        controller.sendText(text)
    }

    private fun updateBridgeUi() {
        val memCount = try {
            controller.memoryDb.countMemories()
        } catch (_: Throwable) {
            0
        }
        if (laptopBridge.isConnected()) {
            txtModeBadge.text = getString(R.string.mode_hybrid_connected)
            txtModeBadge.setBackgroundResource(R.drawable.bg_pill_laptop)
            txtBridgeStatus.text = "Conectado manualmente a ${laptopBridge.activeUrl} · $memCount recuerdos locales"
            btnToggleLaptop.text = getString(R.string.btn_disconnect_laptop)
            layoutBridgeActions.visibility = View.VISIBLE
        } else {
            txtModeBadge.text = getString(R.string.mode_phone_only)
            txtModeBadge.setBackgroundResource(R.drawable.bg_pill_phone)
            txtBridgeStatus.text =
                if (laptopBridge.lastError.isNotEmpty()) {
                    laptopBridge.lastError
                } else {
                    "Modo autónomo en tu celular ($memCount recuerdos locales) — laptop desconectada"
                }
            btnToggleLaptop.text = getString(R.string.btn_connect_laptop)
            layoutBridgeActions.visibility = View.GONE
        }
    }

    private fun showSettingsDialog(connectAfterSave: Boolean) {
        val view = layoutInflater.inflate(R.layout.dialog_settings, null)
        val editApiKey = view.findViewById<EditText>(R.id.editApiKey)
        val spinnerVoice = view.findViewById<Spinner>(R.id.spinnerVoice)
        val spinnerGain = view.findViewById<Spinner>(R.id.spinnerGain)
        val btnOverlay = view.findViewById<Button>(R.id.btnOverlayPermission)
        val btnBattery = view.findViewById<Button>(R.id.btnBatteryUnrestricted)
        val editUserName = view.findViewById<EditText>(R.id.editUserName)
        val editLaptopUrl = view.findViewById<EditText>(R.id.editLaptopUrl)
        val editLaptopToken = view.findViewById<EditText>(R.id.editLaptopToken)

        editApiKey.setText(prefs.geminiApiKey)
        editUserName.setText(prefs.userName)
        editLaptopUrl.setText(prefs.laptopUrl)
        editLaptopToken.setText(prefs.laptopToken)

        val voiceAdapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, JarvisPrefs.VOICE_OPTIONS)
        spinnerVoice.adapter = voiceAdapter
        spinnerVoice.setSelection(JarvisPrefs.VOICE_OPTIONS.indexOf(prefs.voiceName).coerceAtLeast(0))

        val gainLabels = JarvisPrefs.VOICE_GAIN_OPTIONS.map { it.first }
        val gainAdapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, gainLabels)
        spinnerGain.adapter = gainAdapter
        val curGainIdx = JarvisPrefs.VOICE_GAIN_OPTIONS.indices
            .minByOrNull { kotlin.math.abs(JarvisPrefs.VOICE_GAIN_OPTIONS[it].second - prefs.voiceGain) } ?: 1
        spinnerGain.setSelection(curGainIdx)

        if (Settings.canDrawOverlays(this)) {
            btnOverlay.text = "✓ Mostrar sobre otras apps activo"
        }
        btnOverlay.setOnClickListener { openOverlayPermissionSettings() }

        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) {
            btnBattery.text = "✓ Segundo plano sin restricciones activo"
        }
        btnBattery.setOnClickListener { openBatteryUnrestrictedSettings() }

        AlertDialog.Builder(this)
            .setTitle("Configuración de NOVA Móvil")
            .setView(view)
            .setPositiveButton("Guardar") { _, _ ->
                prefs.geminiApiKey = editApiKey.text.toString()
                prefs.voiceName = JarvisPrefs.VOICE_OPTIONS.getOrElse(spinnerVoice.selectedItemPosition) { "Leda" }
                val selectedGain = JarvisPrefs.VOICE_GAIN_OPTIONS
                    .getOrElse(spinnerGain.selectedItemPosition) { JarvisPrefs.VOICE_GAIN_OPTIONS[1] }
                    .second
                controller.updateGain(selectedGain)
                prefs.userName = editUserName.text.toString()
                prefs.laptopUrl = editLaptopUrl.text.toString()
                prefs.laptopToken = editLaptopToken.text.toString()
                updateBridgeUi()
                if (connectAfterSave && prefs.laptopUrl.isNotEmpty() && prefs.laptopToken.isNotEmpty()) {
                    performManualLaptopConnect()
                }
            }
            .setNegativeButton("Cancelar", null)
            .show()
    }

    private fun openOverlayPermissionSettings() {
        try {
            val intent = Intent(
                Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                Uri.parse("package:$packageName"),
            )
            startActivity(intent)
        } catch (_: Throwable) {
            try {
                startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION))
            } catch (_: Throwable) {
            }
        }
    }

    private fun openBatteryUnrestrictedSettings() {
        try {
            val pm = getSystemService(POWER_SERVICE) as PowerManager
            if (!pm.isIgnoringBatteryOptimizations(packageName)) {
                val reqIntent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                    data = Uri.parse("package:$packageName")
                }
                startActivity(reqIntent)
                return
            }
        } catch (_: Throwable) {
        }
        try {
            startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        } catch (_: Throwable) {
        }
    }
}
