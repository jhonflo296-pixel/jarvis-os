"""Skydive v139 deterministic ES/EN voice router for the three v132 bridges.

Pure, zero-LLM regex/rule router connecting natural Spanish and English voice
utterances to:
- :class:`jarvis.core.skydive_v132_triggers.LiveHandsFreeCoordinator`
- :class:`jarvis.core.skydive_v132_media.LiveMediaAssist` (``VideoScrubSession``
  and ``QuickScreenClipAttachmentPlan``)
- :class:`jarvis.core.skydive_v132_room.LiveRoomAwareness`

Returns ``None`` for normal or unrelated utterances to guarantee zero false
positives in passive listening.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from jarvis.core.skydive_v128 import (
    PendingActionTriggerBinding,
    QuickScreenClipAttachmentPlan,
    VideoScrubSession,
)
from jarvis.core.skydive_v132_media import LiveMediaAssist
from jarvis.core.skydive_v132_room import (
    ChecklistOverlay,
    LiveRoomAwareness,
    WebcamChecklistResult,
)
from jarvis.core.skydive_v132_triggers import (
    LiveHandsFreeCoordinator,
    TriggerKind,
)

__all__ = [
    "VoiceBridgeIntent",
    "VoiceBridgeLanguage",
    "VoiceBridgeRouteResult",
    "SkydiveVoiceBridgeRouter",
]

VoiceBridgeIntent = Literal[
    "hands_free_arm",
    "video_scrub",
    "quick_clip",
    "webcam_checklist",
]
VoiceBridgeLanguage = Literal["es", "en"]
TriggerCallback = Callable[[PendingActionTriggerBinding], Any]


@dataclass(frozen=True)
class VoiceBridgeRouteResult:
    """Typed outcome of routing a voice utterance to a v132 bridge."""

    intent: VoiceBridgeIntent
    raw_text: str
    language: VoiceBridgeLanguage
    trigger_kind: TriggerKind | None = None
    action_description: str | None = None
    binding: PendingActionTriggerBinding | None = None
    scrub_session: VideoScrubSession | None = None
    scrub_target: str | None = None
    clip_plan: QuickScreenClipAttachmentPlan | None = None
    clip_valid: bool | None = None
    clip_error: str | None = None
    clip_duration_s: float | None = None
    checklist_title: str | None = None
    checklist_result: WebcamChecklistResult | None = None


def _fold_with_map(text: str) -> tuple[str, list[int]]:
    """Lowercase and strip Unicode diacritics while tracking original char offsets."""
    folded_chars: list[str] = []
    index_map: list[int] = []
    for idx, ch in enumerate(text):
        lower = ch.lower()
        decomposed = unicodedata.normalize("NFKD", lower)
        for dch in decomposed:
            if unicodedata.category(dch) != "Mn":
                folded_chars.append(dch)
                index_map.append(idx)
    return "".join(folded_chars), index_map


def _original_slice(raw: str, index_map: list[int], start: int, end: int) -> str:
    """Map a span in folded text back to the corresponding slice in ``raw``."""
    if start >= end or not index_map or start >= len(index_map):
        return ""
    raw_start = index_map[start]
    raw_end = index_map[min(end - 1, len(index_map) - 1)] + 1
    return raw[raw_start:raw_end]


_LEADING_PREFIX_RE = re.compile(
    r"^\s*(?:(?:oye|hey|hi|hola|nova|jarvis|skydive|ok|okay|bueno|por\s+favor|please)[,.\s]+)+",
    flags=re.IGNORECASE,
)

# Reject obvious explanatory / informational questions (not actionable commands).
_QUESTION_GUARD_RE = re.compile(
    r"^\s*[¿¡]?\s*(?:"
    r"que\s+(?:es|son|significa|pasa|ocurre|hace|hacen|tal)|"
    r"como\s+(?:funciona|puedo|se\s+hace|hacer|grabo|busco|activo)|"
    r"por\s+que\b|"
    r"cual(?:es)?\b|"
    r"quien(?:es)?\b|"
    r"cuando\s+(?:es|fue|seria|empieza|termina)\b|"
    r"explica(?:me)?\b|"
    r"what(?:\s+is|\s+are|\s+does|\s+happens|\s+means?)\b|"
    r"why\b|"
    r"how\s+(?:do\s+i|to|does|can\s+i)\b|"
    r"when\s+(?:is|was|will)\b|"
    r"explain\b"
    r")",
    flags=re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 1. Hands-free trigger patterns (ES / EN)
# ---------------------------------------------------------------------------

_TRIGGER_CUE_SPECS: tuple[tuple[TriggerKind, VoiceBridgeLanguage, str], ...] = (
    # snap
    (
        "snap",
        "es",
        r"(?:chasque(?:e|o|ar)?(?:\s+(?:los|mis)\s+dedos)?|"
        r"(?:haga|de|da|dar)\s+(?:un\s+)?chasquido(?:\s+de\s+dedos)?|"
        r"escuches?\s+(?:un\s+)?chasquido(?:\s+de\s+dedos)?|"
        r"al\s+chasquear(?:\s+(?:los|mis)\s+dedos)?)",
    ),
    (
        "snap",
        "en",
        r"(?:snap(?:\s+(?:my\s+)?fingers)?|"
        r"hear(?:s)?\s+(?:a\s+)?(?:finger\s+)?snap|"
        r"finger\s+snap)",
    ),
    # clap
    (
        "clap",
        "es",
        r"(?:aplaud(?:a|o|ir)|"
        r"(?:haga|de|da|dar)\s+(?:un\s+aplauso|una\s+palmada)|"
        r"escuches?\s+(?:un\s+aplauso|una\s+palmada)|"
        r"al\s+aplaudir|"
        r"un\s+aplauso|una\s+palmada)",
    ),
    (
        "clap",
        "en",
        r"(?:clap(?:\s+(?:my\s+)?hands)?|"
        r"hear(?:s)?\s+(?:a\s+)?clap)",
    ),
    # double_tap
    (
        "double_tap",
        "es",
        r"(?:(?:haga|de|da|dar)\s+(?:un\s+)?doble\s+(?:toque|tap|clic|click)|"
        r"toque\s+dos\s+veces|"
        r"golpee\s+dos\s+veces|"
        r"al\s+tocar\s+dos\s+veces|"
        r"doble\s+(?:toque|tap))",
    ),
    (
        "double_tap",
        "en",
        r"(?:double[\s-]tap|tap\s+twice)",
    ),
    # nod
    (
        "nod",
        "es",
        r"(?:asienta(?:\s+con\s+la\s+cabeza)?|"
        r"mueva\s+la\s+cabeza(?:\s+diciendo\s+que\s+si|\s+afirmando)?|"
        r"diga\s+que\s+si\s+con\s+la\s+cabeza|"
        r"al\s+asentir)",
    ),
    (
        "nod",
        "en",
        r"(?:nod(?:\s+(?:my\s+)?head)?)",
    ),
    # custom_voice
    (
        "custom_voice",
        "es",
        r"(?:(?:diga|pronuncie)\s+(?:(?:la\s+frase|la\s+palabra)\s+)?"
        r"(?:[\"'\u00ab\u201c][^\"'\u00bb\u201d]{1,40}[\"'\u00bb\u201d]|ahora|listo|ya|fuego|dale|envia))",
    ),
    (
        "custom_voice",
        "en",
        r"(?:say\s+(?:(?:the\s+(?:phrase|word))\s+)?"
        r"(?:[\"'\u201c][^\"'\u201d]{1,40}[\"'\u201d]|now|go|ready|fire|send))",
    ),
)

_COMPILED_HF_PATTERNS: list[tuple[TriggerKind, VoiceBridgeLanguage, re.Pattern[str]]] = []
for _kind, _lang, _cue in _TRIGGER_CUE_SPECS:
    if _lang == "es":
        _COMPILED_HF_PATTERNS.append(
            (
                _kind,
                _lang,
                re.compile(
                    rf"^(?:cuando|en\s+cuanto|apenas|si)\s+(?:yo\s+)?{_cue}"
                    r"(?:\s*,\s*|\s+entonces\s+|\s+por\s+favor\s+|\s+)"
                    r"(?P<action>.+)$",
                ),
            )
        )
        _COMPILED_HF_PATTERNS.append(
            (
                _kind,
                _lang,
                re.compile(
                    rf"^arma(?:r)?\s+(?:el\s+|un\s+)?(?:disparador|trigger|gesto)\s+"
                    rf"(?:de\s+|con\s+)?{_cue}\s+(?:para|y)\s+(?P<action>.+)$",
                ),
            )
        )
        _COMPILED_HF_PATTERNS.append(
            (
                _kind,
                _lang,
                re.compile(
                    rf"^(?P<action>.+?)\s+cuando\s+(?:yo\s+)?{_cue}[.!?,\s]*$",
                ),
            )
        )
    else:
        _COMPILED_HF_PATTERNS.append(
            (
                _kind,
                _lang,
                re.compile(
                    rf"^(?:when|whenever|once|as\s+soon\s+as)\s+(?:i\s+)?{_cue}"
                    r"(?:\s*,\s*|\s+then\s+|\s+please\s+|\s+)"
                    r"(?P<action>.+)$",
                ),
            )
        )
        _COMPILED_HF_PATTERNS.append(
            (
                _kind,
                _lang,
                re.compile(
                    rf"^arm\s+(?:a\s+|the\s+)?{_cue}\s+(?:trigger\s+)?(?:to|for)\s+(?P<action>.+)$",
                ),
            )
        )
        _COMPILED_HF_PATTERNS.append(
            (
                _kind,
                _lang,
                re.compile(
                    rf"^(?P<action>.+?)\s+(?:when|whenever|once)\s+(?:i\s+)?{_cue}[.!?,\s]*$",
                ),
            )
        )

_ACTION_CLEAN_PREFIX_RE = re.compile(
    r"^(?:[,;:\s]+|(?:entonces|then|por\s+favor|please|y|and)\s+)+",
    flags=re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 2. Video scrub patterns (ES / EN)
# ---------------------------------------------------------------------------

_VIDEO_NOUN_ES = r"(?:video|clip|tutorial|grabacion)"
_VIDEO_NOUN_EN = r"(?:video|clip|tutorial|recording)"

_VIDEO_SCRUB_PATTERNS: tuple[tuple[VoiceBridgeLanguage, re.Pattern[str]], ...] = (
    (
        "es",
        re.compile(
            rf"^(?:busca(?:r)?|encuentra(?:r)?|localiza(?:r)?|ubica(?:r)?|salta(?:r)?|adelanta(?:r)?|ve|ir)\s+"
            rf"(?:en|al)\s+(?:el|este|ese|mi)\s+{_VIDEO_NOUN_ES}\s+"
            rf"(?:(?:el\s+momento|la\s+parte|la\s+escena)\s+)?(?:en\s+(?:que|donde)|cuando|donde)\s+(?P<target>.+)$",
        ),
    ),
    (
        "es",
        re.compile(
            rf"^(?:busca(?:r)?|encuentra(?:r)?|localiza(?:r)?|ubica(?:r)?)\s+"
            rf"en\s+(?:el|este|ese|mi)\s+{_VIDEO_NOUN_ES}\s+"
            rf"(?:(?:el\s+momento|la\s+parte|la\s+escena)\s+(?:de|donde|en\s+que)\s+)?(?P<target>.+)$",
        ),
    ),
    (
        "es",
        re.compile(
            rf"^(?:busca(?:r)?|encuentra(?:r)?|localiza(?:r)?)\s+"
            rf"(?:cuando|donde)\s+(?P<target>.+?)\s+en\s+(?:el|este|ese|mi)\s+{_VIDEO_NOUN_ES}[.!?,\s]*$",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:search|find|scrub|skip|jump|seek|locate)\s+"
            rf"(?:(?:in|inside|through|to)\s+)?(?:the|this|my)\s+{_VIDEO_NOUN_EN}\s+"
            rf"(?:(?:for|to)\s+)?(?:(?:the\s+(?:moment|scene|part))\s+)?(?:when|where)\s+(?P<target>.+)$",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:search|find|locate|scrub)\s+"
            rf"(?:in|inside|through)\s+(?:the|this|my)\s+{_VIDEO_NOUN_EN}\s+"
            rf"for\s+(?P<target>.+)$",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:scrub|jump|skip|seek|find)\s+"
            rf"(?:to\s+)?(?:(?:the\s+(?:moment|scene|part))\s+)?(?:when|where)\s+(?P<target>.+?)\s+"
            rf"(?:in|on)\s+(?:the|this|my)\s+{_VIDEO_NOUN_EN}[.!?,\s]*$",
        ),
    ),
)

_SCRUB_TARGET_PREFIX_RE = re.compile(
    r"^(?:aparece(?:n)?|sale(?:n)?|se\s+ve(?:n)?|muestra(?:n)?|appears?|shows?(?:\s+up)?)\s+",
    flags=re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 3. Quick screen-clip patterns (ES / EN)
# ---------------------------------------------------------------------------

_QUICK_CLIP_PATTERNS: tuple[tuple[VoiceBridgeLanguage, re.Pattern[str]], ...] = (
    (
        "es",
        re.compile(
            r"^(?:graba(?:r)?|captura(?:r)?|haz|toma(?:r)?|saca(?:r)?|crea(?:r)?)\s+"
            r"(?:un\s+|el\s+)?(?:clip|video\s+corto|fragmento|grabacion\s+(?:corta|rapida)|recorte\s+de\s+pantalla)"
            r"(?:\s+de\s+(?:la\s+|mi\s+)?pantalla)?"
            r"(?:\s+(?:de|por)\s+(?P<dur>\d+(?:[.,]\d+)?)\s*(?:s|seg|segs|segundo|segundos))?\b",
        ),
    ),
    (
        "es",
        re.compile(
            r"^(?:graba(?:r)?|captura(?:r)?)\s+(?P<dur>\d+(?:[.,]\d+)?)\s*(?:s|seg|segs|segundo|segundos)\s+"
            r"(?:de\s+)?(?:la\s+|mi\s+)?pantalla\b",
        ),
    ),
    (
        "en",
        re.compile(
            r"^(?:record|capture|grab|take|make|create)\s+"
            r"(?:a\s+|an\s+)?(?:quick\s+)?"
            r"(?:(?P<dur_pre>\d+(?:[.,]\d+)?)\s*[-\s]?(?:s|sec|secs|second|seconds)\s+)?"
            r"(?:screen\s+)?(?:clip|snippet|screen\s+recording)"
            r"(?:\s+of\s+(?:the\s+|my\s+)?screen)?"
            r"(?:\s+(?:for|of)\s+(?P<dur>\d+(?:[.,]\d+)?)\s*[-\s]?(?:s|sec|secs|second|seconds))?\b",
        ),
    ),
    (
        "en",
        re.compile(
            r"^(?:record|capture)\s+(?:the\s+|my\s+)?screen\s+(?:for\s+)?"
            r"(?P<dur>\d+(?:[.,]\d+)?)\s*[-\s]?(?:s|sec|secs|second|seconds)\b",
        ),
    ),
)

_DRAFT_ID_RE = re.compile(
    r"\b(?:borrador|draft)\s+(?:id\s+)?(?P<draft_id>[a-zA-Z0-9][a-zA-Z0-9_-]{1,63})\b",
    flags=re.IGNORECASE,
)
_DRAFT_STOPWORDS = frozenset(
    {
        "de",
        "del",
        "el",
        "la",
        "un",
        "una",
        "actual",
        "nuevo",
        "correo",
        "email",
        "the",
        "my",
        "a",
        "an",
        "new",
        "current",
        "this",
        "that",
        "for",
        "to",
    }
)

# ---------------------------------------------------------------------------
# 4. Webcam checklist patterns (ES / EN)
# ---------------------------------------------------------------------------

_CAM_NOUN_ES = r"(?:camara|webcam)"
_CAM_NOUN_EN = r"(?:camera|webcam)"
_ITEM_NOUN_ES = r"(?:receta|ingredientes|lista|checklist|notas?|etiqueta|texto|objetos?|productos?|elementos?|pasos)"
_ITEM_NOUN_EN = r"(?:recipe|ingredients|checklist|list|notes?|label|text|objects?|items?|steps)"

_WEBCAM_CHECKLIST_PATTERNS: tuple[tuple[VoiceBridgeLanguage, re.Pattern[str]], ...] = (
    (
        "es",
        re.compile(
            rf"^(?:convierte|convertir|pasa(?:r)?|transforma(?:r)?|arma(?:r)?|haz|crea(?:r)?)\s+"
            rf".{{0,45}}\b{_CAM_NOUN_ES}\b.{{0,30}}\b(?:lista|checklist)\b",
        ),
    ),
    (
        "es",
        re.compile(
            rf"^(?:crea(?:r)?|haz|arma(?:r)?|genera(?:r)?)\s+(?:una?\s+)?(?:lista|checklist)\s+"
            rf"(?:con|de|desde|usando)\s+.{{0,35}}\b{_CAM_NOUN_ES}\b",
        ),
    ),
    (
        "es",
        re.compile(
            rf"^(?:lee(?:r)?|escanea(?:r)?|extrae(?:r)?|saca(?:r)?|transcribe(?:r)?|anota(?:r)?)\s+"
            rf"(?:(?:la|el|los|las)\s+)?(?:lo\s+de\s+)?{_ITEM_NOUN_ES}\s+"
            rf"(?:de|en|desde|por)\s+(?:la\s+|mi\s+)?{_CAM_NOUN_ES}\b",
        ),
    ),
    (
        "es",
        re.compile(
            rf"^(?:lee(?:r)?|escanea(?:r)?|extrae(?:r)?)\s+"
            rf"(?:de\s+|desde\s+)?(?:la\s+|mi\s+)?{_CAM_NOUN_ES}\s+"
            rf"(?:(?:la|el|los|las)\s+)?{_ITEM_NOUN_ES}\b",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:convert|turn|make|create|build)\s+"
            rf".{{0,45}}\b{_CAM_NOUN_EN}\b.{{0,30}}\b(?:checklist|list)\b",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:make|create|build|generate|turn)\s+(?:a\s+|the\s+)?"
            rf"(?:checklist|to[\s-]?do\s+list|shopping\s+list|grocery\s+list|list)\s+"
            rf"(?:from|of|using|with)\s+.{{0,35}}\b{_CAM_NOUN_EN}\b",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:read|scan|extract|ocr|grab|capture|parse)\s+"
            rf"(?:the\s+|my\s+)?{_ITEM_NOUN_EN}\s+"
            rf"(?:from|on|in)\s+(?:the\s+|my\s+)?{_CAM_NOUN_EN}\b",
        ),
    ),
    (
        "en",
        re.compile(
            rf"^(?:read|scan|extract|parse)\s+(?:the\s+|my\s+)?{_CAM_NOUN_EN}\s+"
            rf"(?:the\s+|my\s+)?{_ITEM_NOUN_EN}\b",
        ),
    ),
)


def _infer_checklist_title(folded: str, lang: VoiceBridgeLanguage, default_title: str) -> str:
    if "receta" in folded or "recipe" in folded:
        return "Receta" if lang == "es" else "Recipe"
    if "ingredientes" in folded or "ingredients" in folded:
        return "Ingredientes" if lang == "es" else "Ingredients"
    if "compras" in folded:
        return "Lista de compras"
    if "shopping" in folded or "grocery" in folded:
        return "Shopping list"
    if re.search(r"\bnotas?\b", folded):
        return "Notas"
    if re.search(r"\bnotes?\b", folded):
        return "Notes"
    return default_title


def _clean_trailing_punctuation(text: str) -> str:
    return text.strip().strip(".!?,;: \t\r\n")


def _default_noop_callback(binding: PendingActionTriggerBinding) -> dict[str, str]:
    return {"action_id": binding.action_id, "description": binding.description}


class SkydiveVoiceBridgeRouter:
    """Deterministic zero-LLM router connecting voice phrases to v132 bridges."""

    def __init__(
        self,
        *,
        hands_free: LiveHandsFreeCoordinator | None = None,
        media: LiveMediaAssist | None = None,
        room: LiveRoomAwareness | None = None,
        default_video_path: str = "active_video.mp4",
        default_video_duration_s: float = 60.0,
        default_clip_output_path: str = "skydive_quick_clip.mp4",
        default_clip_duration_s: float = 3.0,
        default_checklist_title: str = "Webcam items",
    ) -> None:
        self.hands_free = hands_free if hands_free is not None else LiveHandsFreeCoordinator()
        self.media = media if media is not None else LiveMediaAssist()
        self.room = room if room is not None else LiveRoomAwareness()
        self.default_video_path = default_video_path
        self.default_video_duration_s = float(default_video_duration_s)
        self.default_clip_output_path = default_clip_output_path
        self.default_clip_duration_s = float(default_clip_duration_s)
        self.default_checklist_title = default_checklist_title
        self._arm_seq: int = 0

    def route(
        self,
        text: str,
        *,
        action_callback: TriggerCallback | None = None,
        action_id: str | None = None,
        video_path: str | None = None,
        video_duration_s: float | None = None,
        coarse_step_s: float = 10.0,
        clip_output_path: str | None = None,
        attach_to_draft_id: str | None = None,
        clip_region: tuple[int, int, int, int] | None = None,
        webcam_text: str | None = None,
        checklist_title: str | None = None,
        overlay: ChecklistOverlay | None = None,
        publish_checklist: bool = True,
        now: float | None = None,
    ) -> VoiceBridgeRouteResult | None:
        """Route ``text`` to one of the v132 bridges, or return ``None``."""
        raw = (text or "").strip()
        if not raw:
            return None

        folded_full, map_full = _fold_with_map(raw)
        prefix_match = _LEADING_PREFIX_RE.match(folded_full)
        if prefix_match:
            raw = _original_slice(raw, map_full, prefix_match.end(), len(folded_full)).strip()
            if not raw:
                return None
            folded_full, map_full = _fold_with_map(raw)

        # Strip surrounding inverted/standard punctuation for clean matching.
        cleaned_folded = folded_full.lstrip("¿¡").strip()
        offset = len(folded_full) - len(cleaned_folded)
        if offset > 0 and map_full:
            raw = _original_slice(raw, map_full, offset, len(folded_full)).strip()
            folded_full, map_full = _fold_with_map(raw)

        if _QUESTION_GUARD_RE.match(folded_full):
            return None

        # 1. Hands-free trigger arming (highest priority so conditional commands don't run eagerly)
        hf_result = self._match_hands_free_arm(
            raw,
            folded_full,
            map_full,
            action_callback=action_callback,
            action_id=action_id,
            now=now,
        )
        if hf_result is not None:
            return hf_result

        # 2. Quick screen-clip plan
        clip_result = self._match_quick_clip(
            raw,
            folded_full,
            clip_output_path=clip_output_path,
            attach_to_draft_id=attach_to_draft_id,
            clip_region=clip_region,
        )
        if clip_result is not None:
            return clip_result

        # 3. Video scrub session
        scrub_result = self._match_video_scrub(
            raw,
            folded_full,
            map_full,
            video_path=video_path,
            video_duration_s=video_duration_s,
            coarse_step_s=coarse_step_s,
        )
        if scrub_result is not None:
            return scrub_result

        # 4. Webcam OCR -> checklist awareness
        room_result = self._match_webcam_checklist(
            raw,
            folded_full,
            webcam_text=webcam_text,
            checklist_title=checklist_title,
            overlay=overlay,
            publish_checklist=publish_checklist,
        )
        if room_result is not None:
            return room_result

        return None

    def _match_hands_free_arm(
        self,
        raw: str,
        folded: str,
        index_map: list[int],
        *,
        action_callback: TriggerCallback | None,
        action_id: str | None,
        now: float | None,
    ) -> VoiceBridgeRouteResult | None:
        for trigger_kind, lang, pattern in _COMPILED_HF_PATTERNS:
            match = pattern.match(folded)
            if match is None:
                continue
            a_start, a_end = match.span("action")
            action_raw = _original_slice(raw, index_map, a_start, a_end)
            action_desc = _clean_trailing_punctuation(_ACTION_CLEAN_PREFIX_RE.sub("", action_raw))
            if len(action_desc) < 2:
                continue

            self._arm_seq += 1
            resolved_id = (
                action_id.strip()
                if action_id and action_id.strip()
                else f"voice-{trigger_kind}-{self._arm_seq}"
            )
            callback = action_callback if action_callback is not None else _default_noop_callback
            binding = self.hands_free.arm(
                trigger_kind,
                resolved_id,
                action_desc,
                callback,
                now=now,
            )
            return VoiceBridgeRouteResult(
                intent="hands_free_arm",
                raw_text=raw,
                language=lang,
                trigger_kind=trigger_kind,
                action_description=action_desc,
                binding=binding,
            )
        return None

    def _match_video_scrub(
        self,
        raw: str,
        folded: str,
        index_map: list[int],
        *,
        video_path: str | None,
        video_duration_s: float | None,
        coarse_step_s: float,
    ) -> VoiceBridgeRouteResult | None:
        for lang, pattern in _VIDEO_SCRUB_PATTERNS:
            match = pattern.match(folded)
            if match is None:
                continue
            t_start, t_end = match.span("target")
            target_raw = _original_slice(raw, index_map, t_start, t_end)
            target = _clean_trailing_punctuation(target_raw)
            stripped = _clean_trailing_punctuation(_SCRUB_TARGET_PREFIX_RE.sub("", target))
            if len(stripped) >= 2:
                target = stripped
            if len(target) < 2:
                continue

            session = VideoScrubSession(
                video_path=video_path or self.default_video_path,
                duration_s=self.default_video_duration_s if video_duration_s is None else video_duration_s,
                target_description=target,
                coarse_step_s=coarse_step_s,
            )
            return VoiceBridgeRouteResult(
                intent="video_scrub",
                raw_text=raw,
                language=lang,
                scrub_session=session,
                scrub_target=target,
            )
        return None

    def _match_quick_clip(
        self,
        raw: str,
        folded: str,
        *,
        clip_output_path: str | None,
        attach_to_draft_id: str | None,
        clip_region: tuple[int, int, int, int] | None,
    ) -> VoiceBridgeRouteResult | None:
        for lang, pattern in _QUICK_CLIP_PATTERNS:
            match = pattern.match(folded)
            if match is None:
                continue

            dur_str = match.groupdict().get("dur") or match.groupdict().get("dur_pre")
            duration_s = (
                float(dur_str.replace(",", "."))
                if dur_str is not None
                else self.default_clip_duration_s
            )

            draft_id = attach_to_draft_id
            if draft_id is None:
                draft_match = _DRAFT_ID_RE.search(raw)
                if draft_match:
                    candidate = draft_match.group("draft_id")
                    if candidate.lower() not in _DRAFT_STOPWORDS:
                        draft_id = candidate

            plan = QuickScreenClipAttachmentPlan(
                output_path=self.default_clip_output_path if clip_output_path is None else clip_output_path,
                duration_s=duration_s,
                attach_to_draft_id=draft_id,
                region=clip_region,
            )
            error = self.media.validate_clip_plan(plan)
            return VoiceBridgeRouteResult(
                intent="quick_clip",
                raw_text=raw,
                language=lang,
                clip_plan=plan,
                clip_valid=(error is None),
                clip_error=error,
                clip_duration_s=duration_s,
            )
        return None

    def _match_webcam_checklist(
        self,
        raw: str,
        folded: str,
        *,
        webcam_text: str | None,
        checklist_title: str | None,
        overlay: ChecklistOverlay | None,
        publish_checklist: bool,
    ) -> VoiceBridgeRouteResult | None:
        for lang, pattern in _WEBCAM_CHECKLIST_PATTERNS:
            if pattern.match(folded) is None:
                continue
            title = checklist_title or _infer_checklist_title(
                folded, lang, self.default_checklist_title
            )
            checklist_result: WebcamChecklistResult | None = None
            if webcam_text is not None:
                checklist_result = self.room.map_webcam_text_to_checklist(
                    webcam_text,
                    title=title,
                    overlay=overlay,
                    publish=publish_checklist,
                )
            return VoiceBridgeRouteResult(
                intent="webcam_checklist",
                raw_text=raw,
                language=lang,
                checklist_title=title,
                checklist_result=checklist_result,
            )
        return None
