"""JARVIS v6.3 Real-Time Adaptation, Tone Intelligence, Proactive Coordination, and Resilience Shield."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from jarvis.core.contracts import AuditEvent, RiskLevel, ToolSpec, VerificationResult
from jarvis.intelligence.cognitive_engine import CognitiveReasoningEngine
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

_POSITIVE_RE = re.compile(
    r"\b(bien|perfecto|excelente|genial|gracias|exacto|excelente\s+trabajo|as[ií]\s+s[ií]|bravo)\b",
    re.IGNORECASE,
)
_NEGATIVE_RE = re.compile(
    r"\b(mal|error|no\s+entiendes|otra\s+vez|incorrecto|corrige|no\s+transcribas|equivocado|lento|p[eé]simo)\b",
    re.IGNORECASE,
)
_EXPLICIT_REFUSAL_RE = re.compile(
    r"(?:^\s*no\s*[.!?,]?\s*$|"
    r"^\s*no[\s,]+(?:as[ií]|quiero|hagas|lo\s+hagas|me\s+gusta|sirve|funciona|es\s+eso|era\s+eso|gracias)\b|"
    r"\b(?:as[ií]\s+no|mejor\s+no|eso\s+no|ese\s+tema\s+no|no\s+quiero\s+eso|no\s+hagas\s+eso|no\s+me\s+gusta|no\s+sirve|no\s+es\s+as[ií]|cancela)\b)",
    re.IGNORECASE,
)
_NO_THANKS_RE = re.compile(r"\bno[\s,]+gracias\b", re.IGNORECASE)
_URGENT_RE = re.compile(
    r"\b(urgente|r[aá]pido|ya|inmediato|ahora\s+mismo|ap[uú]rate|al\s+grano|emergencia)\b",
    re.IGNORECASE,
)
_FRUSTRATED_RE = re.compile(
    r"\b(carajo|por\s+qu[eé]\s+eres\s+as[ií]|harto|molesto|frustr|no\s+funciona|no\s+entiendes|no\s+transcribas|otra\s+vez)\b",
    re.IGNORECASE,
)
_EXPLORATORY_RE = re.compile(
    r"\b(c[oó]mo\s+funciona|por\s+qu[eé]|explica|explora|analiza|compara|investiga|ideas|hip[oó]tesis)\b",
    re.IGNORECASE,
)
_TECH_RE = re.compile(
    r"\b(api|python|pytest|ruff|arquitectura|latencia|circuit|sql|token|causal|grafo|c[oó]digo)\b",
    re.IGNORECASE,
)
_ENTHUSIASTIC_RE = re.compile(
    r"\b(incre[ií]ble|genial|brutal|asombroso|s[uú]per|me\s+encanta|excelente)\b",
    re.IGNORECASE,
)


def _safe_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".rta_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


class EmotionalToneAdapter:
    """Detects explicit communication tone & style directives without simulating human emotions."""

    TONE_STYLE_MAP: dict[str, dict[str, str]] = {
        "frustrado": {
            "brevity": "concise",
            "recommended_mood": "empatica",
            "tone_directive": "Responde con calma, ve directo a la solución técnica verificable sin rodeos ni tecnicismos innecesarios.",
        },
        "urgente": {
            "brevity": "concise",
            "recommended_mood": "seria",
            "tone_directive": "Prioriza acción inmediata y resumen ejecutivo en 1-3 frases claras.",
        },
        "tecnico": {
            "brevity": "structured",
            "recommended_mood": "seria",
            "tone_directive": "Usa precisión técnica, rutas/métricas exactas y pasos verificables.",
        },
        "exploratorio": {
            "brevity": "detailed",
            "recommended_mood": "natural_expresiva",
            "tone_directive": "Ofrece análisis estructurado, alternativas y relaciones causales claras.",
        },
        "entusiasta": {
            "brevity": "balanced",
            "recommended_mood": "alegre",
            "tone_directive": "Mantén tono ágil, constructivo y orientado al siguiente hito concreto.",
        },
        "neutral": {
            "brevity": "balanced",
            "recommended_mood": "natural_expresiva",
            "tone_directive": "Comunicación clara, directa y útil en español.",
        },
    }

    @classmethod
    def analyze(cls, text: str) -> dict[str, Any]:
        clean = (text or "").strip()
        low = clean.lower()

        tone = "neutral"
        if _FRUSTRATED_RE.search(clean):
            tone = "frustrado"
        elif _URGENT_RE.search(clean):
            tone = "urgente"
        elif _ENTHUSIASTIC_RE.search(clean):
            tone = "entusiasta"
        elif _EXPLORATORY_RE.search(clean):
            tone = "exploratorio"
        elif _TECH_RE.search(clean):
            tone = "tecnico"

        style = dict(cls.TONE_STYLE_MAP[tone])
        directives: dict[str, str] = {}

        if any(w in low for w in ("breve", "resumen", "corto", "al grano", "rápido", "rapido")):
            style["brevity"] = "concise"
            directives["brevity"] = "concise"
        elif any(w in low for w in ("detallado", "profundo", "paso a paso", "extenso")):
            style["brevity"] = "detailed"
            directives["brevity"] = "detailed"

        if "solo en español" in low or "en español" in low or "en espanol" in low:
            directives["language"] = "es_strict"
            style["language"] = "es"
        if "no transcribas" in low:
            directives["speech_output_mode"] = "direct_spanish_no_meta"

        return {
            "tone": tone,
            "response_style": style,
            "explicit_directives": directives,
        }


class ResilienceGuard:
    """Monitors prompt injections, per-tool circuit breakers, and rate abuse deterministically."""

    NON_FAULT_STATUSES: frozenset[str] = frozenset(
        {
            "stopped",
            "stopped_by_user",
            "paused",
            "cancelled",
            "canceled",
            "yielded_to_user",
            "interrupted",
            "awaiting_user_input",
            "uncertain",
            "needs_clarification",
            "stale_target",
            "blocked",
            "privacy_blocked",
            "screen_disabled",
            "not_found",
            "verification_required",
            "busy",
            "deferred",
            "skipped",
        }
    )

    _NON_FAULT_ERROR_MARKERS: tuple[str, ...] = (
        "orden local en ejecución",
        "orden local en ejecucion",
        "stop activo",
        "en pausa",
        "detenido",
        "detenida",
        "cancelad",
        "cedido al usuario",
        "tiempo de espera",
    )

    # Interactive canvas/desktop/guidance tools should only trip circuits on hard crashes,
    # never on partial strokes, mid-task stops, or UI localization misses.
    INTERACTIVE_TOOLS: frozenset[str] = frozenset(
        {
            "draw_on_canvas",
            "guide_on_screen",
            "find_on_screen",
            "interact_with_screen",
            "operate_desktop_app",
            "operate_screen_and_web",
        }
    )

    @classmethod
    def should_count_as_circuit_failure(cls, tool_name: str, res: Any) -> bool:
        """Returns True only when a tool outcome represents a genuine fault that should trip a circuit."""
        if not isinstance(res, dict):
            return False
        if res.get("circuit_open"):
            return False
        ok = bool(res.get("ok", True))
        err_raw = str(res.get("error") or "").strip()
        if ok and not err_raw:
            return False
        if res.get("cancelled") or res.get("blocked") or res.get("stopped"):
            return False
        status = str(res.get("status") or "").strip().lower()
        if status in cls.NON_FAULT_STATUSES:
            return False
        err_low = err_raw.lower()
        if err_low and any(marker in err_low for marker in cls._NON_FAULT_ERROR_MARKERS):
            return False
        if (tool_name or "").strip() in cls.INTERACTIVE_TOOLS:
            # Interactive tools only trip on explicit unhandled exception markers, never partial UI states.
            return bool(res.get("unhandled_exception") or res.get("fatal_error"))
        return True

    def reset_circuit(self, tool_name: str | None = None) -> None:
        """Clears a specific tool circuit breaker, or all tracked circuits when ``tool_name`` is None."""
        with self._lock:
            if tool_name is None:
                self._circuits.clear()
                return
            name = (tool_name or "").strip()
            self._circuits.pop(name, None)

    def __init__(
        self,
        *,
        audit: Any = None,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
    ) -> None:
        self._audit = audit
        self.failure_threshold = max(1, _safe_int(failure_threshold, 3))
        self.cooldown_seconds = max(0.05, _safe_float(cooldown_seconds, 30.0))
        self._lock = threading.RLock()
        self._injection_hits: int = 0
        self._quarantined_events: deque[dict[str, Any]] = deque(maxlen=50)
        self._circuits: dict[str, dict[str, Any]] = {}
        self._rate_windows: dict[str, deque[float]] = {}
        self._total_failures: int = 0
        self._rate_limited_count: int = 0

    def inspect_input(self, text: str, *, source: str = "unknown") -> dict[str, Any]:
        clean = redact_secrets((text or "").strip())
        hits = PromptInjectionGuard.detect(clean)
        if not hits:
            return {
                "ok": True,
                "quarantined": False,
                "patterns_matched": [],
                "wrapped_text": clean,
            }

        wrapped = PromptInjectionGuard.wrap_untrusted(source, clean)
        with self._lock:
            self._injection_hits += 1
            self._quarantined_events.append(
                {
                    "source": source,
                    "patterns": list(hits),
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )
        if self._audit is not None:
            try:
                self._audit.record(
                    AuditEvent(
                        category="resilience_shield",
                        action="prompt_injection_quarantined",
                        risk_level=RiskLevel.R1,
                        decision="quarantined",
                        actor=source,
                        details={"patterns": hits, "preview": clean[:120]},
                    )
                )
            except Exception:
                pass
        return {
            "ok": True,
            "quarantined": True,
            "patterns_matched": hits,
            "wrapped_text": wrapped,
        }

    def record_tool_outcome(self, tool_name: str, ok: bool, *, error: str = "") -> dict[str, Any]:
        name = (tool_name or "unknown").strip()
        now = time.monotonic()
        with self._lock:
            entry = self._circuits.setdefault(
                name,
                {
                    "consecutive_failures": 0,
                    "total_calls": 0,
                    "total_failures": 0,
                    "open_until": 0.0,
                    "last_error": "",
                },
            )
            entry["total_calls"] = int(entry["total_calls"]) + 1
            if ok:
                entry["consecutive_failures"] = 0
                entry["open_until"] = 0.0
                entry["last_error"] = ""
            else:
                self._total_failures += 1
                entry["total_failures"] = int(entry["total_failures"]) + 1
                entry["consecutive_failures"] = int(entry["consecutive_failures"]) + 1
                entry["last_error"] = redact_secrets(error)[:160]
                if entry["consecutive_failures"] >= self.failure_threshold:
                    entry["open_until"] = now + self.cooldown_seconds
            is_open = float(entry["open_until"]) > now
            return {
                "tool_name": name,
                "circuit_open": is_open,
                "consecutive_failures": entry["consecutive_failures"],
                "open_remaining_s": round(max(0.0, float(entry["open_until"]) - now), 2),
            }

    def is_circuit_open(self, tool_name: str) -> bool:
        name = (tool_name or "").strip()
        now = time.monotonic()
        with self._lock:
            entry = self._circuits.get(name)
            if not entry:
                return False
            open_until = float(entry.get("open_until") or 0.0)
            if open_until <= 0.0:
                return False
            if now >= open_until:
                entry["open_until"] = 0.0
                entry["consecutive_failures"] = 0
                return False
            return True

    def check_rate_limit(
        self,
        actor: str,
        *,
        max_events: int = 30,
        window_s: float = 10.0,
    ) -> dict[str, Any]:
        key = (actor or "anonymous").strip().lower() or "anonymous"
        now = time.monotonic()
        limit = max(1, _safe_int(max_events, 30))
        win = max(0.5, _safe_float(window_s, 10.0))
        with self._lock:
            q = self._rate_windows.setdefault(key, deque())
            cutoff = now - win
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= limit:
                self._rate_limited_count += 1
                return {
                    "allowed": False,
                    "actor": key,
                    "events_in_window": len(q),
                    "max_events": limit,
                    "window_s": win,
                }
            q.append(now)
            return {
                "allowed": True,
                "actor": key,
                "events_in_window": len(q),
                "max_events": limit,
                "window_s": win,
            }

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            open_circuits = [
                name
                for name, meta in self._circuits.items()
                if float(meta.get("open_until") or 0.0) > now
            ]
            return {
                "injection_hits": self._injection_hits,
                "open_circuits": sorted(open_circuits),
                "tracked_tools": len(self._circuits),
                "total_failures": self._total_failures,
                "rate_limited_count": self._rate_limited_count,
                "recent_quarantined_sources": list(self._quarantined_events)[-5:],
            }


class ProactiveAnticipationCoordinator:
    """Rate-limited, Bayesian-ranked, non-intrusive wrapper over CognitiveReasoningEngine.anticipate_needs."""

    def __init__(self, *, event_bus: Any = None, cooldown_s: float = 45.0) -> None:
        self._engine = CognitiveReasoningEngine()
        self._event_bus = event_bus
        self.cooldown_s = max(0.0, _safe_float(cooldown_s, 45.0))
        self._lock = threading.RLock()
        self._last_emitted: dict[str, float] = {}
        self._feedback_counts: dict[str, list[int]] = {}
        self._emitted_count: int = 0
        self._suppressed_count: int = 0

    def record_proposal_feedback(self, proposal_id: str, accepted: bool) -> dict[str, Any]:
        pid = (proposal_id or "").strip()
        if not pid:
            return {"ok": False, "error": "proposal_id requerido"}
        with self._lock:
            acc, total = self._feedback_counts.get(pid, [0, 0])
            if accepted:
                acc += 1
            total += 1
            self._feedback_counts[pid] = [acc, total]
            posterior = round((acc + 2.0) / (total + 4.0), 3)
            return {
                "ok": True,
                "proposal_id": pid,
                "accepted": acc,
                "total": total,
                "bayesian_acceptance": posterior,
            }

    def evaluate(
        self,
        context: dict[str, Any],
        *,
        cooldown_s: float | None = None,
        min_relevance: float = 0.0,
    ) -> dict[str, Any]:
        safe_ctx = context if isinstance(context, dict) else {}
        with self._lock:
            fb_snapshot = {k: (v[0], v[1]) for k, v in self._feedback_counts.items()}
        raw = self._engine.anticipate_needs(safe_ctx, feedback_stats=fb_snapshot)
        eff_cooldown = self.cooldown_s if cooldown_s is None else max(0.0, _safe_float(cooldown_s, self.cooldown_s))
        eff_min_rel = max(0.0, _safe_float(min_relevance, 0.0))
        now = time.monotonic()
        fresh: list[dict[str, Any]] = []
        suppressed = 0

        with self._lock:
            for prop in raw.get("proposals", []):
                if _safe_float(prop.get("relevance_score", 1.0), 1.0) < eff_min_rel:
                    suppressed += 1
                    continue
                sig = f"{prop.get('id', 'prop')}:{prop.get('recommended_tool', '')}"
                last_ts = self._last_emitted.get(sig)
                if last_ts is not None and (now - last_ts) < eff_cooldown:
                    suppressed += 1
                    continue
                self._last_emitted[sig] = now
                enforced = {
                    **prop,
                    "kind": "proposal_only",
                    "authorized": False,
                    "auto_execute": False,
                    "requires_explicit_approval": True,
                }
                fresh.append(enforced)
            self._emitted_count += len(fresh)
            self._suppressed_count += suppressed

        if fresh and self._event_bus is not None:
            try:
                self._event_bus.publish(
                    "agent.proactive_suggestion",
                    {
                        "count": len(fresh),
                        "proposals": fresh,
                        "authorized": False,
                        "auto_execute": False,
                        "requires_explicit_approval": True,
                    },
                )
            except Exception:
                pass

        return {
            "ok": True,
            "emitted_count": len(fresh),
            "suppressed_count": suppressed,
            "proposals": fresh,
            "authorized": False,
            "auto_execute": False,
            "requires_explicit_approval": True,
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "cooldown_s": self.cooldown_s,
                "emitted_count": self._emitted_count,
                "suppressed_count": self._suppressed_count,
                "feedback_tracked": len(self._feedback_counts),
            }


class RealtimeAdaptationEngine:
    """
    Coordinates live behavioral learning, tone adaptation, non-intrusive anticipation,
    and resilience monitoring across voice, chat, and API turns.
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        adaptive_learner: Any = None,
        learning: Any = None,
        hermes: Any = None,
        voice: Any = None,
        event_bus: Any = None,
        audit: Any = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "realtime_adaptation_state.json"
        self.adaptive_learner = adaptive_learner
        self.learning = learning
        self.hermes = hermes
        self.voice = voice
        self.event_bus = event_bus
        self.audit = audit
        self.tone_adapter = EmotionalToneAdapter()
        self.resilience = ResilienceGuard(audit=audit)
        self.proactive = ProactiveAnticipationCoordinator(event_bus=event_bus)
        self._lock = threading.RLock()
        self._state: dict[str, Any] = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "interactions_observed": 0,
            "tone_counts": {},
            "positive_feedback_count": 0,
            "negative_feedback_count": 0,
            "last_tone": "neutral",
            "last_style": EmotionalToneAdapter.TONE_STYLE_MAP["neutral"],
            "user_locked_mood": False,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    default_state["interactions_observed"] = max(0, _safe_int(loaded.get("interactions_observed"), 0))
                    default_state["tone_counts"] = (
                        {str(k): max(0, _safe_int(v, 0)) for k, v in loaded["tone_counts"].items()}
                        if isinstance(loaded.get("tone_counts"), dict)
                        else {}
                    )
                    default_state["positive_feedback_count"] = max(0, _safe_int(loaded.get("positive_feedback_count"), 0))
                    default_state["negative_feedback_count"] = max(0, _safe_int(loaded.get("negative_feedback_count"), 0))
                    default_state["last_tone"] = str(loaded.get("last_tone") or "neutral")
                    default_state["last_style"] = (
                        dict(loaded["last_style"])
                        if isinstance(loaded.get("last_style"), dict)
                        else dict(EmotionalToneAdapter.TONE_STYLE_MAP["neutral"])
                    )
                    default_state["user_locked_mood"] = bool(loaded.get("user_locked_mood", False))
                    if loaded.get("updated_at"):
                        default_state["updated_at"] = str(loaded["updated_at"])
            except Exception:
                pass
        return default_state

    def _save_state(self) -> None:
        try:
            self._state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _atomic_write_json(self.state_path, self._state)
        except Exception:
            pass

    @staticmethod
    def _detect_feedback_polarity(text: str) -> tuple[str, float | None]:
        raw = text or ""
        pos = bool(_POSITIVE_RE.search(raw)) and not bool(_NO_THANKS_RE.search(raw))
        neg = bool(_NEGATIVE_RE.search(raw) or _EXPLICIT_REFUSAL_RE.search(raw))
        if neg and not pos:
            return "negative", -0.75
        if pos and not neg:
            return "positive", 0.85
        if neg and pos:
            return "mixed", -0.2
        return "neutral", None

    def set_user_locked_mood(self, locked: bool) -> None:
        with self._lock:
            self._state["user_locked_mood"] = bool(locked)
            self._save_state()

    def observe_interaction(
        self,
        text: str,
        *,
        channel: str = "voice",
        domain: str = "general",
        active_strategy: str = "default",
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = (text or "").strip()
        if not clean:
            return {"ok": False, "error": "Texto de interacción vacío."}

        rate_res = self.resilience.check_rate_limit(channel)
        if not rate_res["allowed"]:
            return {
                "ok": False,
                "rate_limited": True,
                "error": f"Límite de frecuencia excedido para canal '{channel}'.",
                "resilience_quarantined": False,
            }

        shield = self.resilience.inspect_input(clean, source=channel)
        if shield["quarantined"]:
            return {
                "ok": True,
                "channel": channel,
                "resilience_quarantined": True,
                "patterns_matched": shield["patterns_matched"],
                "wrapped_text": shield["wrapped_text"],
                "tone": "neutral",
                "feedback_polarity": "neutral",
                "reward_applied": None,
                "preferences_updated": [],
            }

        analysis = self.tone_adapter.analyze(clean)
        tone = analysis["tone"]
        response_style = analysis["response_style"]
        directives: dict[str, str] = analysis["explicit_directives"]
        polarity, reward = self._detect_feedback_polarity(clean)

        reward_res: dict[str, Any] | None = None
        if reward is not None and self.adaptive_learner is not None:
            try:
                reward_res = self.adaptive_learner.record_reward(
                    domain=domain or "general",
                    strategy=active_strategy or "default",
                    reward=reward,
                )
            except Exception:
                reward_res = None

        prefs_updated: list[str] = []
        user_profile = getattr(self.hermes, "profile", None) or getattr(self.hermes, "user_profile", None)
        if user_profile is not None and directives:
            for k, v in directives.items():
                try:
                    upd = user_profile.update_trait(
                        "preferences",
                        k,
                        v,
                        source=f"realtime_{channel}",
                    )
                    if upd.get("ok"):
                        prefs_updated.append(f"{k}={v}")
                except Exception:
                    pass

        if (polarity == "negative" or directives) and self.learning is not None:
            try:
                topic = f"Preferencia en tiempo real ({channel})"
                summary = redact_secrets(clean)[:180]
                self.learning.learn(
                    topic=topic,
                    knowledge=summary,
                    category="preferencia",
                    source=f"realtime_{channel}",
                    confidence=0.88,
                    tags=[channel, tone, polarity],
                )
            except Exception:
                pass

        mood_applied: str | None = None
        with self._lock:
            locked = bool(self._state.get("user_locked_mood", False))
            self._state["interactions_observed"] = int(self._state.get("interactions_observed", 0)) + 1
            tc = self._state.setdefault("tone_counts", {})
            tc[tone] = int(tc.get(tone, 0)) + 1
            if polarity == "positive":
                self._state["positive_feedback_count"] = int(self._state.get("positive_feedback_count", 0)) + 1
            elif polarity in ("negative", "mixed"):
                self._state["negative_feedback_count"] = int(self._state.get("negative_feedback_count", 0)) + 1
            self._state["last_tone"] = tone
            self._state["last_style"] = response_style

            if not locked and self.voice is not None and hasattr(self.voice, "set_mood") and tone != "neutral":
                try:
                    mood_applied = self.voice.set_mood(response_style["recommended_mood"])
                except Exception:
                    mood_applied = None
            self._save_state()

        proactive_out: dict[str, Any] | None = None
        if isinstance(context, dict) and context:
            proactive_out = self.proactive.evaluate(context)

        result = {
            "ok": True,
            "channel": channel,
            "tone": tone,
            "feedback_polarity": polarity,
            "reward_applied": reward_res,
            "response_style": response_style,
            "mood_applied": mood_applied,
            "preferences_updated": prefs_updated,
            "proactive_suggestions": proactive_out,
            "resilience_quarantined": False,
        }
        if self.event_bus is not None:
            try:
                self.event_bus.publish(
                    "agent.realtime_adaptation",
                    {
                        "channel": channel,
                        "tone": tone,
                        "feedback_polarity": polarity,
                        "preferences_updated": prefs_updated,
                        "mood_applied": mood_applied,
                    },
                )
            except Exception:
                pass
        return result

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "interactions_observed": int(self._state.get("interactions_observed", 0)),
                "tone_counts": dict(self._state.get("tone_counts", {})),
                "positive_feedback_count": int(self._state.get("positive_feedback_count", 0)),
                "negative_feedback_count": int(self._state.get("negative_feedback_count", 0)),
                "last_tone": self._state.get("last_tone", "neutral"),
                "last_style": dict(self._state.get("last_style", {})),
                "user_locked_mood": bool(self._state.get("user_locked_mood", False)),
                "proactive": self.proactive.stats(),
                "resilience": self.resilience.snapshot(),
                "updated_at": self._state.get("updated_at"),
            }


def register_realtime_adaptation_tools(
    registry: InMemoryToolRegistry,
    *,
    engine: RealtimeAdaptationEngine,
) -> RealtimeAdaptationEngine:
    def _handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower()
        if act == "observe":
            return engine.observe_interaction(
                str(args.get("text") or ""),
                channel=str(args.get("channel") or "tool"),
                domain=str(args.get("domain") or "general"),
                active_strategy=str(args.get("active_strategy") or "default"),
                context=args.get("context") if isinstance(args.get("context"), dict) else None,
            )
        if act == "proactive_check":
            ctx = args.get("context") if isinstance(args.get("context"), dict) else {}
            cooldown = args.get("cooldown_s")
            cd_val = _safe_float(cooldown, engine.proactive.cooldown_s) if cooldown is not None else None
            return engine.proactive.evaluate(ctx, cooldown_s=cd_val)
        if act == "resilience_inspect":
            txt = str(args.get("text") or "")
            insp = engine.resilience.inspect_input(txt, source=str(args.get("channel") or "tool")) if txt else None
            return {"ok": True, "inspection": insp, "snapshot": engine.resilience.snapshot()}
        if act == "status":
            return engine.status()
        return {"ok": False, "error": f"Acción no soportada: {act}"}

    def _verify(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="realtime_adaptation_verified",
            evidence={"ok": ok, "tone": (out or {}).get("tone"), "quarantined": (out or {}).get("resilience_quarantined")},
        )

    registry.register(
        ToolSpec(
            name="realtime_behavior_adaptation",
            description=(
                "Adaptación conductual y de tono en tiempo real (v6.3): observa feedback explícito "
                "hacia RL/perfil Hermes, coordina sugerencias proactivas no autorizadas por defecto y "
                "audita la resiliencia frente a inyecciones o fallos repetidos."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="realtime_adaptation_verified",
            parameters_schema={
                "action": "string",
                "text": "string",
                "channel": "string",
                "domain": "string",
                "active_strategy": "string",
                "context": "object",
                "cooldown_s": "number",
            },
        ),
        _handler,
        _verify,
    )
    return engine
