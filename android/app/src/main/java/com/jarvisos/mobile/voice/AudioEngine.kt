package com.jarvisos.mobile.voice

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.LoudnessEnhancer
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

/**
 * Full-duplex PCM audio engine optimized for loud, clear loudspeaker playback
 * (avoiding top-earpiece routing caused by USAGE_VOICE_COMMUNICATION) and clean
 * background mic capture with AEC/NS when supported by hardware.
 */
class AudioEngine(private val context: Context) {
    @Volatile
    private var running = false

    @Volatile
    var playbackGain: Float = PcmAudioProcessor.DEFAULT_VOICE_GAIN
        set(value) {
            field = PcmAudioProcessor.clampGain(value)
            applyLoudnessTarget(field)
        }

    private val audioManager: AudioManager =
        context.applicationContext.getSystemService(Context.AUDIO_SERVICE) as AudioManager

    private var recordThread: Thread? = null
    private var playThread: Thread? = null
    private var aec: AcousticEchoCanceler? = null
    private var noiseSuppressor: NoiseSuppressor? = null
    private var loudnessEnhancer: LoudnessEnhancer? = null
    private var focusRequest: AudioFocusRequest? = null
    private val playbackQueue = LinkedBlockingQueue<ByteArray>(240)

    @Volatile
    private var audioTrack: AudioTrack? = null

    @SuppressLint("MissingPermission")
    fun start(onMicFrame: (ByteArray) -> Unit) {
        if (running) return
        running = true
        playbackQueue.clear()

        configureLoudspeakerOutput()

        val minPlayBytes = AudioTrack.getMinBufferSize(
            24000,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(4800)

        val playAttrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()

        focusRequest = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
            .setAudioAttributes(playAttrs)
            .setOnAudioFocusChangeListener { }
            .build()
        try {
            focusRequest?.let { audioManager.requestAudioFocus(it) }
        } catch (_: Throwable) {
        }

        val track = AudioTrack.Builder()
            .setAudioAttributes(playAttrs)
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(24000)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build(),
            )
            .setBufferSizeInBytes(minPlayBytes * 2)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
        track.setVolume(AudioTrack.getMaxVolume())
        audioTrack = track
        try {
            loudnessEnhancer = LoudnessEnhancer(track.audioSessionId).apply {
                enabled = true
            }
            applyLoudnessTarget(playbackGain)
        } catch (_: Throwable) {
            loudnessEnhancer = null
        }
        track.play()

        playThread = thread(start = true, isDaemon = true, name = "nova-speaker") {
            while (running) {
                try {
                    val chunk = playbackQueue.poll(60, TimeUnit.MILLISECONDS) ?: continue
                    if (running && chunk.isNotEmpty()) {
                        val boosted = PcmAudioProcessor.applyGainPcm16(chunk, playbackGain)
                        track.write(boosted, 0, boosted.size)
                    }
                } catch (_: Throwable) {
                }
            }
        }

        val minRecBytes = AudioRecord.getMinBufferSize(
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(2560)

        recordThread = thread(start = true, isDaemon = true, name = "nova-mic") {
            var recorder: AudioRecord? = null
            try {
                recorder = createPreferredRecorder(minRecBytes * 2)
                val sid = recorder.audioSessionId
                if (sid != AudioManager.ERROR) {
                    if (AcousticEchoCanceler.isAvailable()) {
                        aec = AcousticEchoCanceler.create(sid)?.apply { enabled = true }
                    }
                    if (NoiseSuppressor.isAvailable()) {
                        noiseSuppressor = NoiseSuppressor.create(sid)?.apply { enabled = true }
                    }
                }
                recorder.startRecording()
                val frame = ByteArray(640) // 20 ms @ 16 kHz mono 16-bit
                while (running) {
                    val read = recorder.read(frame, 0, frame.size)
                    if (read > 0) {
                        onMicFrame(if (read == frame.size) frame.copyOf() else frame.copyOf(read))
                    }
                }
            } catch (_: Throwable) {
            } finally {
                try {
                    aec?.release()
                } catch (_: Throwable) {
                }
                try {
                    noiseSuppressor?.release()
                } catch (_: Throwable) {
                }
                aec = null
                noiseSuppressor = null
                try {
                    recorder?.stop()
                    recorder?.release()
                } catch (_: Throwable) {
                }
            }
        }
    }

    private fun createPreferredRecorder(bufferSize: Int): AudioRecord {
        val candidates = intArrayOf(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            MediaRecorder.AudioSource.MIC,
        )
        for (src in candidates) {
            try {
                val candidate = AudioRecord(
                    src,
                    16000,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    bufferSize,
                )
                if (candidate.state == AudioRecord.STATE_INITIALIZED) {
                    return candidate
                }
                candidate.release()
            } catch (_: Throwable) {
            }
        }
        return AudioRecord(
            MediaRecorder.AudioSource.DEFAULT,
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            bufferSize,
        )
    }

    private fun configureLoudspeakerOutput() {
        try {
            audioManager.mode = AudioManager.MODE_NORMAL
            val hasExternalHeadset = hasHeadsetConnected()
            if (!hasExternalHeadset) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    val speaker = audioManager.availableCommunicationDevices
                        .firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
                    if (speaker != null) {
                        audioManager.setCommunicationDevice(speaker)
                    }
                } else {
                    @Suppress("DEPRECATION")
                    audioManager.isSpeakerphoneOn = true
                }
            }
        } catch (_: Throwable) {
        }
    }

    private fun hasHeadsetConnected(): Boolean {
        val outputs = audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
        return outputs.any { dev ->
            when (dev.type) {
                AudioDeviceInfo.TYPE_WIRED_HEADSET,
                AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
                AudioDeviceInfo.TYPE_USB_HEADSET,
                AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
                AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
                AudioDeviceInfo.TYPE_BLE_HEADSET -> true
                else -> false
            }
        }
    }

    private fun applyLoudnessTarget(gain: Float) {
        val enhancer = loudnessEnhancer ?: return
        try {
            val targetMb = when {
                gain >= 2.2f -> 750
                gain >= 1.5f -> 450
                else -> 0
            }
            enhancer.setTargetGain(targetMb)
        } catch (_: Throwable) {
        }
    }

    fun enqueuePlayback(pcm24k: ByteArray) {
        if (!running || pcm24k.isEmpty()) return
        if (!playbackQueue.offer(pcm24k)) {
            playbackQueue.poll()
            playbackQueue.offer(pcm24k)
        }
    }

    fun flushPlayback() {
        playbackQueue.clear()
        try {
            audioTrack?.pause()
            audioTrack?.flush()
            if (running) {
                audioTrack?.play()
            }
        } catch (_: Throwable) {
        }
    }

    fun stop() {
        running = false
        playbackQueue.clear()
        try {
            recordThread?.interrupt()
        } catch (_: Throwable) {
        }
        try {
            playThread?.interrupt()
        } catch (_: Throwable) {
        }
        try {
            loudnessEnhancer?.release()
        } catch (_: Throwable) {
        }
        loudnessEnhancer = null
        try {
            audioTrack?.pause()
            audioTrack?.flush()
            audioTrack?.stop()
            audioTrack?.release()
        } catch (_: Throwable) {
        }
        audioTrack = null
        recordThread = null
        playThread = null
        try {
            focusRequest?.let { audioManager.abandonAudioFocusRequest(it) }
        } catch (_: Throwable) {
        }
        focusRequest = null
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                audioManager.clearCommunicationDevice()
            } else {
                @Suppress("DEPRECATION")
                audioManager.isSpeakerphoneOn = false
            }
        } catch (_: Throwable) {
        }
    }
}
