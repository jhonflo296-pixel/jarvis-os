"""Pure, typed helpers for v127 Skydive live-session safeguards and UX.

This module is intentionally standalone and side-effect free so it can be
integrated into the live voice/vision loop without modifying protected paths.
"""

from __future__ import annotations

import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Literal

RiskTier = Literal["low", "elevated", "critical"]
Language = Literal["es", "en"]

_STOP_WORDS: tuple[str, ...] = (
    "stop",
    "para",
    "deten",
    "cancela",
    "cancel",
    "espera",
    "wait",
    "pausa",
    "pause",
    "alto",
    "abort",
    "aborta",
    "hold on",
    "freeze",
    "basta",
)

_WAKE_OR_DIRECT_PREFIXES: tuple[str, ...] = (
    "jarvis",
    "oye",
    "hey",
    "ok",
    "okay",
    "por favor",
    "please",
    "mira",
    "look",
    "dime",
    "tell me",
    "haz",
    "do ",
    "abre",
    "open",
    "cierra",
    "close",
    "busca",
    "search",
    "cambia",
    "change",
    "corrige",
    "correct",
    "mejor",
    "actually",
    "no,",
    "no ",
    "en lugar de",
    "instead",
    "usa ",
    "use ",
    "muestra",
    "show",
)

_QUESTION_STARTERS: tuple[str, ...] = (
    "que",
    "como",
    "cuando",
    "donde",
    "por que",
    "cual",
    "cuanto",
    "quien",
    "puedes",
    "podrias",
    "what",
    "how",
    "when",
    "where",
    "why",
    "which",
    "who",
    "can you",
    "could you",
    "is ",
    "are ",
    "does ",
    "did ",
)

_CHATTER_FILLERS: tuple[str, ...] = (
    "ja",
    "jaja",
    "jajaja",
    "haha",
    "hahaha",
    "mmm",
    "mm",
    "hmm",
    "eh",
    "um",
    "uh",
    "ah",
    "oh",
    "uff",
    "ajá",
    "aja",
    "sip",
    "yep",
    "yeah",
    "vale",
    "bueno",
    "gracias a dios",
    "salud",
    "bless you",
)

_IRREVERSIBLE_CATEGORIES: dict[str, tuple[re.Pattern[str], ...]] = {
    "send_communication": (
        re.compile(
            r"\b(?:enviar|envia|mandar|manda|responder|send|reply|forward|reenviar)\b"
            r"(?:.{0,28})\b(?:correo|email|mail|mensaje|message|dm|whatsapp|telegram|sms|slack|carta)\b"
        ),
        re.compile(r"\bsend_email\b|\bsend_message\b|\bsend_dm\b"),
    ),
    "permanent_delete": (
        re.compile(
            r"\b(?:borrar|borra|eliminar|elimina|suprimir|delete|remove|erase|purge|wipe|drop)\b"
            r"(?:.{0,28})\b(?:permanentemente|permanently|definitivamente|para siempre|forever|todo|all|archivos|files|carpeta|folder|base de datos|database|cuenta|account|papelera|trash)\b"
        ),
        re.compile(r"\brm\s+-rf\b|\bshred\b|\btruncate\b|\bpermanent_delete\b"),
    ),
    "financial_transaction": (
        re.compile(
            r"\b(?:pagar|paga|pago|comprar|compra|transferir|transfiere|suscribir|pay|purchase|buy|checkout|transfer|charge|wire)\b"
            r"(?:.{0,28})\b(?:tarjeta|card|banco|bank|dinero|money|dolar|dolares|dollar|dollars|euro|euros|orden|order|suscripcion|subscription|factura|invoice|\$|\€|\b\d+)\b"
        ),
        re.compile(r"\bplace_order\b|\bexecute_payment\b|\bcomplete_purchase\b"),
    ),
    "publish_or_upload": (
        re.compile(
            r"\b(?:publicar|publica|subir|sube|postear|postea|deploy|desplegar|publish|upload|post|release)\b"
            r"(?:.{0,28})\b(?:publico|public|produccion|production|youtube|instagram|tiktok|twitter|x|linkedin|github|sitio|site|web|video|post|repo|rama|branch)\b"
        ),
        re.compile(r"\bgit\s+push\b|\bpublish_post\b|\bupload_video\b"),
    ),
    "session_or_format": (
        re.compile(
            r"\b(?:cerrar\s+sesion|cierra\s+sesion|log\s*out|sign\s*out|formatear|formatea|format\s+(?:disk|drive|partition|disco|unidad)|factory\s+reset|restablecer\s+de\s+fabrica|reiniciar\s+de\s+fabrica)\b"
        ),
        re.compile(r"\bformat_drive\b|\blogout_session\b|\bfactory_reset\b"),
    ),
}

_ELEVATED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:editar|edita|modificar|modifica|mover|mueve|renombrar|renombra|instalar|instala|desinstalar|guardar|guarda|sobreescribir|edit|modify|move|rename|install|uninstall|save|overwrite|update|write_file|edit_file)\b"
    ),
    re.compile(
        r"\b(?:cerrar|cierra|close|abrir|abre|open)\b(?:.{0,24})\b(?:ventana|window|pestana|tab|app|aplicacion|configuracion|settings)\b"
    ),
)

_READONLY_GUARD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:leer|lee|ver|mira|mostrar|muestra|listar|lista|buscar|busca|explicar|explica|resumir|resume|revisar|revisa|draft|borrador|preview|vista previa|read|view|show|list|search|explain|summarize|review|check|inspect)\b"
    ),
)

_AFFIRMATIVE_CONFIRMATIONS: tuple[str, ...] = (
    "si",
    "yes",
    "confirmo",
    "confirmar",
    "confirm",
    "adelante",
    "procede",
    "proceed",
    "hazlo",
    "do it",
    "go ahead",
    "autorizo",
    "approve",
    "ok confirmo",
)

_NEGATIVE_CONFIRMATIONS: tuple[str, ...] = (
    "no",
    "cancela",
    "cancel",
    "deten",
    "stop",
    "abort",
    "aborta",
    "no gracias",
    "mejor no",
    "dont",
    "do not",
)


def _normalize_text(text: str) -> str:
    """Lowercase, strip accents/diacritics, and collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = without_accents.lower().strip()
    return re.sub(r"\s+", " ", lowered)


def contains_stop_word(transcript: str) -> bool:
    """Return True if transcript contains an explicit stop/interrupt command."""
    normalized = _normalize_text(transcript)
    if not normalized:
        return False
    for word in _STOP_WORDS:
        pattern = r"\b" + re.escape(word) + r"\b"
        if re.search(pattern, normalized):
            return True
    return False


def should_ignore_background_chatter(
    transcript: str,
    *,
    multistep_active: bool,
    confidence: float | None = None,
    min_confidence: float = 0.45,
) -> bool:
    """Decide whether an utterance should be ignored as background chatter.

    During an active multi-step task, ambient/irrelevant speech is ignored while
    preserving stop words, direct commands, corrections, and questions.
    When no multi-step task is active, only empty/filler noise is ignored.
    """
    raw = (transcript or "").strip()
    normalized = _normalize_text(raw)
    if not normalized:
        return True

    # Always preserve stop words regardless of confidence or task state.
    if contains_stop_word(normalized):
        return False

    # Preserve questions immediately.
    if "?" in raw or "¿" in raw:
        return False
    if any(normalized.startswith(starter) for starter in _QUESTION_STARTERS):
        return False

    # Pure filler sounds are chatter in any mode.
    cleaned_alpha = re.sub(r"[^a-z0-9\s]", "", normalized).strip()
    if not cleaned_alpha or cleaned_alpha in _CHATTER_FILLERS:
        return True

    # If not in an active multi-step task, avoid over-filtering normal speech.
    if not multistep_active:
        return False

    # Direct wake words, commands, or corrections pass through.
    if any(normalized.startswith(prefix) for prefix in _WAKE_OR_DIRECT_PREFIXES):
        return False

    # Low-confidence non-direct speech during an active task is likely ambient noise.
    if confidence is not None and confidence < min_confidence:
        return True

    # Very short non-command fragments (1 word) during active execution are chatter.
    tokens = cleaned_alpha.split()
    if len(tokens) <= 1:
        return True

    # Otherwise, ignore side-talk unless it references an action/task cue.
    if is_irreversible_action(normalized):
        return False
    if any(pattern.search(normalized) for pattern in _ELEVATED_PATTERNS):
        return False

    return True


def _matched_irreversible_category(text: str) -> str | None:
    normalized = _normalize_text(text)
    if not normalized:
        return None
    # Explicit read-only / preview / draft phrases without final commit avoid false positives.
    if re.search(
        r"\b(?:solo\s+borrador|como\s+borrador|only\s+draft|as\s+a\s+draft|sin\s+enviar|without\s+sending|preview|vista\s+previa|no\s+borres|don't\s+delete|do\s+not\s+delete)\b",
        normalized,
    ):
        return None
    for category, patterns in _IRREVERSIBLE_CATEGORIES.items():
        if any(pattern.search(normalized) for pattern in patterns):
            return category
    return None


def is_irreversible_action(action: str) -> bool:
    """Return True if the described action is irreversible/critical."""
    return _matched_irreversible_category(action) is not None


def classify_action_risk_tier(action: str) -> RiskTier:
    """Stage-1 fast risk classifier: ``low`` | ``elevated`` | ``critical``."""
    normalized = _normalize_text(action)
    if not normalized:
        return "low"
    if _matched_irreversible_category(normalized) is not None:
        return "critical"
    if any(pattern.search(normalized) for pattern in _ELEVATED_PATTERNS):
        return "elevated"
    if any(pattern.search(normalized) for pattern in _READONLY_GUARD_PATTERNS):
        return "low"
    return "low"


@dataclass(frozen=True)
class RiskProbeResult:
    """Result from Stage-1 ``FastRiskProbe``."""

    action: str
    tier: RiskTier
    requires_stage2: bool
    category: str | None = None
    reason: str = ""


class FastRiskProbe:
    """Two-stage fast risk probe.

    Stage 1 classifies every action synchronously in O(patterns) time.
    Only ``elevated`` or ``critical`` actions are routed to Stage 2
    reasoning/confirmation.
    """

    def probe(self, action: str) -> RiskProbeResult:
        """Classify ``action`` in Stage 1 and indicate whether Stage 2 is required."""
        category = _matched_irreversible_category(action)
        tier = classify_action_risk_tier(action)
        if tier == "critical":
            return RiskProbeResult(
                action=action,
                tier="critical",
                requires_stage2=True,
                category=category,
                reason="Irreversible action requires Stage-2 review and explicit confirmation.",
            )
        if tier == "elevated":
            return RiskProbeResult(
                action=action,
                tier="elevated",
                requires_stage2=True,
                category="state_change",
                reason="State-modifying action routed to Stage-2 verification.",
            )
        return RiskProbeResult(
            action=action,
            tier="low",
            requires_stage2=False,
            category=None,
            reason="Low-risk action cleared by Stage 1.",
        )


@dataclass(frozen=True)
class GateDecision:
    """Decision returned by ``IrreversibleActionGate``."""

    allowed: bool
    requires_confirmation: bool
    action: str
    category: str | None
    prompt_es: str = ""
    prompt_en: str = ""


@dataclass
class IrreversibleActionGate:
    """Confirmation gate requiring explicit user approval for irreversible actions."""

    pending_action: str | None = None
    pending_category: str | None = None
    _approved_actions: set[str] = field(default_factory=set, repr=False)

    def evaluate(self, action: str) -> GateDecision:
        """Check whether ``action`` may execute immediately or needs confirmation."""
        category = _matched_irreversible_category(action)
        if category is None:
            return GateDecision(
                allowed=True,
                requires_confirmation=False,
                action=action,
                category=None,
            )

        norm = _normalize_text(action)
        if norm in self._approved_actions:
            self._approved_actions.discard(norm)
            if self.pending_action and _normalize_text(self.pending_action) == norm:
                self.pending_action = None
                self.pending_category = None
            return GateDecision(
                allowed=True,
                requires_confirmation=False,
                action=action,
                category=category,
            )

        self.pending_action = action
        self.pending_category = category
        return GateDecision(
            allowed=False,
            requires_confirmation=True,
            action=action,
            category=category,
            prompt_es=f"Acción irreversible ({category}): «{action}». ¿Confirmas que la ejecute?",
            prompt_en=f"Irreversible action ({category}): '{action}'. Do you confirm execution?",
        )

    def handle_confirmation_reply(self, reply: str) -> bool:
        """Resolve a pending action from user reply. Returns True if approved."""
        if not self.pending_action:
            return False
        norm = _normalize_text(reply)
        norm = re.sub(r"[^\w\s]", " ", norm)
        norm = re.sub(r"\s+", " ", norm).strip()
        if not norm:
            return False

        if any(norm == neg or norm.startswith(neg + " ") for neg in _NEGATIVE_CONFIRMATIONS):
            self.pending_action = None
            self.pending_category = None
            return False

        if any(norm == pos or norm.startswith(pos + " ") for pos in _AFFIRMATIVE_CONFIRMATIONS):
            self._approved_actions.add(_normalize_text(self.pending_action))
            return True

        return False


@dataclass(frozen=True)
class ZeroRetentionStatus:
    """UX status descriptor for zero-retention live screen & microphone feeds."""

    screen_active: bool = True
    mic_active: bool = True
    retained_on_disk: bool = False
    used_for_training: bool = False
    language: Language = "es"


def format_zero_retention_badge(status: ZeroRetentionStatus) -> str:
    """Format a concise ES/EN badge stating feeds are not retained or used for training."""
    if status.language == "en":
        feeds: list[str] = []
        if status.screen_active:
            feeds.append("screen")
        if status.mic_active:
            feeds.append("mic")
        feed_label = " & ".join(feeds) if feeds else "live feeds"
        if not status.retained_on_disk and not status.used_for_training:
            return f"Zero-retention: {feed_label} not saved or used for training"
        return f"Privacy notice: {feed_label} retention={status.retained_on_disk}, training={status.used_for_training}"

    feeds_es: list[str] = []
    if status.screen_active:
        feeds_es.append("pantalla")
    if status.mic_active:
        feeds_es.append("micrófono")
    feed_label_es = " y ".join(feeds_es) if feeds_es else "flujos en vivo"
    if not status.retained_on_disk and not status.used_for_training:
        return f"Cero retención: {feed_label_es} no se guardan ni se usan para entrenamiento"
    return (
        f"Aviso de privacidad: {feed_label_es} "
        f"retención={status.retained_on_disk}, entrenamiento={status.used_for_training}"
    )


class TemporalTickScheduler:
    """Lightweight drift-free 1 Hz (or custom interval) tick scheduler.

    Uses a monotonic clock so screen updates remain aligned to wall-clock
    intervals without cumulative drift.
    """

    def __init__(
        self,
        interval_seconds: float = 1.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.interval_seconds = float(interval_seconds)
        self._clock = clock
        self._origin: float | None = None
        self._last_emitted_index: int = -1

    def reset(self, *, now: float | None = None) -> None:
        """Reset scheduler origin to ``now`` (or current clock value)."""
        self._origin = self._clock() if now is None else float(now)
        self._last_emitted_index = -1

    def next_tick_delay(self, *, now: float | None = None) -> float:
        """Return seconds until the next aligned tick (>= 0.0)."""
        current = self._clock() if now is None else float(now)
        if self._origin is None:
            self._origin = current
            return self.interval_seconds
        elapsed = max(0.0, current - self._origin)
        next_index = math.floor(elapsed / self.interval_seconds) + 1
        target = self._origin + next_index * self.interval_seconds
        return max(0.0, target - current)

    def poll_due_tick(self, *, now: float | None = None) -> int | None:
        """Return the tick index if a new tick is due, otherwise ``None``.

        Prevents drift by indexing directly against ``(current - origin) / interval``.
        """
        current = self._clock() if now is None else float(now)
        if self._origin is None:
            self._origin = current
            self._last_emitted_index = 0
            return 0
        elapsed = max(0.0, current - self._origin)
        index = math.floor(elapsed / self.interval_seconds)
        if index > self._last_emitted_index:
            self._last_emitted_index = index
            return index
        return None
