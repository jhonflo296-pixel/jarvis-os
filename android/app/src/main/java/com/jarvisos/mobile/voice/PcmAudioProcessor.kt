package com.jarvisos.mobile.voice

import kotlin.math.roundToInt
import kotlin.math.tanh

/**
 * Pure JVM PCM-16 helper that boosts NOVA's voice loudness clearly with smooth
 * soft-limiting above 28,000 so loudspeaker output sounds strong without harsh clipping.
 */
object PcmAudioProcessor {
    const val DEFAULT_VOICE_GAIN = 1.8f
    const val MIN_VOICE_GAIN = 1.0f
    const val MAX_VOICE_GAIN = 2.6f
    private const val KNEE_START = 28000.0
    private const val HEADROOM = 4767.0 // 32767 - 28000

    fun clampGain(gain: Float): Float = gain.coerceIn(MIN_VOICE_GAIN, MAX_VOICE_GAIN)

    fun applyGainPcm16(input: ByteArray, gain: Float): ByteArray {
        val safeGain = clampGain(gain)
        if (input.size < 2 || safeGain <= 1.01f) {
            return input
        }
        val out = input.copyOf()
        val evenLen = out.size and 1.inv()
        var i = 0
        while (i < evenLen) {
            val lo = out[i].toInt() and 0xFF
            val hi = out[i + 1].toInt()
            val sample = (hi shl 8) or lo
            if (sample != 0) {
                val scaled = sample.toDouble() * safeGain
                val limited = softLimit(scaled).roundToInt().coerceIn(-32767, 32767)
                out[i] = (limited and 0xFF).toByte()
                out[i + 1] = ((limited shr 8) and 0xFF).toByte()
            }
            i += 2
        }
        return out
    }

    private fun softLimit(x: Double): Double {
        val absX = kotlin.math.abs(x)
        if (absX <= KNEE_START) return x
        val sign = if (x >= 0.0) 1.0 else -1.0
        val excess = (absX - KNEE_START) / HEADROOM
        return sign * (KNEE_START + HEADROOM * tanh(excess))
    }
}
