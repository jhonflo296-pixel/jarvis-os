from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from jarvis.observability.metrics import MetricsRegistry
from jarvis.voice.speech_engine import (
    ActiveCommandLedger,
    AsyncRuntimeProfiler,
    ConversationDeduplicator,
    PronunciationDictionary,
    SemanticTurnDetector,
    SpanishTurnComprehensionEngine,
    SpokenContextTracker,
    VoiceCognitiveState,
    VoiceLatencyTelemetry,
    VoiceOutputCoordinator,
)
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

AVAILABLE_FALLBACK_VOICES: tuple[tuple[str, str, str], ...] = (
    ("Microsoft Sabina Desktop", "Microsoft Sabina Desktop (Mujer · Español MX)", "female"),
    ("es-MX-DaliaNeural", "Dalia Neural (Mujer · Español MX)", "female"),
    ("es-ES-ElviraNeural", "Elvira Neural (Mujer · Español ES)", "female"),
    ("Microsoft Helena Desktop", "Microsoft Helena Desktop (Mujer · Español ES)", "female"),
    ("Microsoft Zira Desktop", "Microsoft Zira Desktop (Mujer · EN)", "female"),
    ("es-MX-JorgeNeural", "Jorge Neural (Hombre · Español MX)", "male"),
    ("Microsoft David Desktop", "Microsoft David Desktop (Hombre · EN)", "male"),
)

_CACHED_SAPI_VOICES: list[dict[str, str]] | None = None


def probe_installed_sapi_voices(*, force: bool = False) -> list[dict[str, str]]:
    """Probes installed Windows SAPI voices once per process (fast cached default when offscreen)."""
    global _CACHED_SAPI_VOICES
    if _CACHED_SAPI_VOICES is not None and not force:
        return list(_CACHED_SAPI_VOICES)
    default_list = [
        {"name": "Microsoft Sabina Desktop", "gender": "female", "culture": "es-MX"},
        {"name": "Microsoft Zira Desktop", "gender": "female", "culture": "en-US"},
        {"name": "Microsoft David Desktop", "gender": "male", "culture": "en-US"},
    ]
    if os.name != "nt" or (os.environ.get("QT_QPA_PLATFORM") == "offscreen" and not force):
        _CACHED_SAPI_VOICES = default_list
        return list(default_list)
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { "
        "$v = $_.VoiceInfo; [PSCustomObject]@{ name=$v.Name; gender=$v.Gender.ToString().ToLower(); culture=$v.Culture.Name } "
        "} | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=0x08000000,
        )
        raw = json.loads((proc.stdout or "").strip() or "[]")
        items = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        parsed = [
            {
                "name": str(it.get("name") or "").strip(),
                "gender": str(it.get("gender") or "female").strip().lower(),
                "culture": str(it.get("culture") or "").strip(),
            }
            for it in items
            if str(it.get("name") or "").strip()
        ]
        _CACHED_SAPI_VOICES = parsed or default_list
    except Exception:
        _CACHED_SAPI_VOICES = default_list
    return list(_CACHED_SAPI_VOICES)


def probe_audio_devices() -> dict[str, Any]:
    if sd is None:
        return {"available": False, "input_devices": [], "output_devices": [], "reason": "sounddevice no disponible"}
    try:
        devs = sd.query_devices()
        if devs is None:
            return {"available": False, "input_devices": [], "output_devices": [], "reason": "sin dispositivos"}
        ins: list[str] = []
        outs: list[str] = []
        for d in devs:
            if not isinstance(d, dict):
                continue
            name = str(d.get("name") or "").strip()
            if not name:
                continue
            if int(d.get("max_input_channels") or 0) > 0:
                ins.append(name)
            if int(d.get("max_output_channels") or 0) > 0:
                outs.append(name)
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
        if not self.is_available() or not pcm_bytes or int(sample_rate or 0) <= 0:
            return ""
        usable = (len(pcm_bytes) // 2) * 2
        if usable <= 0:
            return ""
        try:
            import numpy as np
            from faster_whisper import WhisperModel

            if self._model is None:
                self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
            arr = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
            segments, _info = self._model.transcribe(arr, language=language, vad_filter=False)
            return " ".join(str(s.text or "").strip() for s in segments).strip()
        except Exception:
            return ""


class EdgeTTSSynthesizer:
    """Spanish/English TTS synthesizer using `edge_tts` with safe text fallback if offline."""

    name = "edge_tts"

    def is_available(self) -> bool:
        return importlib.util.find_spec("edge_tts") is not None

    def synthesize(
        self,
        text: str,
        language: str = "es",
        gender: str = "female",
        rate: str = "+0%",
        pitch: str = "+0Hz",
        voice_override: str = "",
    ) -> bytes:
        clean_text = str(text or "").strip()
        if not self.is_available() or not clean_text:
            return b""

        async def _run() -> bytes:
            chunks: list[bytes] = []
            async for chunk in self.stream_synthesize(
                clean_text,
                language=language,
                gender=gender,
                rate=rate,
                pitch=pitch,
                voice_override=voice_override,
            ):
                chunks.append(chunk)
            return b"".join(chunks)

        try:
            return asyncio.run(_run())
        except Exception:
            return b""

    async def stream_synthesize(
        self,
        text: str,
        language: str = "es",
        gender: str = "female",
        rate: str = "+0%",
        pitch: str = "+0Hz",
        voice_override: str = "",
    ) -> AsyncIterator[bytes]:
        clean_text = str(text or "").strip()
        if not self.is_available() or not clean_text:
            return
        import edge_tts

        override = str(voice_override or "").strip()
        lang = str(language or "es").strip().lower()
        if "neural" in override.lower():
            voice = override
        elif lang.startswith("es"):
            voice = "es-MX-DaliaNeural" if gender != "male" else "es-MX-JorgeNeural"
        else:
            voice = "en-US-AriaNeural" if gender != "male" else "en-US-GuyNeural"

        comm = edge_tts.Communicate(clean_text, voice=voice, rate=rate, pitch=pitch)
        async for item in comm.stream():
            if isinstance(item, dict) and item.get("type") == "audio" and item.get("data"):
                yield bytes(item["data"])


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
        pronunciation_path: Path | None = None,
        speech_rate: str = "+0%",
        speech_pitch: str = "+0Hz",
        turn_sensitivity: str = "high",
        mood: str = "natural_expresiva",
        fallback_voice_name: str = "Microsoft Sabina Desktop",
        call_audio_mode: str = "auto",
        skydive_silent_mode: bool = False,
        skydive_action_mode: str = "act",
        skydive_speed: str = "turbo",
        skydive_minimal_icon: bool = True,
        skydive_guide_color: str = "#38bdf8",
        skydive_bar_theme: str = "light",
        skydive_hotkey: str = "ctrl+space",
        skydive_custom_instructions: str = "",
    ) -> None:
        self.language = language
        self.save_raw_audio = save_raw_audio  # False by default
        self.listen_mode = listen_mode  # continuous | wakeword | push_to_talk
        self.push_to_talk_active = False
        self.call_audio_mode = self._normalize_call_audio_mode(call_audio_mode)  # auto | on | off
        self.skydive_silent_mode: bool = bool(skydive_silent_mode)
        self.skydive_action_mode: str = self._normalize_skydive_action_mode(skydive_action_mode)
        self.skydive_speed: str = self._normalize_skydive_speed(skydive_speed)
        self.skydive_minimal_icon: bool = bool(skydive_minimal_icon)
        self.skydive_guide_color: str = self._normalize_skydive_guide_color(skydive_guide_color)
        self.skydive_bar_theme: str = self._normalize_skydive_bar_theme(skydive_bar_theme)
        self.skydive_hotkey: str = self._normalize_skydive_hotkey(skydive_hotkey)
        self.skydive_custom_instructions: str = self._normalize_skydive_custom_instructions(skydive_custom_instructions)
        self.mood = self._normalize_mood(mood)
        self._prefs_path = Path(prefs_path) if prefs_path is not None else None
        self.pronunciation = PronunciationDictionary(prefs_path=pronunciation_path)
        self.speech_rate = str(speech_rate or "+0%")
        self.speech_pitch = str(speech_pitch or "+0Hz")
        initial_voice = _VOICE_CANONICAL_MAP.get(str(voice_name or "Kore").strip().lower(), "Kore")
        initial_fallback = str(fallback_voice_name or "Microsoft Sabina Desktop").strip() or "Microsoft Sabina Desktop"
        loaded_sens = str(turn_sensitivity or "high")
        if self._prefs_path is not None and self._prefs_path.exists():
            try:
                saved = json.loads(self._prefs_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    saved_v = str(saved.get("voice_name") or "").strip().lower()
                    if saved_v in _VOICE_CANONICAL_MAP:
                        initial_voice = _VOICE_CANONICAL_MAP[saved_v]
                    if saved.get("fallback_voice_name"):
                        initial_fallback = str(saved["fallback_voice_name"]).strip()
                    if saved.get("speech_rate"):
                        self.speech_rate = str(saved["speech_rate"])
                    if saved.get("speech_pitch"):
                        self.speech_pitch = str(saved["speech_pitch"])
                    if saved.get("turn_sensitivity"):
                        loaded_sens = str(saved["turn_sensitivity"])
                    if saved.get("call_audio_mode"):
                        self.call_audio_mode = self._normalize_call_audio_mode(str(saved["call_audio_mode"]))
                    if isinstance(saved.get("skydive_silent_mode"), bool):
                        self.skydive_silent_mode = bool(saved["skydive_silent_mode"])
                    if saved.get("skydive_action_mode"):
                        self.skydive_action_mode = self._normalize_skydive_action_mode(
                            str(saved["skydive_action_mode"])
                        )
                    if saved.get("skydive_speed"):
                        self.skydive_speed = self._normalize_skydive_speed(str(saved["skydive_speed"]))
                    if isinstance(saved.get("skydive_minimal_icon"), bool):
                        self.skydive_minimal_icon = bool(saved["skydive_minimal_icon"])
                    if saved.get("skydive_guide_color"):
                        self.skydive_guide_color = self._normalize_skydive_guide_color(
                            str(saved["skydive_guide_color"])
                        )
                    if saved.get("skydive_bar_theme"):
                        self.skydive_bar_theme = self._normalize_skydive_bar_theme(
                            str(saved["skydive_bar_theme"])
                        )
                    if saved.get("skydive_hotkey"):
                        self.skydive_hotkey = self._normalize_skydive_hotkey(
                            str(saved["skydive_hotkey"])
                        )
                    if isinstance(saved.get("skydive_custom_instructions"), str):
                        self.skydive_custom_instructions = self._normalize_skydive_custom_instructions(
                            saved["skydive_custom_instructions"]
                        )
            except Exception:
                pass
        self.voice_name = initial_voice
        self.fallback_voice_name = initial_fallback
        self.turn_detector = SemanticTurnDetector(sensitivity=loaded_sens)
        self.spoken_context = SpokenContextTracker()
        self.deduplicator = ConversationDeduplicator()
        self.latency_telemetry = VoiceLatencyTelemetry()
        self.async_profiler = AsyncRuntimeProfiler(latency_telemetry=self.latency_telemetry)
        self.cognitive_state = VoiceCognitiveState()
        self.output_coordinator = VoiceOutputCoordinator(
            primary_voice_name=self.voice_name,
            fallback_voice_name=self.fallback_voice_name,
        )
        self.comprehension = SpanishTurnComprehensionEngine()
        self.command_ledger = ActiveCommandLedger()
        self.gate = AdaptiveVoiceGate(
            base_floor=34.0,
            min_speech_rms=42.0,
            barge_in_rms=360.0,
            tail_seconds=0.18,
            barge_in_frames_required=2,
            hangover_seconds=0.30,
            echo_coupling=0.07,
            max_echo_barge_in_rms=560.0,
        )
        self.devices = probe_audio_devices()
        self.stt = FasterWhisperRecognizer()
        self.tts = EdgeTTSSynthesizer()

    @property
    def voice_gender(self) -> str:
        return _VOICE_GENDER_MAP.get(self.voice_name.lower(), "female")

    def _save_voice_prefs(self) -> None:
        if self._prefs_path is not None:
            try:
                from jarvis.voice.speech_engine import _atomic_write_json

                _atomic_write_json(
                    self._prefs_path,
                    {
                        "voice_name": self.voice_name,
                        "fallback_voice_name": self.fallback_voice_name,
                        "speech_rate": self.speech_rate,
                        "speech_pitch": self.speech_pitch,
                        "turn_sensitivity": self.turn_detector.sensitivity,
                        "call_audio_mode": self.call_audio_mode,
                        "skydive_silent_mode": self.skydive_silent_mode,
                        "skydive_action_mode": self.skydive_action_mode,
                        "skydive_speed": self.skydive_speed,
                        "skydive_minimal_icon": self.skydive_minimal_icon,
                        "skydive_guide_color": self.skydive_guide_color,
                        "skydive_bar_theme": self.skydive_bar_theme,
                        "skydive_hotkey": self.skydive_hotkey,
                        "skydive_custom_instructions": self.skydive_custom_instructions,
                    },
                )
            except Exception:
                pass

    def refresh_audio_devices(self) -> dict[str, Any]:
        """Re-probes available audio input/output devices cleanly after hotplug changes."""
        self.devices = probe_audio_devices()
        return dict(self.devices)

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
            self.output_coordinator.configure_voices(primary_voice_name=chosen)
            self._save_voice_prefs()
        return self.voice_name

    def set_fallback_voice(self, voice_name_or_hint: str) -> str:
        raw = (voice_name_or_hint or "").strip()
        if not raw:
            return self.fallback_voice_name
        low = raw.lower()
        chosen = ""
        for vid, _lbl, _g in AVAILABLE_FALLBACK_VOICES:
            if vid.lower() == low or low in vid.lower():
                chosen = vid
                break
        if not chosen:
            if any(w in low for w in ("sabina", "mujer", "femenin", "español")):
                chosen = "Microsoft Sabina Desktop"
            elif "dalia" in low:
                chosen = "es-MX-DaliaNeural"
            elif "elvira" in low:
                chosen = "es-ES-ElviraNeural"
            elif "jorge" in low:
                chosen = "es-MX-JorgeNeural"
            elif any(w in low for w in ("david", "hombre", "masculin")):
                chosen = "Microsoft David Desktop"
            else:
                chosen = raw[:80]
        self.fallback_voice_name = chosen
        self.output_coordinator.configure_voices(fallback_voice_name=chosen)
        self._save_voice_prefs()
        return self.fallback_voice_name

    def set_prosody(self, rate: str | None = None, pitch: str | None = None) -> dict[str, str]:
        if rate is not None and str(rate).strip():
            self.speech_rate = str(rate).strip()
        if pitch is not None and str(pitch).strip():
            self.speech_pitch = str(pitch).strip()
        self._save_voice_prefs()
        return {"speech_rate": self.speech_rate, "speech_pitch": self.speech_pitch}

    def set_turn_sensitivity(self, sensitivity: str) -> str:
        chosen = self.turn_detector.set_sensitivity(sensitivity)
        self._save_voice_prefs()
        return chosen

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

    @staticmethod
    def _normalize_skydive_action_mode(mode: str) -> str:
        raw = (mode or "act").strip().lower()
        if raw in ("guide", "guia", "guía", "show", "mostrar"):
            return "guide"
        return "act"

    @staticmethod
    def _normalize_skydive_speed(speed: str) -> str:
        raw = (speed or "turbo").strip().lower()
        if raw in ("fast", "rapido", "rápido"):
            return "fast"
        if raw in ("normal", "default", "estandar", "estándar"):
            return "normal"
        return "turbo"

    def set_skydive_action_mode(
        self,
        mode: str,
        *,
        event_bus: Any = None,
    ) -> str:
        chosen = self._normalize_skydive_action_mode(mode)
        self.skydive_action_mode = chosen
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {
                    "action": "mode",
                    "mode": chosen,
                    "status": "Guía" if chosen == "guide" else "Escuchando",
                },
            )
        return self.skydive_action_mode

    def set_skydive_speed(
        self,
        speed: str,
        *,
        event_bus: Any = None,
    ) -> str:
        chosen = self._normalize_skydive_speed(speed)
        self.skydive_speed = chosen
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {
                    "action": "speed",
                    "speed": chosen,
                },
            )
        return self.skydive_speed

    def set_skydive_minimal_icon(
        self,
        enabled: bool,
        *,
        event_bus: Any = None,
    ) -> bool:
        """Persists Skydive collapsed minimal-icon dock preference and notifies the floating HUD."""
        target = bool(enabled)
        self.skydive_minimal_icon = target
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {
                    "action": "dock_mode",
                    "minimal": target,
                },
            )
        return self.skydive_minimal_icon

    @staticmethod
    def _normalize_skydive_guide_color(raw: str) -> str:
        text = str(raw or "").strip().lower()
        palette = {
            "cian": "#38bdf8",
            "cyan": "#38bdf8",
            "verde": "#22c55e",
            "green": "#22c55e",
            "violeta": "#a855f7",
            "morado": "#a855f7",
            "purple": "#a855f7",
            "amarillo": "#facc15",
            "yellow": "#facc15",
            "rojo": "#f43f5e",
            "red": "#f43f5e",
            "blanco": "#f8fafc",
            "white": "#f8fafc",
            "naranja": "#fb923c",
            "orange": "#fb923c",
        }
        if text in palette:
            return palette[text]
        if len(text) in (4, 7, 9) and text.startswith("#") and all(c in "0123456789abcdef" for c in text[1:]):
            return text
        return "#38bdf8"

    @staticmethod
    def _normalize_skydive_bar_theme(raw: str) -> str:
        return "dark" if str(raw or "").strip().lower() in ("dark", "oscuro") else "light"

    @staticmethod
    def _normalize_skydive_hotkey(raw: str) -> str:
        cleaned = "+".join(p.strip().lower() for p in str(raw or "").split("+") if p.strip())
        if cleaned in ("ctrl+space", "alt+space", "ctrl+shift+space"):
            return cleaned
        return "ctrl+space"

    @staticmethod
    def _normalize_skydive_custom_instructions(raw: str) -> str:
        return str(raw or "").strip()[:600]

    def set_skydive_hotkey(self, combo: str, *, event_bus: Any = None) -> str:
        """Persists Skydive global summon hotkey combo and notifies the floating HUD."""
        self.skydive_hotkey = self._normalize_skydive_hotkey(combo)
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {"action": "hotkey", "hotkey": self.skydive_hotkey, "combo": self.skydive_hotkey},
            )
        return self.skydive_hotkey

    def set_skydive_custom_instructions(self, text: str, *, event_bus: Any = None) -> str:
        """Persists custom user Skydive instructions (max 600 chars) into voice_preferences.json."""
        self.skydive_custom_instructions = self._normalize_skydive_custom_instructions(text)
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {"action": "custom_instructions", "text": self.skydive_custom_instructions},
            )
        return self.skydive_custom_instructions

    def set_skydive_guide_color(self, color: str, *, event_bus: Any = None) -> str:
        """Persists Skydive overlay accent color and notifies active UI."""
        self.skydive_guide_color = self._normalize_skydive_guide_color(color)
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {"action": "guide_color", "color": self.skydive_guide_color},
            )
        return self.skydive_guide_color

    def set_skydive_bar_theme(self, theme: str, *, event_bus: Any = None) -> str:
        """Persists Skydive HUD bar contrast theme ('light' or 'dark') and notifies active UI."""
        self.skydive_bar_theme = self._normalize_skydive_bar_theme(theme)
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_bar",
                {"action": "theme", "theme": self.skydive_bar_theme},
            )
        return self.skydive_bar_theme

    def set_skydive_silent_mode(
        self,
        enabled: bool,
        *,
        event_bus: Any = None,
        source: str = "manual",
    ) -> bool:
        """Toggles listen-only Skydive mode (zero voice output, live written text on screen)."""
        target = bool(enabled)
        self.skydive_silent_mode = target
        if target:
            self.gate.is_speaking = False
            self.cognitive_state.update(speaking=False)
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish(
                "agent.skydive_mode",
                {"enabled": target, "source": str(source or "manual")},
            )
            if target:
                event_bus.publish(
                    "agent.skydive_bar",
                    {
                        "action": "show",
                        "status": "Escuchando",
                        "text": "",
                    },
                )
            else:
                event_bus.publish("agent.skydive_bar", {"action": "hide"})
        return self.skydive_silent_mode

    def set_muted(self, muted: bool) -> None:
        self.gate.muted = bool(muted)

    def set_mic_muted(self, muted: bool) -> bool:
        """Independently mutes/unmutes microphone capture without altering speaker playback."""
        self.gate.mic_muted = bool(muted)
        return self.gate.mic_muted

    def set_speaker_muted(self, muted: bool) -> bool:
        """Independently mutes/unmutes loudspeaker TTS output without altering microphone capture."""
        target = bool(muted)
        self.gate.speaker_muted = target
        if target:
            self.gate.is_speaking = False
            self.gate.last_tts_ts = 0.0
            self.gate.output_level = 0.0
            self.cognitive_state.update(speaking=False)
        return self.gate.speaker_muted

    def set_listen_mode(self, mode: str) -> str:
        norm = str(mode or "").strip().lower()
        if norm in ("continuous", "wakeword", "push_to_talk"):
            self.listen_mode = norm
        return self.listen_mode

    @staticmethod
    def _normalize_call_audio_mode(mode: str) -> str:
        raw = (mode or "auto").strip().lower()
        if raw in ("on", "always", "siempre", "true", "activo", "activar"):
            return "on"
        if raw in ("off", "false", "desactivar", "inactivo", "apagado"):
            return "off"
        return "auto"

    def set_call_audio_mode(self, mode: str) -> str:
        self.call_audio_mode = self._normalize_call_audio_mode(mode)
        self._save_voice_prefs()
        return self.call_audio_mode

    def status(self) -> dict[str, Any]:
        out_snap = self.output_coordinator.snapshot()
        return {
            "audio_hardware_available": self.devices.get("available", False),
            "listen_mode": self.listen_mode,
            "call_audio_mode": self.call_audio_mode,
            "voice_name": self.voice_name,
            "voice_gender": self.voice_gender,
            "fallback_voice_name": self.fallback_voice_name,
            "active_voice_source": out_snap["active_source"],
            "active_voice_name": out_snap["active_voice_name"],
            "active_voice_label": out_snap["active_voice_label"],
            "output_coordinator": out_snap,
            "speech_rate": self.speech_rate,
            "speech_pitch": self.speech_pitch,
            "turn_sensitivity": self.turn_detector.sensitivity,
            "mood": self.mood,
            "pronunciation_count": len(self.pronunciation.list_entries()),
            "cognitive_state": self.cognitive_state.snapshot(),
            "spoken_context": self.spoken_context.snapshot(),
            "latency_telemetry": self.latency_telemetry.summary(),
            "async_performance": self.async_profiler.snapshot(),
            "vad_telemetry": self.gate.telemetry(),
            "muted": self.gate.muted,
            "mic_muted": self.gate.mic_muted,
            "speaker_muted": self.gate.speaker_muted,
            "is_speaking": self.gate.is_speaking,
            "stt_installed": self.stt.is_available(),
            "tts_installed": self.tts.is_available(),
            "save_raw_audio": self.save_raw_audio,
            "skydive_silent_mode": self.skydive_silent_mode,
            "skydive_action_mode": self.skydive_action_mode,
            "skydive_speed": self.skydive_speed,
            "skydive_minimal_icon": self.skydive_minimal_icon,
            "skydive_guide_color": self.skydive_guide_color,
            "skydive_bar_theme": self.skydive_bar_theme,
            "skydive_hotkey": self.skydive_hotkey,
            "skydive_custom_instructions": self.skydive_custom_instructions,
            "mode": (
                "skydive_silent"
                if self.skydive_silent_mode
                else ("voice+text" if self.devices.get("available") else "text_fallback")
            ),
        }
