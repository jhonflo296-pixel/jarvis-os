package com.jarvisos.mobile

import com.jarvisos.mobile.bridge.BridgeState
import com.jarvisos.mobile.bridge.LaptopBridgeClient
import com.jarvisos.mobile.voice.GeminiLiveProtocol
import com.jarvisos.mobile.voice.PcmAudioProcessor
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class HybridBridgeLogicTest {
    @Test
    fun laptopBridgeStartsDisconnectedAndBlocksMissionsWithoutManualConnect() {
        val bridge = LaptopBridgeClient()
        assertEquals(BridgeState.DISCONNECTED, bridge.state)
        assertFalse(bridge.isConnected())

        val result = bridge.executeMission("Abre Chrome en la laptop")
        assertFalse(result.ok)
        assertEquals("disconnected", result.status)
        assertTrue(result.responseText.contains("Conectar con laptop"))
        assertFalse(bridge.stopLaptop())
    }

    @Test
    fun phoneOnlyLiveSetupExcludesLaptopToolsAndMentionsSoloCelular() {
        val raw = GeminiLiveProtocol.buildSetupJson(
            userName = "Richie",
            voiceName = "Leda",
            laptopConnected = false,
        )
        val root = JSONObject(raw)
        val setup = root.getJSONObject("setup")
        assertEquals("models/gemini-3.8-live", setup.getString("model"))

        val genCfg = setup.getJSONObject("generationConfig")
        assertEquals("AUDIO", genCfg.getJSONArray("responseModalities").getString(0))
        val speechCfg = genCfg.getJSONObject("speechConfig")
        assertEquals("es-US", speechCfg.getString("language_code"))
        assertEquals(
            "Leda",
            speechCfg.getJSONObject("voice_config").getJSONObject("prebuilt_voice_config").getString("voice_name"),
        )

        val sysText = setup.getJSONObject("systemInstruction").getJSONArray("parts").getJSONObject(0).getString("text")
        assertTrue(sysText.contains("Eres NOVA"))
        assertTrue(sysText.contains("SOLO CELULAR"))

        val decls = setup.getJSONArray("tools").getJSONObject(0).getJSONArray("functionDeclarations")
        val names = (0 until decls.length()).map { decls.getJSONObject(it).getString("name") }
        assertTrue("open_android_app" in names)
        assertTrue("device_status" in names)
        assertFalse("execute_laptop_mission" in names)
        assertFalse("stop_laptop" in names)
    }

    @Test
    fun hybridLiveSetupIncludesLaptopToolsAndExactWireSchema() {
        val raw = GeminiLiveProtocol.buildSetupJson(
            userName = "Richie",
            voiceName = "Kore",
            laptopConnected = true,
        )
        val root = JSONObject(raw)
        val setup = root.getJSONObject("setup")
        val rtCfg = setup.getJSONObject("realtimeInputConfig")
        assertEquals("START_OF_ACTIVITY_INTERRUPTS", rtCfg.getString("activity_handling"))
        assertEquals(520, rtCfg.getJSONObject("automatic_activity_detection").getInt("silence_duration_ms"))

        val decls = setup.getJSONArray("tools").getJSONObject(0).getJSONArray("functionDeclarations")
        val names = (0 until decls.length()).map { decls.getJSONObject(it).getString("name") }
        assertTrue("open_android_app" in names)
        assertTrue("execute_laptop_mission" in names)
        assertTrue("stop_laptop" in names)
    }

    @Test
    fun toolResponseJsonMatchesGeminiLiveWireFormat() {
        val json = JSONObject(
            GeminiLiveProtocol.buildToolResponseJson(
                callId = "call_123",
                name = "open_android_app",
                responseObj = JSONObject().put("ok", true),
            ),
        )
        val fnResps = json.getJSONObject("tool_response").getJSONArray("functionResponses")
        assertEquals(1, fnResps.length())
        assertEquals("call_123", fnResps.getJSONObject(0).getString("id"))
        assertEquals("open_android_app", fnResps.getJSONObject(0).getString("name"))
        assertTrue(fnResps.getJSONObject(0).getJSONObject("response").getJSONObject("result").getBoolean("ok"))
    }

    @Test
    fun pcmAudioProcessorBoostsVolumeAndClampsWithoutOverflow() {
        fun encodeSamples(vararg samples: Int): ByteArray {
            val out = ByteArray(samples.size * 2)
            samples.forEachIndexed { idx, s ->
                out[idx * 2] = (s and 0xFF).toByte()
                out[idx * 2 + 1] = ((s shr 8) and 0xFF).toByte()
            }
            return out
        }

        fun decodeSample(bytes: ByteArray, index: Int): Int {
            val lo = bytes[index * 2].toInt() and 0xFF
            val hi = bytes[index * 2 + 1].toInt()
            return (hi shl 8) or lo
        }

        val input = encodeSamples(0, 3000, -3000, 30000, -30000)
        val boosted = PcmAudioProcessor.applyGainPcm16(input, 1.8f)

        assertEquals(0, decodeSample(boosted, 0))
        assertTrue(decodeSample(boosted, 1) > 5000)
        assertTrue(decodeSample(boosted, 2) < -5000)
        assertTrue(decodeSample(boosted, 3) in 28000..32767)
        assertTrue(decodeSample(boosted, 4) in -32767..-28000)
    }

    @Test
    fun pcmAudioProcessorClampsGainBounds() {
        assertEquals(PcmAudioProcessor.MIN_VOICE_GAIN, PcmAudioProcessor.clampGain(0.2f), 0.001f)
        assertEquals(PcmAudioProcessor.MAX_VOICE_GAIN, PcmAudioProcessor.clampGain(9.0f), 0.001f)
        assertEquals(1.8f, PcmAudioProcessor.clampGain(1.8f), 0.001f)
    }
}
