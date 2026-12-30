from __future__ import annotations

import asyncio
import atexit
import base64
import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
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
from jarvis.voice.stt_worker import _recommended_cpu_threads, resolve_best_cached_whisper_model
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
    """Cached offline recognizer in an isolated, bounded helper process.

    The native inference library can deadlock in a Qt GUI process. Audio is
    passed directly over a private local pipe; never written to disk or uploaded.
    """

    name = "faster_whisper_local"

    def __init__(self, model_size: str | None = None, metrics: MetricsRegistry | None = None) -> None:
        self.model_size = resolve_best_cached_whisper_model(preferred=model_size)
        self._metrics = metrics
        self._model_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._messages: queue.Queue = queue.Queue()
        self._sequence = 0
        atexit.register(self.close)

    def is_available(self) -> bool:
        return importlib.util.find_spec("faster_whisper") is not None

    @staticmethod
    def _reader(proc, messages):
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    obj=json.loads(line)
                    if isinstance(obj,dict):
                        messages.put_nowait(obj)
                except (ValueError,queue.Full):
                    continue
        finally:
            try:
                messages.put_nowait({"eof":True})
            except queue.Full:
                pass

    def _close_locked(self):
        proc,self._proc=self._proc,None
        if proc is None:
            return
        # Terminate a stalled private helper before closing the pipe: its writer
        # might be blocked because the child is no longer consuming input.
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=0.6)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=0.6)
            except (OSError, subprocess.TimeoutExpired):
                pass
        for stream in (proc.stdin, proc.stdout):
            if stream is not None and proc.poll() is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def close(self):
        if self._model_lock.acquire(timeout=3.0):
            try:
                self._close_locked()
            finally:
                self._model_lock.release()

    def _start_locked(self):
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._close_locked()
        env=os.environ.copy()
        env.update(
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            OMP_NUM_THREADS=str(_recommended_cpu_threads()),
            PYTHONIOENCODING="utf-8",
        )
        try:
            self._proc=subprocess.Popen(
                [sys.executable,"-u","-B",str(Path(__file__).with_name("stt_worker.py")),str(self.model_size)],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                encoding="utf-8",errors="replace",bufsize=1,env=env,
                creationflags=0x08000000 if os.name=="nt" else 0,
            )
            self._messages=queue.Queue(maxsize=8)
            threading.Thread(target=self._reader,args=(self._proc,self._messages),daemon=True).start()
            if self._messages.get(timeout=10.0).get("ready") is True:
                return True
        except (OSError,queue.Empty):
            pass
        self._close_locked()
        return False

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int=16000, language: str="es") -> str:
        if not isinstance(sample_rate, int) or not 8000 <= sample_rate <= 48000:
            return ""
        if not isinstance(pcm_bytes, bytes) or not pcm_bytes or not self.is_available():
            return ""
        usable=(len(pcm_bytes)//2)*2
        if usable<=0 or usable>sample_rate*2*60 or language not in {"es","en","pt","auto"}:
            return ""
        if not self._model_lock.acquire(timeout=2.0):
            return ""
        try:
            if not self._start_locked():
                return ""
            proc=self._proc
            assert proc is not None and proc.stdin is not None
            self._sequence+=1
            req={"id":self._sequence,"sample_rate":int(sample_rate),"language":language,
                 "pcm":base64.b64encode(pcm_bytes[:usable]).decode("ascii")}
            messages = self._messages

            def send_request():
                try:
                    proc.stdin.write(json.dumps(req)+"\n")
                    proc.stdin.flush()
                except (OSError, ValueError):
                    try:
                        messages.put_nowait({"error": "local_pipe_failed"})
                    except queue.Full:
                        pass

            threading.Thread(target=send_request, daemon=True).start()
            seconds=usable/(2*sample_rate)
            reply=messages.get(timeout=max(12.0,min(45.0,seconds*2.0+5.0)))
            if reply.get("id")!=self._sequence or reply.get("error") or not isinstance(reply.get("text"),str):
                self._close_locked()
                return ""
            return reply["text"].strip()
        except (OSError,queue.Empty,ValueError):
            self._close_locked()
            return ""
        finally:
            self._model_lock.release()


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


_URGENT_CONTROL_RE = re.compile(
    r"^\s*(?:(?:oye|hey|hola|nova|jarvis|por\s+favor|ok|bueno|ya)[,\s]+)*"
    r"(?:detente|para(?:\s+ya)?|ya\s+basta|basta|stop|"
    r"cancela(?:r)?(?:\s+(?:eso|todo|la\s+tarea))?|"
    r"aborta(?:r)?(?:\s+(?:eso|todo|la\s+tarea))?|"
    r"frena|alto|"
    r"pausa(?:r)?(?:\s+(?:la\s+tarea|esto|un\s+momento|por\s+favor|nova|jarvis))?|"
    r"espera(?:\s+(?:un\s+momento|un\s+segundo|un\s+poco|por\s+favor))?|"
    r"un\s+momento|aguanta(?:\s+(?:un\s+momento|un\s+segundo|un\s+poco|ah[ií]|por\s+favor))?|"
    r"contin[uú]a(?:\s+(?:con\s+la\s+tarea|la\s+tarea|con\s+eso|la\s+operaci[oó]n))?|"
    r"reanuda(?:r)?(?:\s+(?:la\s+tarea|la\s+operaci[oó]n|eso|la\s+escucha))?|"
    r"retoma(?:r)?(?:\s+(?:la\s+tarea|la\s+operaci[oó]n|eso|la\s+escucha))?|"
    r"vuelve\s+a\s+escuchar|"
    r"sigue\s+adelante|sigue(?:\s+(?:con\s+la\s+tarea|con\s+eso|por\s+favor))?|"
    r"puedes\s+(?:seguir|continuar|reanudar)|"
    r"calla(?:\s+ya)?|c[aá]llate|silencio|shh+|deja\s+de\s+hablar|basta\s+de\s+hablar)"
    r"(?:[,\s]+(?:ahora|ya|todo|eso|por\s+favor|un\s+momento|nova|jarvis|skydive))?[.!?,;\s]*$",
    flags=re.IGNORECASE,
)


class SpeechPauseTurnGate:
    """Buffers incomplete mid-sentence clauses across brief natural speech pauses and merges them cleanly.

    Urgent short control commands (`detente`, `para`, `pausa`, `reanuda`, `calla`, etc.) always
    bypass buffering and dispatch immediately.
    """

    _DANGLING_TAIL_WORDS: frozenset[str] = frozenset(
        {
            # Spanish articles, determiners, prepositions, conjunctions, hesitations
            "el", "la", "los", "las", "un", "una", "unos", "unas",
            "mi", "mis", "tu", "tus", "su", "sus", "este", "esta", "estos", "estas",
            "ese", "esa", "esos", "esas", "aquel", "aquella",
            "en", "de", "del", "al", "a", "con", "por", "para", "sobre", "hacia",
            "desde", "hasta", "sin", "entre", "contra", "hacia",
            "que", "como", "cuando", "donde", "dónde", "quien", "quién", "cual", "cuál",
            "si", "porque", "pero", "sino", "aunque", "mientras", "entonces",
            "ademas", "además", "pues", "y", "e", "o", "u", "ni",
            "eh", "emm", "em", "mmm", "digamos", "bueno",
            # Transitive verb openings expecting an object or subordinate clause
            "abre", "abrir", "ábreme", "abreme", "busca", "buscar", "búscame", "buscame",
            "quiero", "necesito", "voy", "puedes", "podrias", "podrías",
            "dime", "muestrame", "muéstrame", "escribe", "escribir", "pon", "poner",
            "manda", "envia", "envía", "cambia", "crea", "haz", "dile",
            # English equivalents
            "the", "a", "an", "in", "on", "to", "for", "with", "of", "and", "but", "because", "so", "that", "um", "uh",
        }
    )
    _DANGLING_MULTIWORD_TAILS: tuple[str, ...] = (
        "o sea",
        "quiero decir",
        "es decir",
        "a ver",
        "por ejemplo",
        "quiero que",
        "necesito que",
        "dime que",
        "voy a",
        "vas a",
        "vamos a",
        "busca en",
        "abre la",
        "abre el",
        "pon la",
        "pon el",
        "escribe en",
        "entra a",
        "entra en",
        "ve a",
    )

    def __init__(
        self,
        *,
        turn_detector: SemanticTurnDetector | None = None,
        incomplete_hold_ms: float = 1400.0,
        merge_window_s: float = 2.8,
    ) -> None:
        self._lock = threading.RLock()
        self._turn_detector = turn_detector
        self.incomplete_hold_ms = max(400.0, float(incomplete_hold_ms))
        self.merge_window_s = max(0.8, float(merge_window_s))
        self._pending_parts: list[str] = []
        self._last_fragment_ts: float = 0.0

    @property
    def pending_text(self) -> str:
        with self._lock:
            return self._join_parts(self._pending_parts)

    def reset(self) -> None:
        with self._lock:
            self._pending_parts.clear()
            self._last_fragment_ts = 0.0

    @staticmethod
    def _clean_join_piece(piece: str, *, strip_trailing_pause_punct: bool = False) -> str:
        txt = re.sub(r"\s+", " ", str(piece or "").strip())
        if strip_trailing_pause_punct:
            txt = re.sub(r"(?:\.{2,}|…|,|:)+\s*$", "", txt).strip()
        return txt

    @classmethod
    def _join_parts(cls, parts: list[str]) -> str:
        if not parts:
            return ""
        cleaned: list[str] = []
        for idx, raw in enumerate(parts):
            piece = cls._clean_join_piece(raw, strip_trailing_pause_punct=(idx < len(parts) - 1))
            if piece:
                cleaned.append(piece)
        return " ".join(cleaned).strip()

    @staticmethod
    def is_urgent_control(text: str) -> bool:
        clean = str(text or "").strip()
        return bool(clean and _URGENT_CONTROL_RE.match(clean))

    @classmethod
    def is_incomplete_clause(cls, text: str) -> tuple[bool, str]:
        clean = str(text or "").strip()
        if not clean:
            return True, "empty"
        if cls.is_urgent_control(clean):
            return False, "urgent_control"
        if clean.endswith("...") or clean.endswith("…") or clean.endswith(",") or clean.endswith(":"):
            return True, "trailing_pause_punctuation"
        if (
            clean.count("(") > clean.count(")")
            or clean.count("[") > clean.count("]")
            or clean.count('"') % 2 == 1
            or clean.count("¿") > clean.count("?")
        ):
            return True, "unclosed_delimiter"
        lower = clean.lower()
        for tail in cls._DANGLING_MULTIWORD_TAILS:
            if tail == "a ver" and (lower == "vamos a ver" or lower.endswith(" vamos a ver")):
                continue
            if lower == tail or lower.endswith(" " + tail):
                return True, f"dangling_phrase:{tail}"
        words = re.findall(r"[0-9a-záéíóúüñ]+", lower)
        if not words:
            return True, "no_words"
        if words[-1] == "bueno" and len(words) >= 2 and words[-2] in {
            "esta", "está", "estuvo", "muy", "tan", "que", "qué", "es", "era", "super", "súper", "re", "bien",
        }:
            return False, "complete"
        if words[-1] in cls._DANGLING_TAIL_WORDS:
            return True, f"dangling_tail:{words[-1]}"
        return False, "complete"

    def flush_if_expired(self, *, now: float | None = None) -> str:
        ts = float(now) if now is not None else time.monotonic()
        with self._lock:
            if not self._pending_parts:
                return ""
            if (ts - self._last_fragment_ts) >= (self.incomplete_hold_ms / 1000.0):
                out = self._join_parts(self._pending_parts)
                self._pending_parts.clear()
                self._last_fragment_ts = 0.0
                return out
            return ""

    def evaluate_fragment(
        self,
        text: str,
        *,
        silence_ms: float = 0.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Evaluates a spoken fragment/turn against mid-sentence pause rules.

        Returns a dict with:
        - `decision`: `"immediate_control" | "buffering" | "complete"`
        - `ready`: bool (`True` when safe to dispatch now)
        - `text`: merged/final text when `ready=True`, else `""`
        - `buffered_text`: currently buffered incomplete clause when `ready=False`
        - `merged`: bool (`True` if merged with a previously buffered fragment)
        """
        clean = str(text or "").strip()
        ts = float(now) if now is not None else time.monotonic()
        sil = max(0.0, float(silence_ms or 0.0))

        if not clean:
            return {
                "decision": "buffering",
                "ready": False,
                "text": "",
                "buffered_text": self.pending_text,
                "merged": False,
                "reason": "empty",
            }

        # Explicit short control commands ALWAYS execute immediately (never held/merged).
        if self.is_urgent_control(clean):
            with self._lock:
                self._pending_parts.clear()
                self._last_fragment_ts = 0.0
            return {
                "decision": "immediate_control",
                "ready": True,
                "text": clean,
                "buffered_text": "",
                "merged": False,
                "reason": "urgent_control",
            }

        with self._lock:
            merged = False
            if self._pending_parts and (ts - self._last_fragment_ts) <= self.merge_window_s:
                self._pending_parts.append(clean)
                candidate = self._join_parts(self._pending_parts)
                merged = True
            else:
                self._pending_parts = [clean]
                candidate = clean
            self._last_fragment_ts = ts

            incomplete, reason = self.is_incomplete_clause(candidate)
            if not incomplete and self._turn_detector is not None:
                sem = self._turn_detector.evaluate(candidate, sil)
                if sem.get("decision") == "wait_thinking":
                    cand_low = candidate.lower().strip()
                    cand_words = re.findall(r"[0-9a-záéíóúüñ]+", cand_low)
                    is_complete_spanish_phrase = (
                        cand_low == "vamos a ver"
                        or cand_low.endswith(" vamos a ver")
                        or (
                            len(cand_words) >= 2
                            and cand_words[-1] == "bueno"
                            and cand_words[-2] in {
                                "esta", "está", "estuvo", "muy", "tan", "que", "qué",
                                "es", "era", "super", "súper", "re", "bien",
                            }
                        )
                    )
                    if not is_complete_spanish_phrase:
                        incomplete = True
                        reason = str(sem.get("reason") or "wait_thinking")

            if incomplete and sil < self.incomplete_hold_ms:
                return {
                    "decision": "buffering",
                    "ready": False,
                    "text": "",
                    "buffered_text": candidate,
                    "merged": merged,
                    "reason": reason,
                    "recommended_wait_ms": max(150.0, self.incomplete_hold_ms - sil),
                }

            fragments_count = len(self._pending_parts)
            self._pending_parts.clear()
            self._last_fragment_ts = 0.0
            return {
                "decision": "complete",
                "ready": True,
                "text": candidate,
                "buffered_text": "",
                "merged": merged,
                "fragments_merged": fragments_count,
                "reason": "timeout_flush" if incomplete else "complete_clause",
            }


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
        passive_listening: bool = True,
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
        self.passive_listening: bool = bool(passive_listening)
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
                    if isinstance(saved.get("passive_listening"), bool):
                        self.passive_listening = bool(saved["passive_listening"])
            except Exception:
                pass
        self.voice_name = initial_voice
        self.fallback_voice_name = initial_fallback
        self.mic_revision = 0
        self.voice_control_state: str = "listening"  # listening | paused | stopped
        self.last_control_transition: str = ""
        self.turn_detector = SemanticTurnDetector(sensitivity=loaded_sens)
        self.speech_turn_gate = SpeechPauseTurnGate(turn_detector=self.turn_detector)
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
                        "passive_listening": self.passive_listening,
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
        if self.skydive_action_mode != chosen and hasattr(self, "desktop_turns"):
            self.desktop_turns.invalidate()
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
            src = str(source or "manual").strip()
            src_low = src.lower()
            is_explicit_summon = src_low in ("ui_summon", "hotkey", "tray", "ui_explicit")
            if target and self.voice_control_state in ("paused", "stopped") and not is_explicit_summon:
                # Never pop the floating bar back open or claim "Escuchando" while paused/stopped.
                return self.skydive_silent_mode
            event_bus.publish(
                "agent.skydive_mode",
                {
                    "enabled": target,
                    "source": src,
                    "user_initiated": is_explicit_summon,
                },
            )
            if target:
                status_lbl = (
                    "Detenido"
                    if self.voice_control_state == "stopped"
                    else ("Pausado" if self.voice_control_state == "paused" else "Escuchando")
                )
                event_bus.publish(
                    "agent.skydive_bar",
                    {
                        "action": "show",
                        "status": status_lbl,
                        "text": "",
                        "user_initiated": is_explicit_summon,
                    },
                )
            else:
                event_bus.publish("agent.skydive_bar", {"action": "hide"})
        return self.skydive_silent_mode

    def set_passive_listening(
        self,
        enabled: bool,
        *,
        event_bus: Any | None = None,
        source: str = "voice",
    ) -> bool:
        """Toggles Skydive-style passive listening mode (quiet on ambient/acknowledgment speech, responsive to commands/questions)."""
        target = bool(enabled)
        self.passive_listening = target
        self._save_voice_prefs()
        if event_bus is not None and hasattr(event_bus, "publish"):
            src = str(source or "voice").strip() or "voice"
            event_bus.publish(
                "agent.passive_listening",
                {
                    "enabled": target,
                    "source": src,
                },
            )
        return self.passive_listening

    def is_mic_forwarding_allowed(self) -> bool:
        """True ONLY when microphone audio may be forwarded to Gemini Live (never while paused/stopped/muted)."""
        if self.voice_control_state in ("paused", "stopped"):
            return False
        if bool(getattr(self.gate, "mic_muted", False)) or bool(getattr(self.gate, "muted", False)):
            return False
        if bool(getattr(self.cognitive_state, "paused", False)):
            return False
        if self.listen_mode == "push_to_talk" and not self.push_to_talk_active:
            return False
        return True

    def set_muted(self, muted: bool) -> None:
        self.set_mic_muted(muted)

    def set_mic_muted(self, muted: bool) -> bool:
        """Independently mutes/unmutes microphone capture without altering speaker playback."""
        if bool(muted) != self.gate.mic_muted:
            self.mic_revision += 1
        self.gate.mic_muted = bool(muted)
        if muted and hasattr(self.gate, "drain_preroll"):
            self.gate.drain_preroll()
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

    def set_voice_control_state(self, state: str, *, transition: str | None = None) -> str:
        """Synchronizes strict voice control state (`listening` | `paused` | `stopped`) with cognitive_state."""
        norm = str(state or "").strip().lower()
        if norm not in ("listening", "paused", "stopped"):
            return self.voice_control_state
        previous = self.voice_control_state
        self.voice_control_state = norm
        if hasattr(self, "set_perception_hold"):
            self.set_perception_hold(norm != "listening")
        if hasattr(self, "desktop_turns"):
            if norm == "stopped":
                self.desktop_turns.stop()
            elif norm == "paused":
                self.desktop_turns.invalidate()
            elif previous in ("stopped", "paused"):
                self.desktop_turns.resume()
        if transition is not None:
            self.last_control_transition = str(transition)
        if norm == "paused":
            self.gate.is_speaking = False
            self.gate.last_tts_ts = 0.0
            self.gate.output_level = 0.0
            self.gate.level = 0.0
            if hasattr(self.gate, "drain_preroll"):
                self.gate.drain_preroll()
            self.speech_turn_gate.reset()
            self.cognitive_state.update(paused=True, listening=False, speaking=False)
        elif norm == "stopped":
            self.gate.is_speaking = False
            self.gate.last_tts_ts = 0.0
            self.gate.output_level = 0.0
            self.gate.level = 0.0
            if hasattr(self.gate, "drain_preroll"):
                self.gate.drain_preroll()
            self.speech_turn_gate.reset()
            self.cognitive_state.update(paused=False, listening=False, speaking=False, interrupted=True)
        else:
            self.cognitive_state.update(paused=False, listening=True)
        return self.voice_control_state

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
            "voice_control_state": self.voice_control_state,
            "last_control_transition": self.last_control_transition,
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
            "passive_listening": self.passive_listening,
            "mode": (
                "skydive_silent"
                if self.skydive_silent_mode
                else ("voice+text" if self.devices.get("available") else "text_fallback")
            ),
        }
