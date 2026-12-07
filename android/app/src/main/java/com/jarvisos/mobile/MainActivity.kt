package com.jarvisos.mobile

import android.Manifest
import android.content.pm.PackageManager
import android.os.Bundle
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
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
import com.jarvisos.mobile.tools.PhoneToolExecutor
import com.jarvisos.mobile.voice.GeminiLiveClient
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class MainActivity : AppCompatActivity() {
    private lateinit var prefs: JarvisPrefs
    private lateinit var laptopBridge: LaptopBridgeClient
    private lateinit var phoneTools: PhoneToolExecutor
    private lateinit var liveClient: GeminiLiveClient

    private lateinit var txtModeBadge: TextView
    private lateinit var txtBridgeStatus: TextView
    private lateinit var btnToggleLaptop: Button
    private lateinit var btnStopLaptop: Button
    private lateinit var btnVoiceOrb: Button
    private lateinit var txtVoiceStatus: TextView
    private lateinit var scrollChat: ScrollView
    private lateinit var txtChatLog: TextView
    private lateinit var editPrompt: EditText
    private lateinit var btnSend: Button
    private lateinit var btnSettings: Button

    private val requestMicLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            if (granted) {
                liveClient.startVoiceSession(prefs.geminiApiKey, prefs.userName, prefs.voiceName)
            } else {
                appendLog("Sistema", "Permiso de micrófono denegado. Puedes usar el chat de texto o activarlo en Ajustes.")
            }
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        prefs = JarvisPrefs(this)
        laptopBridge = LaptopBridgeClient()
        phoneTools = PhoneToolExecutor(this, laptopBridge)
        liveClient = GeminiLiveClient(
            scope = lifecycleScope,
            phoneTools = phoneTools,
            laptopBridge = laptopBridge,
            onStatusChange = { status ->
                runOnUiThread { txtVoiceStatus.text = status }
            },
            onTranscript = { speaker, text ->
                runOnUiThread { appendLog(speaker, text) }
            },
            onActiveChanged = { isActive ->
                runOnUiThread {
                    btnVoiceOrb.text = getString(if (isActive) R.string.btn_talk_stop else R.string.btn_talk_start)
                    btnVoiceOrb.setBackgroundResource(if (isActive) R.drawable.bg_orb_active else R.drawable.bg_orb_idle)
                }
            },
        )

        txtModeBadge = findViewById(R.id.txtModeBadge)
        txtBridgeStatus = findViewById(R.id.txtBridgeStatus)
        btnToggleLaptop = findViewById(R.id.btnToggleLaptop)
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

        // Strict manual startup: ALWAYS begins in Solo Celular mode, never scanning LAN.
        updateBridgeUi()
        appendLog(
            "Sistema",
            "JARVIS móvil listo en modo SOLO CELULAR. Toca '🎙 Hablar con JARVIS' para voz en vivo o 'Conectar con laptop' cuando quieras controlar tu PC.",
        )
    }

    override fun onDestroy() {
        super.onDestroy()
        liveClient.stopVoiceSession()
    }

    private fun onToggleLaptopClicked() {
        if (laptopBridge.isConnected()) {
            laptopBridge.disconnectManually()
            updateBridgeUi()
            appendLog("Sistema", "Laptop desconectada manualmente. JARVIS continúa solo en tu celular.")
            liveClient.reconnectIfVoiceActive()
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
                appendLog(
                    "Sistema",
                    "Puente híbrido conectado manualmente a ${health.baseUrl} (modo ${health.mode}).",
                )
                liveClient.reconnectIfVoiceActive()
            }.onFailure {
                appendLog("Sistema", laptopBridge.lastError.ifEmpty { "No se pudo conectar con la laptop." })
            }
        }
    }

    private fun onStopLaptopClicked() {
        if (!laptopBridge.isConnected()) return
        lifecycleScope.launch(Dispatchers.IO) {
            val stopped = laptopBridge.stopLaptop()
            withContext(Dispatchers.Main) {
                appendLog(
                    "Sistema",
                    if (stopped) "Señal STOP enviada a la laptop." else "No se pudo detener la laptop.",
                )
            }
        }
    }

    private fun onVoiceOrbClicked() {
        if (liveClient.isActive()) {
            liveClient.stopVoiceSession()
            return
        }
        if (prefs.geminiApiKey.isEmpty()) {
            showSettingsDialog(connectAfterSave = false)
            appendLog("Sistema", "Ingresa tu Gemini API Key en Ajustes (⚙) para activar la voz en tu celular.")
            return
        }
        val hasMic =
            ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED
        if (!hasMic) {
            requestMicLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        liveClient.startVoiceSession(prefs.geminiApiKey, prefs.userName, prefs.voiceName)
    }

    private fun submitTypedPrompt() {
        val text = editPrompt.text.toString().trim()
        if (text.isEmpty()) return
        editPrompt.setText("")
        liveClient.sendTextCommand(prefs.geminiApiKey, text)
    }

    private fun updateBridgeUi() {
        if (laptopBridge.isConnected()) {
            txtModeBadge.text = getString(R.string.mode_hybrid_connected)
            txtModeBadge.setBackgroundResource(R.drawable.bg_pill_laptop)
            txtBridgeStatus.text = "Conectado manualmente a ${laptopBridge.activeUrl}"
            btnToggleLaptop.text = getString(R.string.btn_disconnect_laptop)
            btnStopLaptop.visibility = View.VISIBLE
        } else {
            txtModeBadge.text = getString(R.string.mode_phone_only)
            txtModeBadge.setBackgroundResource(R.drawable.bg_pill_phone)
            txtBridgeStatus.text =
                if (laptopBridge.lastError.isNotEmpty()) {
                    laptopBridge.lastError
                } else {
                    getString(R.string.bridge_subtitle_disconnected)
                }
            btnToggleLaptop.text = getString(R.string.btn_connect_laptop)
            btnStopLaptop.visibility = View.GONE
        }
    }

    private fun showSettingsDialog(connectAfterSave: Boolean) {
        val view = layoutInflater.inflate(R.layout.dialog_settings, null)
        val editApiKey = view.findViewById<EditText>(R.id.editApiKey)
        val spinnerVoice = view.findViewById<Spinner>(R.id.spinnerVoice)
        val editUserName = view.findViewById<EditText>(R.id.editUserName)
        val editLaptopUrl = view.findViewById<EditText>(R.id.editLaptopUrl)
        val editLaptopToken = view.findViewById<EditText>(R.id.editLaptopToken)

        editApiKey.setText(prefs.geminiApiKey)
        editUserName.setText(prefs.userName)
        editLaptopUrl.setText(prefs.laptopUrl)
        editLaptopToken.setText(prefs.laptopToken)

        val adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, JarvisPrefs.VOICE_OPTIONS)
        spinnerVoice.adapter = adapter
        val idx = JarvisPrefs.VOICE_OPTIONS.indexOf(prefs.voiceName).coerceAtLeast(0)
        spinnerVoice.setSelection(idx)

        AlertDialog.Builder(this)
            .setTitle("Configuración de JARVIS Móvil")
            .setView(view)
            .setPositiveButton("Guardar") { _, _ ->
                prefs.geminiApiKey = editApiKey.text.toString()
                prefs.voiceName = JarvisPrefs.VOICE_OPTIONS.getOrElse(spinnerVoice.selectedItemPosition) { "Leda" }
                prefs.userName = editUserName.text.toString()
                prefs.laptopUrl = editLaptopUrl.text.toString()
                prefs.laptopToken = editLaptopToken.text.toString()
                if (connectAfterSave && prefs.laptopUrl.isNotEmpty() && prefs.laptopToken.isNotEmpty()) {
                    performManualLaptopConnect()
                }
            }
            .setNegativeButton("Cancelar", null)
            .show()
    }

    private fun appendLog(speaker: String, message: String) {
        val clean = message.trim()
        if (clean.isEmpty()) return
        val existing = txtChatLog.text?.toString().orEmpty()
        val line = "[$speaker]: $clean"
        txtChatLog.text = if (existing.isEmpty()) line else "$existing\n\n$line"
        scrollChat.post { scrollChat.fullScroll(View.FOCUS_DOWN) }
    }
}
