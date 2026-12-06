"""Real-time speech fluency components: coexisting state, latency telemetry, pronunciation, semantic turn detection, spoken context tracking, and deduplication."""
from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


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
        "barge_in_cancel_ms",
        "tool_exec_ms",
    )

    def __init__(self, *, maxlen: int = 200) -> None:
        self._lock = threading.RLock()
        self._samples: dict[str, deque[float]] = {
            stage: deque(maxlen=max(10, int(maxlen))) for stage in self.STAGES
        }

    def record(self, stage: str, value_ms: float) -> None:
        val = max(0.0, float(value_ms))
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
    }

    def __init__(self, prefs_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._path = Path(prefs_path) if prefs_path is not None else None
        self._entries: dict[str, str] = dict(self.DEFAULT_ENTRIES)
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
            self._save()
            return dict(self._entries)

    def remove_entry(self, term: str) -> bool:
        t = (term or "").strip().lower()
        with self._lock:
            match = next((k for k in self._entries if k.lower() == t), None)
            if match is None:
                return False
            del self._entries[match]
            self._save()
            return True

    def list_entries(self) -> dict[str, str]:
        with self._lock:
            return dict(self._entries)

    def apply(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            items = sorted(self._entries.items(), key=lambda kv: len(kv[0]), reverse=True)
        out = text
        for term, spoken in items:
            pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", flags=re.IGNORECASE)
            out = pattern.sub(spoken, out)
        return out


class SemanticTurnDetector:
    """Combines acoustic silence duration with linguistic cues to detect end-of-turn vs thinking pauses."""

    _HESITATION_TAILS: tuple[str, ...] = (
        "eh", "emm", "em", "este", "o sea", "pero", "y", "porque", "entonces",
        "además", "ademas", "bueno", "pues", "digamos", "um", "uh", "and", "but", "because", "so",
    )
    _SENSITIVITY_WAIT_MS: dict[str, tuple[float, float]] = {
        "high": (380.0, 1450.0),
        "balanced": (650.0, 1800.0),
        "low": (1050.0, 2400.0),
    }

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
        clean = (transcript or "").strip()
        sil = max(0.0, float(silence_ms))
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
        r"^(?:hola|buenos d[ií]as|buenas tardes|buenas noches|qu[eé] tal|hey jarvis)\b",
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

    def record(self, text: str, *, now: float | None = None) -> None:
        norm = self._normalize(text)
        if not norm:
            return
        ts = now if now is not None else time.monotonic()
        with self._lock:
            self._recent.append((ts, norm))
            if self.is_greeting(text):
                self._last_greeting_ts = ts
