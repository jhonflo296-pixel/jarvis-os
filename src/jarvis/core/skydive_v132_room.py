"""Skydive v132 room awareness: routes multi-speaker diarization segments through
``SpeakerTracker`` and maps webcam OCR text into ``OverlayChecklist`` instances
with optional publishing to any overlay exposing ``show_checklist(...)``.

Decoupled from protected security/prompt paths and UI widget internals.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from jarvis.core.skydive_v128 import (
    OverlayChecklist,
    SpeakerSegment,
    SpeakerTracker,
    WebcamObjectActionMapper,
)

__all__ = [
    "ChecklistOverlay",
    "SpeakerDecision",
    "WebcamChecklistResult",
    "LiveRoomAwareness",
]


@runtime_checkable
class ChecklistOverlay(Protocol):
    """Minimal structural interface implemented by checklist-capable overlays."""

    def show_checklist(
        self,
        checklist: OverlayChecklist,
        *,
        note_id: str = "skydive_checklist",
        ttl_seconds: float | None = None,
        keep_visible: bool = True,
        anchor_side: str | None = None,
        now: float | None = None,
    ) -> int: ...


@dataclass(frozen=True)
class SpeakerDecision:
    """Routing outcome for a single diarized utterance."""

    segment: SpeakerSegment
    label: str
    is_primary: bool
    should_attend: bool
    reason: str


@dataclass(frozen=True)
class WebcamChecklistResult:
    """Result of transforming webcam OCR text into an OverlayChecklist."""

    checklist: OverlayChecklist
    item_count: int
    published: bool
    overlay_result: int | None = None


class LiveRoomAwareness:
    """Coordinates live room speaker diarization and webcam-to-checklist mapping."""

    def __init__(
        self,
        *,
        primary_speaker_id: str = "speaker-1",
        speaker_tracker: SpeakerTracker | None = None,
        attend_secondary: bool = False,
        overlay: ChecklistOverlay | None = None,
        default_checklist_note_id: str = "skydive_webcam_checklist",
    ) -> None:
        self.tracker = (
            speaker_tracker
            if speaker_tracker is not None
            else SpeakerTracker(primary_speaker_id=primary_speaker_id)
        )
        self.attend_secondary = bool(attend_secondary)
        self.overlay = overlay
        self.default_checklist_note_id = default_checklist_note_id
        self._decisions: list[SpeakerDecision] = []
        self._last_checklist: OverlayChecklist | None = None

    # ------------------------------------------------------------------
    # Multi-speaker diarization routing
    # ------------------------------------------------------------------

    def register_speaker(self, speaker_id: str, display_name: str) -> None:
        """Register a friendly display name for a speaker identifier."""
        self.tracker.register_speaker(speaker_id, display_name)

    def ingest_segment(
        self,
        speaker_id: str,
        text: str,
        start_s: float,
        end_s: float,
        *,
        attend_secondary: bool | None = None,
    ) -> SpeakerDecision:
        """Record a diarized segment and decide whether the agent should attend it."""
        seg = self.tracker.record(speaker_id, text, start_s, end_s)
        label = self.tracker.label_for(speaker_id)

        if not seg.text:
            should_attend = False
            reason = "empty_utterance"
        elif seg.is_primary:
            should_attend = True
            reason = "primary_speaker"
        else:
            allow_secondary = (
                self.attend_secondary
                if attend_secondary is None
                else bool(attend_secondary)
            )
            should_attend = allow_secondary
            reason = (
                "secondary_speaker_allowed"
                if allow_secondary
                else "secondary_speaker_ignored"
            )

        decision = SpeakerDecision(
            segment=seg,
            label=label,
            is_primary=seg.is_primary,
            should_attend=should_attend,
            reason=reason,
        )
        self._decisions.append(decision)
        return decision

    def active_speakers(self) -> list[str]:
        return self.tracker.active_speakers()

    def primary_segments(self) -> list[SpeakerSegment]:
        return self.tracker.primary_segments()

    def last_speaker(self) -> str | None:
        return self.tracker.last_speaker()

    def decisions(self) -> tuple[SpeakerDecision, ...]:
        return tuple(self._decisions)

    def attended_segments(self) -> list[SpeakerSegment]:
        return [d.segment for d in self._decisions if d.should_attend]

    # ------------------------------------------------------------------
    # Webcam OCR -> OverlayChecklist mapping and optional publishing
    # ------------------------------------------------------------------

    def map_webcam_text_to_checklist(
        self,
        raw_text: str,
        *,
        title: str = "Webcam items",
        overlay: ChecklistOverlay | None = None,
        publish: bool = True,
        note_id: str | None = None,
        ttl_seconds: float | None = None,
        keep_visible: bool = True,
        anchor_side: str | None = None,
        now: float | None = None,
    ) -> WebcamChecklistResult:
        """Parse OCR text via ``WebcamObjectActionMapper.to_checklist`` and
        optionally publish the checklist to an overlay with ``show_checklist``.
        """
        checklist = WebcamObjectActionMapper.to_checklist(raw_text, title=title)
        self._last_checklist = checklist
        item_count = len(checklist.items)

        target_overlay = overlay if overlay is not None else self.overlay
        if not publish or item_count == 0 or target_overlay is None:
            return WebcamChecklistResult(
                checklist=checklist,
                item_count=item_count,
                published=False,
                overlay_result=None,
            )

        show_fn = getattr(target_overlay, "show_checklist", None)
        if not callable(show_fn):
            return WebcamChecklistResult(
                checklist=checklist,
                item_count=item_count,
                published=False,
                overlay_result=None,
            )

        kwargs: dict[str, Any] = {
            "note_id": note_id or self.default_checklist_note_id,
            "keep_visible": keep_visible,
        }
        if ttl_seconds is not None:
            kwargs["ttl_seconds"] = ttl_seconds
        if anchor_side is not None:
            kwargs["anchor_side"] = anchor_side
        if now is not None:
            kwargs["now"] = now

        overlay_result = show_fn(checklist, **kwargs)
        published = bool(overlay_result) if isinstance(overlay_result, int) else True
        return WebcamChecklistResult(
            checklist=checklist,
            item_count=item_count,
            published=published,
            overlay_result=overlay_result,
        )

    def last_checklist(self) -> OverlayChecklist | None:
        return self._last_checklist
