from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any

from jarvis.observability.metrics import MetricsRegistry
from jarvis.voice.speaker_id import OwnerVoiceBiometricProfile
from jarvis.voice.vad import AdaptiveVoiceGate

try:
    import sounddevice as sd
except Exception:
    sd = None

AVAILABLE_LIVE_VOICES: tuple[tuple[str, str, str], ...] = (
    ("Kore", "Kore (Mujer · Clara)", "female"),
    ("Aoede", "Aoede (Mujer · Cálida)", "female"),
    ("Leda", "Leda (Mujer · Juvenil)", "female"),
    ("Sulafat", "Sulafat (Mujer · Suave)", "female"),
    ("Zephyr", "Zephyr (Mujer · Brillante)", "female"),
    ("Despina", "Despina (Mujer · Fluida)", "female"),
    ("Orus", "Orus (Hombre · Firme)", "male"),
    ("Puck", "Puck (Hombre · Dinámico)", "male"),
)

_VOICE_GENDER_MAP: dict[str, str] = {vid.lower(): gender for vid, _lbl, gender in AVAILABLE_LIVE_VOICES}
_VOICE_CANONICAL_MAP: dict[str, str] = {vid.lower(): vid for vid, _lbl, _g in AVAILABLE_LIVE_VOICES}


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
        return importlib.util.find_spec("faster_whisper") is not None

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000, language: str = "es") -> str:
        if not self.is_available() or not pcm_bytes:
            return ""
        import numpy as np
        from faster_whisper import WhisperModel

        if self._model is None:
            self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _info = self._model.transcribe(arr, language=language, vad_filter=False)
        return " ".join(s.text.strip() for s in segments).strip()


class EdgeTTSSynthesizer:
    """Spanish/English TTS synthesizer using `edge_tts` with safe text fallback if offline."""

    name = "edge_tts"

    def is_available(self) -> bool:
        return importlib.util.find_spec("edge_tts") is not None

    def synthesize(self, text: str, language: str = "es", gender: str = "female") -> bytes:
        if not self.is_available() or not text.strip():
            return b""
        import edge_tts

        if language.startswith("es"):
            voice = "es-MX-DaliaNeural" if gender != "male" else "es-MX-JorgeNeural"
        else:
            voice = "en-US-AriaNeural" if gender != "male" else "en-US-GuyNeural"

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

    def __init__(
        self,
        *,
        language: str = "es",
        save_raw_audio: bool = False,
        listen_mode: str = "continuous",
        voice_name: str = "Kore",
        prefs_path: Path | None = None,
        voiceprint_path: Path | None = None,
        mood: str = "natural_expresiva",
    ) -> None:
        self.language = language
        self.save_raw_audio = save_raw_audio  # False by default
        self.listen_mode = listen_mode  # continuous | wakeword | push_to_talk
        self.push_to_talk_active = False
        self.mood = self._normalize_mood(mood)
        self._prefs_path = Path(prefs_path) if prefs_path is not None else None
        self.owner_voiceprint = OwnerVoiceBiometricProfile(prefs_path=voiceprint_path)
        initial_voice = _VOICE_CANONICAL_MAP.get(str(voice_name or "Kore").strip().lower(), "Kore")
        if self._prefs_path is not None and self._prefs_path.exists():
            try:
                saved = json.loads(self._prefs_path.read_text(encoding="utf-8"))
                saved_v = str((saved or {}).get("voice_name") or "").strip().lower()
                if saved_v in _VOICE_CANONICAL_MAP:
                    initial_voice = _VOICE_CANONICAL_MAP[saved_v]
            except Exception:
                pass
        self.voice_name = initial_voice
        self.gate = AdaptiveVoiceGate(
            base_floor=65.0,
            min_speech_rms=90.0,
            barge_in_rms=780.0,
            tail_seconds=0.20,
            barge_in_frames_required=2,
            hangover_seconds=0.30,
        )
        self.devices = probe_audio_devices()
        self.stt = FasterWhisperRecognizer()
        self.tts = EdgeTTSSynthesizer()

    @property
    def voice_gender(self) -> str:
        return _VOICE_GENDER_MAP.get(self.voice_name.lower(), "female")

    def set_voice_name(self, name_or_hint: str) -> str:
        raw = (name_or_hint or "").strip().lower()
        chosen = _VOICE_CANONICAL_MAP.get(raw)
        if chosen is None:
            if any(h in raw for h in ("calida", "cálida", "aoede")):
                chosen = "Aoede"
            elif any(h in raw for h in ("juvenil", "leda")):
                chosen = "Leda"
            elif any(h in raw for h in ("suave", "sulafat")):
                chosen = "Sulafat"
            elif any(h in raw for h in ("brillante", "zephyr")):
                chosen = "Zephyr"
            elif any(h in raw for h in ("fluida", "despina")):
                chosen = "Despina"
            elif any(h in raw for h in ("dinamico", "dinámico", "puck")):
                chosen = "Puck"
            elif any(h in raw for h in ("hombre", "masculin", "varon", "varón", "orus")):
                chosen = "Orus"
            elif any(h in raw for h in ("mujer", "femenin", "chica", "dama", "kore")):
                chosen = "Kore"
        if chosen:
            self.voice_name = chosen
            if self._prefs_path is not None:
                try:
                    self._prefs_path.parent.mkdir(parents=True, exist_ok=True)
                    self._prefs_path.write_text(json.dumps({"voice_name": self.voice_name}), encoding="utf-8")
                except Exception:
                    pass
        return self.voice_name

    @staticmethod
    def _normalize_mood(mood: str) -> str:
        raw = (mood or "natural_expresiva").strip().lower()
        if any(w in raw for w in ("feliz", "alegre", "entusias", "content")):
            return "alegre"
        if any(w in raw for w in ("risa", "reir", "reír", "divert", "chiste", "broma", "gracios")):
            return "divertida"
        if any(w in raw for w in ("trist", "melancol", "llor", "dolor", "pena")):
            return "triste"
        if any(w in raw for w in ("cariñ", "carin", "dulc", "tiern", "afect")):
            return "cariñosa"
        if any(w in raw for w in ("empat", "comprens", "consol")):
            return "empatica"
        if any(w in raw for w in ("seri", "formal", "firme")):
            return "seria"
        return "natural_expresiva"

    def set_mood(self, mood: str) -> str:
        self.mood = self._normalize_mood(mood)
        return self.mood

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
            "voice_name": self.voice_name,
            "voice_gender": self.voice_gender,
            "mood": self.mood,
            "owner_voiceprint": self.owner_voiceprint.status(),
            "muted": self.gate.muted,
            "is_speaking": self.gate.is_speaking,
            "stt_installed": self.stt.is_available(),
            "tts_installed": self.tts.is_available(),
            "save_raw_audio": self.save_raw_audio,
            "mode": "voice+text" if self.devices.get("available") else "text_fallback",
        }
