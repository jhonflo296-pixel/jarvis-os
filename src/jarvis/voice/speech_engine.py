"""Real-time speech fluency components: coexisting state, latency telemetry, pronunciation, semantic turn detection, spoken context tracking, and deduplication."""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

_ATOMIC_WRITE_LOCK = threading.RLock()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with _ATOMIC_WRITE_LOCK:
        try:
            tmp.write_text(text, encoding="utf-8")
            for attempt in range(4):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt >= 3:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return round(sorted_vals[idx], 3)


class VoiceCognitiveState:
    """Tracks coexisting operational states for voice, cognition, and tool execution."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.listening: bool = False
        self.thinking: bool = False
        self.speaking: bool = False
        self.executing_tools: bool = False
        self.interrupted: bool = False
        self.paused: bool = False
        self.active_tool_name: str = ""
        self.updated_at: float = time.time()

    def update(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            for key in ("listening", "thinking", "speaking", "executing_tools", "interrupted", "paused"):
                if key in kwargs and kwargs[key] is not None:
                    setattr(self, key, bool(kwargs[key]))
            if "active_tool_name" in kwargs and kwargs["active_tool_name"] is not None:
                self.active_tool_name = str(kwargs["active_tool_name"])
            self.updated_at = time.time()
            return self.snapshot()

    def active_states(self) -> list[str]:
        with self._lock:
            states: list[str] = []
            for key in ("listening", "thinking", "speaking", "executing_tools", "interrupted", "paused"):
                if getattr(self, key):
                    states.append(key)
            return states

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "listening": self.listening,
                "thinking": self.thinking,
                "speaking": self.speaking,
                "executing_tools": self.executing_tools,
                "interrupted": self.interrupted,
                "paused": self.paused,
                "active_tool_name": self.active_tool_name,
                "active_states": self.active_states(),
                "updated_at": self.updated_at,
            }


class VoiceLatencyTelemetry:
    """Records separate latency distributions (p50/p95/max) across real-time voice stages."""

    STAGES: tuple[str, ...] = (
        "turn_end_ms",
        "stt_ms",
        "first_token_ms",
        "first_audio_ms",
        "first_action_ms",
        "barge_in_cancel_ms",
        "tool_exec_ms",
        "loop_lag_ms",
        "chat_ui_dispatch_ms",
    )

    def __init__(self, *, maxlen: int = 200) -> None:
        self._lock = threading.RLock()
        self._samples: dict[str, deque[float]] = {
            stage: deque(maxlen=max(10, int(maxlen))) for stage in self.STAGES
        }

    def record(self, stage: str, value_ms: float) -> None:
        try:
            raw_val = float(value_ms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(raw_val):
            return
        val = max(0.0, raw_val)
        with self._lock:
            bucket = self._samples.setdefault(stage, deque(maxlen=200))
            bucket.append(val)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            stages_out: dict[str, dict[str, Any]] = {}
            for stage, bucket in self._samples.items():
                vals = sorted(bucket)
                if not vals:
                    stages_out[stage] = {"count": 0, "p50": None, "p95": None, "max": None}
                else:
                    stages_out[stage] = {
                        "count": len(vals),
                        "p50": _pct(vals, 0.50),
                        "p95": _pct(vals, 0.95),
                        "max": round(vals[-1], 3),
                    }
            fa = stages_out.get("first_audio_ms", {})
            bi = stages_out.get("barge_in_cancel_ms", {})
            return {
                "stages": stages_out,
                "targets": {
                    "first_audio_under_1000ms": (float(fa["p95"]) < 1000.0) if fa.get("count", 0) > 0 else None,
                    "barge_in_under_250ms": (float(bi["p95"]) < 250.0) if bi.get("count", 0) > 0 else None,
                },
            }


class AsyncRuntimeProfiler:
    """Tracks asyncio event-loop lag, non-blocking UI chat dispatch, and offloaded I/O counts."""

    def __init__(
        self,
        *,
        latency_telemetry: VoiceLatencyTelemetry | None = None,
        maxlen: int = 200,
    ) -> None:
        self._lock = threading.RLock()
        self._latency_telemetry = latency_telemetry
        cap = max(10, int(maxlen))
        self._loop_lags: deque[float] = deque(maxlen=cap)
        self._ui_dispatches: deque[float] = deque(maxlen=cap)
        self._last_loop_lag_ms: float | None = None
        self._last_ui_dispatch_ms: float | None = None
        self._offloaded_total = 0
        self._offloaded_errors = 0
        self._offloaded_by_label: dict[str, int] = {}
        self._last_offload_ms: float | None = None
        self._active_async_tasks = 0
        self._max_active_async_tasks = 0

    def record_loop_lag(self, lag_ms: float) -> None:
        try:
            raw = float(lag_ms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(raw):
            return
        val = max(0.0, raw)
        with self._lock:
            self._loop_lags.append(val)
            self._last_loop_lag_ms = round(val, 3)
        if self._latency_telemetry is not None:
            self._latency_telemetry.record("loop_lag_ms", val)

    def record_ui_dispatch(self, dispatch_ms: float) -> None:
        try:
            raw = float(dispatch_ms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(raw):
            return
        val = max(0.0, raw)
        with self._lock:
            self._ui_dispatches.append(val)
            self._last_ui_dispatch_ms = round(val, 3)
        if self._latency_telemetry is not None:
            self._latency_telemetry.record("chat_ui_dispatch_ms", val)

    def record_offloaded_io(self, label: str, duration_ms: float = 0.0, *, ok: bool = True) -> None:
        key = str(label or "io").strip() or "io"
        try:
            raw_dur = float(duration_ms)
        except (TypeError, ValueError):
            raw_dur = 0.0
        dur = max(0.0, raw_dur) if math.isfinite(raw_dur) else 0.0
        with self._lock:
            self._offloaded_total += 1
            if not ok:
                self._offloaded_errors += 1
            self._offloaded_by_label[key] = self._offloaded_by_label.get(key, 0) + 1
            self._last_offload_ms = round(dur, 3)

    def set_active_async_tasks(self, count: int) -> None:
        val = max(0, int(count))
        with self._lock:
            self._active_async_tasks = val
            if val > self._max_active_async_tasks:
                self._max_active_async_tasks = val

    @staticmethod
    def _dist_summary(samples: deque[float], last_val: float | None) -> dict[str, Any]:
        vals = sorted(samples)
        if not vals:
            return {"count": 0, "last": None, "p50": None, "p95": None, "max": None}
        return {
            "count": len(vals),
            "last": last_val,
            "p50": _pct(vals, 0.50),
            "p95": _pct(vals, 0.95),
            "max": round(vals[-1], 3),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            lag_stats = self._dist_summary(self._loop_lags, self._last_loop_lag_ms)
            ui_stats = self._dist_summary(self._ui_dispatches, self._last_ui_dispatch_ms)
            lag_stats["under_50ms_p95"] = (float(lag_stats["p95"]) < 50.0) if lag_stats["count"] > 0 else None
            ui_stats["non_blocking_under_25ms_p95"] = (float(ui_stats["p95"]) < 25.0) if ui_stats["count"] > 0 else None
            return {
                "loop_lag_ms": lag_stats,
                "chat_ui_dispatch_ms": ui_stats,
                "offloaded_io": {
                    "total_count": self._offloaded_total,
                    "error_count": self._offloaded_errors,
                    "by_label": dict(self._offloaded_by_label),
                    "last_duration_ms": self._last_offload_ms,
                },
                "active_async_tasks": self._active_async_tasks,
                "max_active_async_tasks": self._max_active_async_tasks,
            }


class PronunciationDictionary:
    """Configurable multilingual pronunciation glossary prioritized for Spanish + tech terms."""

    DEFAULT_ENTRIES: dict[str, str] = {
        "JARVIS": "Yarvis",
        "API": "A-P-I",
        "FastAPI": "Fast A-P-I",
        "SQLite": "S-Q-Lite",
        "PySide6": "Pai-Said seis",
        "GitHub": "Guit-Jab",
        "OAuth": "Ou-Oz",
        "DPAPI": "D-P-A-P-I",
        "RAG": "R-A-G",
        "VAD": "V-A-D",
        "AEC": "A-E-C",
        "WhatsApp": "Guatsap",
        "JSON": "Yeison",
        "URL": "U-R-L",
        "CPU": "C-P-U",
        "RAM": "R-A-M",
        "GPU": "G-P-U",
        "Windows": "Güindous",
    }

    def __init__(self, prefs_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._path = Path(prefs_path) if prefs_path is not None else None
        self._entries: dict[str, str] = dict(self.DEFAULT_ENTRIES)
        self._compiled: list[tuple[re.Pattern[str], str]] = []
        if self._path is not None and self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        ks, vs = str(k).strip(), str(v).strip()
                        if ks and vs:
                            self._entries[ks] = vs
            except Exception:
                pass
        self._rebuild_compiled()

    def _rebuild_compiled(self) -> None:
        items = sorted(self._entries.items(), key=lambda kv: len(kv[0]), reverse=True)
        self._compiled = [
            (re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", flags=re.IGNORECASE), spoken)
            for term, spoken in items
        ]

    def _save(self) -> None:
        if self._path is not None:
            try:
                _atomic_write_json(self._path, dict(sorted(self._entries.items(), key=lambda kv: kv[0].lower())))
            except Exception:
                pass

    def set_entry(self, term: str, spoken: str) -> dict[str, str]:
        t = (term or "").strip()
        s = (spoken or "").strip()
        if not t or not s:
            raise ValueError("Se requieren 'term' y 'spoken' no vacíos.")
        with self._lock:
            self._entries[t] = s
            self._rebuild_compiled()
            self._save()
            return dict(self._entries)

    def remove_entry(self, term: str) -> bool:
        t = (term or "").strip().lower()
        with self._lock:
            match = next((k for k in self._entries if k.lower() == t), None)
            if match is None:
                return False
            del self._entries[match]
            self._rebuild_compiled()
            self._save()
            return True

    def list_entries(self) -> dict[str, str]:
        with self._lock:
            return dict(self._entries)

    def apply(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return "" if text is None else str(text)
        with self._lock:
            compiled = list(self._compiled)
        out = text
        for pattern, spoken in compiled:
            out = pattern.sub(spoken, out)
        return out


class SemanticTurnDetector:
    """Combines acoustic silence duration with linguistic cues to detect end-of-turn vs thinking pauses."""

    _HESITATION_TAILS: tuple[str, ...] = (
        "eh", "emm", "em", "este", "o sea", "pero", "y", "porque", "entonces",
        "además", "ademas", "bueno", "pues", "digamos", "espera", "mejor",
        "digo", "quiero decir", "es decir", "a ver", "mira", "para", "de",
        "del", "la", "el", "los", "las", "en", "con", "que", "si", "como",
        "cuando", "aunque", "mientras", "um", "uh", "and", "but", "because", "so",
    )
    _SENSITIVITY_WAIT_MS: dict[str, tuple[float, float]] = {
        "high": (300.0, 1250.0),
        "balanced": (720.0, 1950.0),
        "low": (1080.0, 2500.0),
    }

    def live_vad_parameters(self) -> dict[str, Any]:
        """Returns Gemini Live AutomaticActivityDetection parameters aligned with turn sensitivity."""
        if self.sensitivity == "low":
            return {"end_sensitivity": "LOW", "silence_duration_ms": 1050, "prefix_padding_ms": 180}
        if self.sensitivity == "high":
            return {"end_sensitivity": "HIGH", "silence_duration_ms": 280, "prefix_padding_ms": 140}
        return {"end_sensitivity": "LOW", "silence_duration_ms": 520, "prefix_padding_ms": 220}

    def __init__(self, *, sensitivity: str = "balanced") -> None:
        self.sensitivity = sensitivity if sensitivity in self._SENSITIVITY_WAIT_MS else "balanced"

    def set_sensitivity(self, sensitivity: str) -> str:
        norm = (sensitivity or "balanced").strip().lower()
        if norm in self._SENSITIVITY_WAIT_MS:
            self.sensitivity = norm
        return self.sensitivity

    @staticmethod
    def _has_unclosed_delimiters(text: str) -> bool:
        if text.count("(") > text.count(")") or text.count("[") > text.count("]"):
            return True
        if text.count('"') % 2 == 1 or text.count("¿") > text.count("?"):
            return True
        return False

    def evaluate(self, transcript: str, silence_ms: float) -> dict[str, Any]:
        clean = str(transcript or "").strip()
        try:
            raw_sil = float(silence_ms)
        except (TypeError, ValueError):
            raw_sil = 0.0
        sil = max(0.0, raw_sil) if math.isfinite(raw_sil) else 0.0
        base_wait, thinking_wait = self._SENSITIVITY_WAIT_MS[self.sensitivity]

        if not clean:
            return {
                "decision": "incomplete",
                "confidence": 0.9,
                "recommended_wait_ms": base_wait,
                "silence_ms": sil,
                "sensitivity": self.sensitivity,
                "reason": "empty_transcript",
            }

        lower = clean.lower()
        words = re.findall(r"[0-9a-záéíóúüñ]+", lower)
        last_word = words[-1] if words else ""
        ends_ellipsis = clean.endswith("...") or clean.endswith("…") or clean.endswith(",")
        ends_hesitation = ends_ellipsis or last_word in self._HESITATION_TAILS or any(
            lower.endswith(" " + h) for h in self._HESITATION_TAILS
        )
        unclosed = self._has_unclosed_delimiters(clean)

        if (ends_hesitation or unclosed) and sil < thinking_wait:
            return {
                "decision": "wait_thinking",
                "confidence": 0.84,
                "recommended_wait_ms": thinking_wait,
                "silence_ms": sil,
                "sensitivity": self.sensitivity,
                "reason": "unclosed_clause" if unclosed else "hesitation_or_connector_tail",
            }

        has_terminal_punct = clean.endswith("?") or clean.endswith("!") or (clean.endswith(".") and not ends_ellipsis)
        if has_terminal_punct and sil >= base_wait * 0.65:
            return {
                "decision": "complete",
                "confidence": 0.92,
                "recommended_wait_ms": 0.0,
                "silence_ms": sil,
                "sensitivity": self.sensitivity,
                "reason": "terminal_punctuation",
            }

        if len(words) >= 3 and sil >= base_wait:
            return {
                "decision": "complete",
                "confidence": 0.80,
                "recommended_wait_ms": 0.0,
                "silence_ms": sil,
                "sensitivity": self.sensitivity,
                "reason": "complete_clause_and_silence",
            }

        return {
            "decision": "incomplete",
            "confidence": 0.72,
            "recommended_wait_ms": max(120.0, base_wait - sil),
            "silence_ms": sil,
            "sensitivity": self.sensitivity,
            "reason": "awaiting_continuation",
        }


class SpokenContextTracker:
    """Tracks what audio/text was queued vs actually played on the device so barge-in preserves exact spoken context."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._current_text: str = ""
        self._queued_bytes: int = 0
        self._played_bytes: int = 0
        self.last_interruption: dict[str, Any] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=50)

    def register_utterance(self, text: str, total_bytes: int = 0) -> None:
        with self._lock:
            self._current_text = (text or "").strip()
            self._queued_bytes = max(0, int(total_bytes))
            self._played_bytes = 0

    def add_queued_bytes(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self._queued_bytes += int(n)

    def record_played_bytes(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self._played_bytes += int(n)

    def on_barge_in(self) -> dict[str, Any]:
        with self._lock:
            queued = max(self._queued_bytes, self._played_bytes)
            ratio = min(1.0, self._played_bytes / max(1, queued)) if queued > 0 else 0.0
            words = self._current_text.split()
            if words:
                cutoff = min(len(words), max(0, int(round(len(words) * ratio))))
                spoken = " ".join(words[:cutoff])
                discarded = " ".join(words[cutoff:])
            else:
                spoken = ""
                discarded = ""
            evt = {
                "timestamp": time.time(),
                "queued_bytes": self._queued_bytes,
                "played_bytes": self._played_bytes,
                "played_ratio": round(ratio, 3),
                "actually_spoken": spoken,
                "discarded_tail": discarded,
            }
            self.last_interruption = evt
            if queued > 0 or self._current_text:
                self.history.append(evt)
            self._current_text = ""
            self._queued_bytes = 0
            self._played_bytes = 0
            return dict(evt)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_queued_bytes": self._queued_bytes,
                "active_played_bytes": self._played_bytes,
                "has_active_utterance": bool(self._current_text or self._queued_bytes > 0),
                "last_interruption": dict(self.last_interruption),
                "interruptions_recorded": len(self.history),
            }


class ConversationDeduplicator:
    """Prevents repetitive greetings, confirmations, or duplicate spoken replies."""

    _GREETING_RE = re.compile(
        r"^(?:hola|buenos d[ií]as|buenas tardes|buenas noches|qu[eé] tal|hey nova|oye nova|nova|hey jarvis)\b",
        flags=re.IGNORECASE,
    )

    def __init__(self, *, greeting_cooldown_s: float = 120.0) -> None:
        self._lock = threading.RLock()
        self.greeting_cooldown_s = max(5.0, float(greeting_cooldown_s))
        self._last_greeting_ts: float = 0.0
        self._recent: deque[tuple[float, str]] = deque(maxlen=25)

    @staticmethod
    def _normalize(text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^\w\sáéíóúüñ]", "", (text or "").lower())).strip()

    def is_greeting(self, text: str) -> bool:
        return bool(self._GREETING_RE.match((text or "").strip()))

    def should_suppress_greeting(self, now: float | None = None) -> bool:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            return self._last_greeting_ts > 0.0 and (ts - self._last_greeting_ts) < self.greeting_cooldown_s

    def is_duplicate(self, text: str, *, window_s: float = 20.0, now: float | None = None) -> bool:
        norm = self._normalize(text)
        if not norm:
            return True
        ts = now if now is not None else time.monotonic()
        with self._lock:
            for prev_ts, prev_norm in self._recent:
                if (ts - prev_ts) <= window_s and prev_norm == norm:
                    return True
            if self.is_greeting(text) and self.should_suppress_greeting(now=ts) and len(norm.split()) <= 6:
                return True
        return False

    def is_similar_or_duplicate(
        self,
        text: str,
        *,
        window_s: float = 25.0,
        similarity_threshold: float = 0.62,
        now: float | None = None,
    ) -> bool:
        """Detects exact duplicates as well as paraphrased/overlapping phrases across Live <-> Fallback transitions."""
        if self.is_duplicate(text, window_s=window_s, now=now):
            return True
        norm = self._normalize(text)
        toks = set(norm.split())
        if len(toks) < 3:
            return False
        ts = now if now is not None else time.monotonic()
        with self._lock:
            for prev_ts, prev_norm in self._recent:
                if (ts - prev_ts) > window_s:
                    continue
                if len(prev_norm.split()) >= 4 and (norm in prev_norm or prev_norm in norm):
                    return True
                prev_toks = set(prev_norm.split())
                if len(prev_toks) < 3:
                    continue
                union_n = len(toks | prev_toks)
                if union_n > 0 and (len(toks & prev_toks) / float(union_n)) >= similarity_threshold:
                    return True
        return False

    def record(self, text: str, *, now: float | None = None) -> None:
        norm = self._normalize(text)
        if not norm:
            return
        ts = now if now is not None else time.monotonic()
        with self._lock:
            self._recent.append((ts, norm))
            if self.is_greeting(text):
                self._last_greeting_ts = ts


class VoiceOutputCoordinator:
    """Enforces single active speech output across Gemini Live and local Windows fallback TTS."""

    def __init__(self, *, primary_voice_name: str = "Kore", fallback_voice_name: str = "Microsoft Sabina Desktop") -> None:
        self._lock = threading.RLock()
        self.active_source: str = "idle"
        self.active_voice_name: str = primary_voice_name
        self.active_voice_label: str = f"Voz en vivo · {primary_voice_name}"
        self.fallback_voice_name: str = fallback_voice_name
        self.fallback_speaking: bool = False
        self.live_speaking: bool = False
        self.overlap_prevented_count: int = 0
        self.duplicate_suppressed_count: int = 0
        self.last_fallback_text: str = ""
        self.last_fallback_ts: float = 0.0
        self.switch_events: deque[dict[str, Any]] = deque(maxlen=40)

    def configure_voices(self, *, primary_voice_name: str | None = None, fallback_voice_name: str | None = None) -> None:
        with self._lock:
            if fallback_voice_name:
                self.fallback_voice_name = str(fallback_voice_name).strip()
            if primary_voice_name and self.active_source in ("idle", "live"):
                self.active_voice_name = str(primary_voice_name).strip()
                self.active_voice_label = f"Voz en vivo · {self.active_voice_name}"

    def begin_live_output(
        self,
        voice_name: str,
        *,
        terminate_fallback_fn: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Switches output cleanly to Gemini Live, terminating any concurrent local fallback audio first."""
        terminated_fallback = False
        with self._lock:
            was_fb = self.fallback_speaking or self.active_source.startswith("fallback")
            self.fallback_speaking = False
            self.live_speaking = True
            self.active_source = "live"
            self.active_voice_name = str(voice_name or self.active_voice_name or "Kore")
            self.active_voice_label = f"Voz en vivo · {self.active_voice_name}"
            if was_fb:
                self.overlap_prevented_count += 1
        if was_fb and callable(terminate_fallback_fn):
            try:
                terminate_fallback_fn()
                terminated_fallback = True
            except Exception:
                pass
        evt = {
            "source": "live",
            "voice_name": self.active_voice_name,
            "voice_label": self.active_voice_label,
            "terminated_fallback": terminated_fallback,
            "timestamp": time.time(),
        }
        with self._lock:
            if was_fb or not self.switch_events or self.switch_events[-1].get("voice_label") != evt["voice_label"]:
                self.switch_events.append(evt)
        return evt

    def can_start_fallback(
        self,
        text: str,
        *,
        live_connected: bool,
        deduplicator: ConversationDeduplicator,
        now: float | None = None,
    ) -> tuple[bool, str]:
        with self._lock:
            if live_connected or self.live_speaking:
                return False, "live_connected"
        if deduplicator.is_similar_or_duplicate(text, window_s=22.0, now=now):
            with self._lock:
                self.duplicate_suppressed_count += 1
            return False, "duplicate_phrase"
        return True, "ok"

    def begin_fallback_output(self, engine: str, voice_name: str, text: str, *, now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.monotonic()
        src = "fallback_edge" if engine == "edge_tts" else "fallback_sapi"
        with self._lock:
            self.fallback_speaking = True
            self.live_speaking = False
            self.active_source = src
            self.active_voice_name = str(voice_name or self.fallback_voice_name)
            self.active_voice_label = f"Voz respaldo · {self.active_voice_name}"
            self.last_fallback_text = (text or "").strip()
            self.last_fallback_ts = ts
            evt = {
                "source": src,
                "voice_name": self.active_voice_name,
                "voice_label": self.active_voice_label,
                "timestamp": time.time(),
            }
            self.switch_events.append(evt)
            return evt

    def is_live_repeating_fallback(
        self,
        live_text: str,
        *,
        deduplicator: ConversationDeduplicator,
        window_s: float = 20.0,
        now: float | None = None,
    ) -> bool:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            if not self.last_fallback_text or (ts - self.last_fallback_ts) > window_s:
                return False
            fb_norm = deduplicator._normalize(self.last_fallback_text)
        live_norm = deduplicator._normalize(live_text)
        if not fb_norm or not live_norm:
            return False
        fb_toks = set(fb_norm.split())
        live_toks = set(live_norm.split())
        if len(live_toks) < 3 or len(fb_toks) < 3:
            return fb_norm == live_norm
        jaccard = len(fb_toks & live_toks) / float(len(fb_toks | live_toks))
        is_rep = (fb_norm == live_norm) or (live_norm in fb_norm and len(live_toks) >= 4) or jaccard >= 0.62
        if is_rep:
            with self._lock:
                self.duplicate_suppressed_count += 1
        return is_rep

    def end_output(self, source: str = "all") -> None:
        with self._lock:
            if source in ("live", "all"):
                self.live_speaking = False
            if source in ("fallback", "fallback_sapi", "fallback_edge", "all"):
                self.fallback_speaking = False
            if not self.live_speaking and not self.fallback_speaking:
                self.active_source = "idle"

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_source": self.active_source,
                "active_voice_name": self.active_voice_name,
                "active_voice_label": self.active_voice_label,
                "fallback_voice_name": self.fallback_voice_name,
                "live_speaking": self.live_speaking,
                "fallback_speaking": self.fallback_speaking,
                "overlap_prevented_count": self.overlap_prevented_count,
                "duplicate_suppressed_count": self.duplicate_suppressed_count,
                "recent_switches": list(self.switch_events)[-5:],
            }


class ActiveCommandLedger:
    """Tracks recent actionable voice commands to support mid-turn cancellation, repair, and status honesty."""

    def __init__(self, *, window_s: float = 45.0) -> None:
        self._lock = threading.RLock()
        self.window_s = max(5.0, float(window_s))
        self._entries: deque[dict[str, Any]] = deque(maxlen=25)
        self._seq = 0

    def register_command(
        self,
        *,
        raw_text: str,
        verb: str,
        target: str,
        tool_name: str = "open_or_focus_app",
        status: str = "pending",
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            entry = {
                "command_id": f"cmd_{self._seq}",
                "raw_text": (raw_text or "").strip(),
                "verb": (verb or "").strip(),
                "target": (target or "").strip(),
                "tool_name": tool_name,
                "status": status,
                "timestamp": time.monotonic(),
            }
            self._entries.append(entry)
            return dict(entry)

    def mark_status(self, command_id: str, status: str, *, target: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            for item in reversed(self._entries):
                if item["command_id"] == command_id:
                    item["status"] = status
                    if target is not None and target.strip():
                        item["target"] = target.strip()
                    item["timestamp"] = time.monotonic()
                    return dict(item)
        return None

    def mark_interrupted_on_barge_in(self) -> dict[str, Any] | None:
        with self._lock:
            now = time.monotonic()
            for item in reversed(self._entries):
                if (now - float(item["timestamp"])) > self.window_s:
                    continue
                if item["status"] in ("pending", "executing"):
                    item["status"] = "interrupted_pending"
                    return dict(item)
                if item["status"] == "completed":
                    return dict(item)
        return None

    def latest_actionable(self) -> dict[str, Any] | None:
        with self._lock:
            now = time.monotonic()
            for item in reversed(self._entries):
                if (now - float(item["timestamp"])) <= self.window_s:
                    return dict(item)
        return None


class SpanishTurnComprehensionEngine:
    """
    Deterministic Spanish STT normalization, colloquial understanding, barge-in self-repair resolution,
    and single-datum clarification for ambiguous commands.
    """

    _PHONETIC_FIXES: tuple[tuple[re.Pattern[str], str], ...] = (
        (re.compile(r"\bblogs?\s+de\s+notas\b", re.IGNORECASE), "bloc de notas"),
        (re.compile(r"\b(?:guasap|wasap|guatsap|watsap|whatsap)\b", re.IGNORECASE), "WhatsApp"),
        (re.compile(r"\b(carpeta\s+(?:de\s+)?)descarga\b", re.IGNORECASE), r"\1Descargas"),
        (re.compile(r"\b(carpeta\s+(?:de\s+)?)documento\b", re.IGNORECASE), r"\1Documentos"),
        (re.compile(r"\bal\s+toque\b", re.IGNORECASE), "rápido"),
        (re.compile(r"\bchom\b", re.IGNORECASE), "Chrome"),
    )

    _REPAIR_RE = re.compile(
        r"^(?:(?:eh+|este|mmm+|no|espera|esp[eé]rate|perd[oó]n|disculpa|mejor|digo|quise\s+decir|cambia(?:\s+eso)?\s+a)"
        r"[\s,.:;]+)+"
        r"(?:en\s+vez\s+de\s+[A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]+?[\s,]+(?:a|por|abre|pon)?\s*)?"
        r"([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\-/\\ ]{2,80})$",
        re.IGNORECASE,
    )

    _OPEN_FOLDER_RE = re.compile(
        r"^(?:por\s+favor\s+)?(?:abre|abrir|mu[eé]strame|lleva(?:me)?\s+a)\s+(?:la\s+|el\s+)?(carpeta|directorio)(?:\s+de)?\s*$",
        re.IGNORECASE,
    )
    _OPEN_APP_RE = re.compile(
        r"^(?:por\s+favor\s+)?(?:abre|abrir|inicia|ejecuta)\s+(?:la\s+app|la\s+aplicaci[oó]n|el\s+programa|eso)?\s*$",
        re.IGNORECASE,
    )
    _WHATSAPP_NO_TARGET_RE = re.compile(
        r"^(?:por\s+favor\s+)?(?:env[ií]a|manda|escribe)\s+(?:un\s+)?(?:mensaje|audio|nota\s+de\s+voz)?\s*(?:por|en)\s+whatsapp\s*$",
        re.IGNORECASE,
    )
    _READ_FILE_NO_TARGET_RE = re.compile(
        r"^(?:por\s+favor\s+)?(?:lee|abre)\s+(?:el|un)\s+(?:archivo|fichero|documento)\s*$",
        re.IGNORECASE,
    )

    @classmethod
    def normalize_spanish_utterance(cls, text: str) -> str:
        clean = re.sub(r"\s+", " ", (text or "").strip())
        for pat, rep in cls._PHONETIC_FIXES:
            clean = pat.sub(rep, clean)
        return re.sub(r"\s+", " ", clean).strip()

    @classmethod
    def detect_clarification(cls, normalized_text: str) -> tuple[str, str] | None:
        if cls._OPEN_FOLDER_RE.match(normalized_text):
            return "¿Qué carpeta quieres que abra?", "carpeta"
        if cls._OPEN_APP_RE.match(normalized_text):
            return "¿Qué aplicación quieres que abra?", "aplicacion"
        if cls._WHATSAPP_NO_TARGET_RE.match(normalized_text):
            return "¿A quién quieres enviarle el mensaje por WhatsApp?", "destinatario"
        if cls._READ_FILE_NO_TARGET_RE.match(normalized_text):
            return "¿Qué archivo quieres que abra o lea?", "archivo"
        return None

    @classmethod
    def resolve_repair_or_ambiguity(
        cls,
        raw_text: str,
        ledger: ActiveCommandLedger | None = None,
    ) -> dict[str, Any]:
        normalized = cls.normalize_spanish_utterance(raw_text)
        last_cmd = ledger.latest_actionable() if ledger is not None else None

        m_rep = cls._REPAIR_RE.match(normalized)
        if m_rep and last_cmd is not None:
            candidate_tail = m_rep.group(1).strip(" .,:;\"'")
            has_repair_cue = bool(
                re.search(
                    r"\b(?:espera|esp[eé]rate|mejor|quise\s+decir|perd[oó]n|en\s+vez\s+de|cambia(?:\s+eso)?\s+a)\b",
                    normalized,
                    re.IGNORECASE,
                )
            )
            if has_repair_cue and candidate_tail:
                # If user already repeated verb ("mejor abre Documentos"), strip redundant leading verb for clean target extraction
                m_verb_tail = re.match(
                    r"^(?:abre|abrir|mu[eé]strame)\s+(?:la\s+carpeta\s+|el\s+directorio\s+)?(.+)$",
                    candidate_tail,
                    re.IGNORECASE,
                )
                if m_verb_tail:
                    new_target = m_verb_tail.group(1).strip()
                    effective = f"{last_cmd['verb']} {new_target}".strip() if last_cmd.get("verb") else candidate_tail
                else:
                    new_target = re.sub(r"^(?:la\s+carpeta|carpeta|el\s+directorio)\s+", "", candidate_tail, flags=re.IGNORECASE).strip()
                    verb = str(last_cmd.get("verb") or "abre").strip()
                    effective = f"{verb} {new_target}".strip()
                prev_target = str(last_cmd.get("target") or "").strip()
                prev_done = str(last_cmd.get("status") or "") == "completed"
                ack = (
                    f"{prev_target or 'La acción anterior'} ya se había abierto antes de la corrección; ahora sigo con {new_target}."
                    if prev_done
                    else ""
                )
                return {
                    "normalized_text": normalized,
                    "repaired": True,
                    "effective_text": effective,
                    "new_target": new_target,
                    "previous_target": prev_target,
                    "previous_already_executed": prev_done,
                    "acknowledgment_prefix": ack,
                    "needs_clarification": False,
                    "clarification_question": "",
                    "missing_datum": "",
                }

        clar = cls.detect_clarification(normalized)
        if clar is not None:
            q, datum = clar
            return {
                "normalized_text": normalized,
                "repaired": False,
                "effective_text": normalized,
                "new_target": "",
                "previous_target": "",
                "previous_already_executed": False,
                "acknowledgment_prefix": "",
                "needs_clarification": True,
                "clarification_question": q,
                "missing_datum": datum,
            }

        return {
            "normalized_text": normalized,
            "repaired": False,
            "effective_text": normalized,
            "new_target": "",
            "previous_target": "",
            "previous_already_executed": False,
            "acknowledgment_prefix": "",
            "needs_clarification": False,
            "clarification_question": "",
            "missing_datum": "",
        }
