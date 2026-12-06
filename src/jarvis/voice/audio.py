from __future__ import annotations

import asyncio
from typing import Any

from jarvis.observability.metrics import MetricsRegistry
from jarvis.voice.vad import AdaptiveVoiceGate

try:
    import sounddevice as sd
except Exception:
    sd = None

try:
    from faster_whisper import WhisperModel
except Exception:
    WhisperModel = None

try:
    import edge_tts
except Exception:
    edge_tts = None


def probe_audio_devices() -> dict[str, Any]:
    if sd is None:
        return {"available": False, "input_devices": [], "output_devices": [], "reason": "sounddevice no disponible"}
    try:
        devs = sd.query_devices()
        ins = [d["name"] for d in devs if int(d.get("max_input_channels") or 0) > 0]
        outs = [d["name"] for d in devs if int(d.get("max_output_channels") or 0) > 0]
        return {
            "available": bool(ins and outs),
            "input_devices": ins[:8],
            "output_devices": outs[:8],
        }
    except Exception as exc:
        return {"available": False, "input_devices": [], "output_devices": [], "reason": type(exc).__name__}


class FasterWhisperRecognizer:
    """Local STT adapter using installed `faster_whisper` (int8 CPU) with graceful degradation."""

    name = "faster_whisper_local"

    def __init__(self, model_size: str = "tiny", metrics: MetricsRegistry | None = None) -> None:
        self.model_size = model_size
        self._metrics = metrics
        self._model: Any = None

    def is_available(self) -> bool:
        return WhisperModel is not None

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000, language: str = "es") -> str:
        if not self.is_available() or not pcm_bytes:
            return ""
        import numpy as np

        if self._model is None:
            self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _info = self._model.transcribe(arr, language=language, vad_filter=False)
        return " ".join(s.text.strip() for s in segments).strip()


class EdgeTTSSynthesizer:
    """Spanish/English TTS synthesizer using `edge_tts` with safe text fallback if offline."""

    name = "edge_tts"

    def is_available(self) -> bool:
        return edge_tts is not None

    def synthesize(self, text: str, language: str = "es") -> bytes:
        if not self.is_available() or not text.strip():
            return b""
        voice = "es-MX-JorgeNeural" if language.startswith("es") else "en-US-GuyNeural"

        async def _run() -> bytes:
            comm = edge_tts.Communicate(text, voice=voice)
            chunks: list[bytes] = []
            async for item in comm.stream():
                if item.get("type") == "audio":
                    chunks.append(item["data"])
            return b"".join(chunks)

        try:
            return asyncio.run(_run())
        except Exception:
            return b""


class VoiceSubsystem:
    """Coordinates audio device state, configurable listen modes (`continuous`, `wakeword`, `push_to_talk`), mute, and fallback."""

    def __init__(self, *, language: str = "es", save_raw_audio: bool = False, listen_mode: str = "continuous") -> None:
        self.language = language
        self.save_raw_audio = save_raw_audio  # False by default
        self.listen_mode = listen_mode  # continuous | wakeword | push_to_talk
        self.push_to_talk_active = False
        self.gate = AdaptiveVoiceGate(
            base_floor=110.0,
            barge_in_rms=2600.0,
            tail_seconds=0.22,
            barge_in_frames_required=2,
        )
        self.devices = probe_audio_devices()
        self.stt = FasterWhisperRecognizer()
        self.tts = EdgeTTSSynthesizer()

    def set_muted(self, muted: bool) -> None:
        self.gate.muted = muted

    def set_listen_mode(self, mode: str) -> str:
        norm = mode.strip().lower()
        if norm in ("continuous", "wakeword", "push_to_talk"):
            self.listen_mode = norm
        return self.listen_mode

    def status(self) -> dict[str, Any]:
        return {
            "audio_hardware_available": self.devices.get("available", False),
            "listen_mode": self.listen_mode,
            "muted": self.gate.muted,
            "is_speaking": self.gate.is_speaking,
            "stt_installed": self.stt.is_available(),
            "tts_installed": self.tts.is_available(),
            "save_raw_audio": self.save_raw_audio,
            "mode": "voice+text" if self.devices.get("available") else "text_fallback",
        }
