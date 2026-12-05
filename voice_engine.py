import asyncio
import ctypes
import math
import os
import re
import struct
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import edge_tts

VOICE_NAME = os.environ.get("JARVIS_VOICE", "es-ES-AlvaroNeural")
TMP_AUDIO_DIR = Path(tempfile.gettempdir()) / "jarvis_os_audio"
TMP_AUDIO_DIR.mkdir(parents=True, exist_ok=True)


def clean_text_for_speech(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"```[\s\S]*?```", " He preparado el código correspondiente. ", text)
    cleaned = re.sub(r"\{[\s\S]*?\}", "", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    for token in ("**", "__", "`", "###", "##", "#"):
        cleaned = cleaned.replace(token, "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:750]


class NativeWindowsVoice:
    """Ultra-low-latency single-channel Windows MCI speaker with simulated speech envelope."""

    def __init__(
        self,
        on_state_change: Optional[Callable[[str], None]] = None,
        on_level: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.is_speaking = False
        self.cooldown_until = 0.0
        self._lock = threading.Lock()
        self._counter = 0
        self.on_state_change = on_state_change
        self.on_level = on_level
        self.muted = False

    def stop(self) -> None:
        try:
            ctypes.windll.winmm.mciSendStringW("stop jarvis_voice", None, 0, 0)
            ctypes.windll.winmm.mciSendStringW("close jarvis_voice", None, 0, 0)
        except Exception:
            pass
        self.is_speaking = False
        self.cooldown_until = time.time() + 0.32
        if self.on_level:
            self.on_level(0.0)

    def speak(self, text: str) -> None:
        if self.muted:
            return
        spoken = clean_text_for_speech(text)
        if not spoken:
            return

        with self._lock:
            self.stop()
            self.is_speaking = True
            if self.on_state_change:
                self.on_state_change("HABLANDO")
            try:
                self._counter = (self._counter + 1) % 6
                mp3_path = TMP_AUDIO_DIR / f"fast_utt_{self._counter}.mp3"
                asyncio.run(self._save_edge_mp3(spoken, mp3_path))
                if mp3_path.exists() and mp3_path.stat().st_size > 200:
                    self._play_mp3_with_envelope(mp3_path)
            except Exception:
                pass
            finally:
                self.is_speaking = False
                self.cooldown_until = time.time() + 0.35
                if self.on_level:
                    self.on_level(0.0)
                if self.on_state_change:
                    self.on_state_change("ESCUCHANDO")

    async def _save_edge_mp3(self, text: str, out_path: Path) -> None:
        comm = edge_tts.Communicate(text, VOICE_NAME, rate="+9%", pitch="-3Hz")
        await comm.save(str(out_path))

    def _play_mp3_with_envelope(self, mp3_path: Path) -> None:
        mci = ctypes.windll.winmm.mciSendStringW
        mci("close jarvis_voice", None, 0, 0)
        if mci(f'open "{mp3_path}" type mpegvideo alias jarvis_voice', None, 0, 0) != 0:
            return
        mci("play jarvis_voice", None, 0, 0)
        buf = ctypes.create_unicode_buffer(64)
        t0 = time.time()
        while self.is_speaking:
            mci("status jarvis_voice mode", buf, 64, 0)
            mode = buf.value.strip().lower()
            if mode != "playing":
                break
            if self.on_level:
                # Smooth lively vocal wave animation while JARVIS speaks
                el = time.time() - t0
                lvl = 0.45 + 0.35 * abs(math.sin(el * 11.5)) + 0.18 * abs(math.cos(el * 19.0))
                self.on_level(min(1.0, lvl))
            time.sleep(0.045)
        mci("close jarvis_voice", None, 0, 0)


class DirectMicListener:
    """Fast 450ms endpointing VAD listener with real-time RMS level streaming."""

    def __init__(
        self,
        speaker: NativeWindowsVoice,
        on_utterance: Callable[[str], None],
        on_state_change: Optional[Callable[[str], None]] = None,
        on_level: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.speaker = speaker
        self.on_utterance = on_utterance
        self.on_state_change = on_state_change
        self.on_level = on_level
        self.enabled = True
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    @staticmethod
    def _rms_int16(raw_bytes: bytes) -> float:
        count = len(raw_bytes) // 2
        if count == 0:
            return 0.0
        shorts = struct.unpack(f"<{count}h", raw_bytes[: count * 2])
        return math.sqrt(sum(s * s for s in shorts) / count)

    def _transcribe_pcm(self, pcm_bytes: bytes, sample_rate: int = 16000) -> str:
        try:
            import speech_recognition as sr

            recognizer = sr.Recognizer()
            audio_data = sr.AudioData(pcm_bytes, sample_rate, 2)
            text = recognizer.recognize_google(audio_data, language="es-ES")
            return (text or "").strip()
        except Exception:
            return ""

    def _loop(self) -> None:
        try:
            import sounddevice as sd
        except Exception:
            return

        sample_rate = 16000
        block_duration = 0.08  # 80 ms ultra-responsive blocks
        block_samples = int(sample_rate * block_duration)

        noise_floor = 170.0
        recording = False
        frames: list[bytes] = []
        silence_blocks = 0
        pre_roll: list[bytes] = []

        try:
            with sd.RawInputStream(
                samplerate=sample_rate,
                blocksize=block_samples,
                dtype="int16",
                channels=1,
            ) as stream:
                while self._running:
                    data, _ = stream.read(block_samples)
                    raw = bytes(data)

                    if not self.enabled or self.speaker.is_speaking or time.time() < self.speaker.cooldown_until:
                        recording = False
                        frames.clear()
                        silence_blocks = 0
                        pre_roll.clear()
                        continue

                    rms = self._rms_int16(raw)
                    threshold = max(300.0, noise_floor * 2.3)

                    if not recording:
                        noise_floor = noise_floor * 0.95 + min(rms, 550.0) * 0.05
                        pre_roll.append(raw)
                        if len(pre_roll) > 4:
                            pre_roll.pop(0)

                        if self.on_level:
                            self.on_level(0.0)

                        if rms > threshold:
                            recording = True
                            frames = list(pre_roll) + [raw]
                            silence_blocks = 0
                            if self.on_state_change:
                                self.on_state_change("TE ESCUCHO...")
                            if self.on_level:
                                self.on_level(min(1.0, rms / 2200.0))
                    else:
                        frames.append(raw)
                        if self.on_level:
                            self.on_level(min(1.0, max(0.18, rms / 2000.0)))

                        if rms < threshold * 0.78:
                            silence_blocks += 1
                        else:
                            silence_blocks = 0

                        # Fast 480ms silence cutoff (6 * 80ms) so response starts almost immediately!
                        if silence_blocks >= 6 or len(frames) >= 175:
                            pcm = b"".join(frames)
                            recording = False
                            frames.clear()
                            silence_blocks = 0
                            pre_roll.clear()
                            if self.on_level:
                                self.on_level(0.0)

                            if len(pcm) >= int(sample_rate * 2 * 0.32):
                                if self.on_state_change:
                                    self.on_state_change("RESPONDIENDO...")
                                transcript = self._transcribe_pcm(pcm, sample_rate)
                                if len(transcript) >= 2:
                                    self.on_utterance(transcript)
                                elif self.on_state_change:
                                    self.on_state_change("ESCUCHANDO")
                            else:
                                if self.on_state_change:
                                    self.on_state_change("ESCUCHANDO")
        except Exception:
            pass
