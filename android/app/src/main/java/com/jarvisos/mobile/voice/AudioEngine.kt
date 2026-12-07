package com.jarvisos.mobile.voice

import android.annotation.SuppressLint
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

/**
 * Full-duplex PCM audio engine:
 * - Capture: 16 kHz mono 16-bit PCM with hardware AcousticEchoCanceler when supported.
 * - Playback: 24 kHz mono 16-bit PCM with instant barge-in flush.
 */
class AudioEngine {
    @Volatile
    private var running = false

    private var recordThread: Thread? = null
    private var playThread: Thread? = null
    private var aec: AcousticEchoCanceler? = null
    private val playbackQueue = LinkedBlockingQueue<ByteArray>(240)

    @Volatile
    private var audioTrack: AudioTrack? = null

    @SuppressLint("MissingPermission")
    fun start(onMicFrame: (ByteArray) -> Unit) {
        if (running) return
        running = true
        playbackQueue.clear()

        val minPlayBytes = AudioTrack.getMinBufferSize(
            24000,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(4800)

        val track = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build(),
            )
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
        audioTrack = track
        track.play()

        playThread = thread(start = true, isDaemon = true, name = "jarvis-speaker") {
            while (running) {
                try {
                    val chunk = playbackQueue.poll(60, TimeUnit.MILLISECONDS) ?: continue
                    if (running && chunk.isNotEmpty()) {
                        track.write(chunk, 0, chunk.size)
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

        recordThread = thread(start = true, isDaemon = true, name = "jarvis-mic") {
            var recorder: AudioRecord? = null
            try {
                recorder = AudioRecord(
                    MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                    16000,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    minRecBytes * 2,
                )
                if (AcousticEchoCanceler.isAvailable() && recorder.audioSessionId != AudioManager.ERROR) {
                    aec = AcousticEchoCanceler.create(recorder.audioSessionId)?.apply {
                        enabled = true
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
                aec = null
                try {
                    recorder?.stop()
                    recorder?.release()
                } catch (_: Throwable) {
                }
            }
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
            audioTrack?.pause()
            audioTrack?.flush()
            audioTrack?.stop()
            audioTrack?.release()
        } catch (_: Throwable) {
        }
        audioTrack = null
        recordThread = null
        playThread = null
    }
}
