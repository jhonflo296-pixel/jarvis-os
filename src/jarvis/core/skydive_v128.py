"""Skydive v128 helpers: interactive overlay checklist, speaker diarization,
autonomous video scrubbing, hands-free pending-action triggers, webcam object
to action list mapping, and quick 3s screen-clip email attachment planning.

All helpers are pure, typed, and decoupled from protected security/prompt paths.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "ChecklistItem",
    "OverlayChecklist",
    "SpeakerSegment",
    "SpeakerTracker",
    "ScrubStep",
    "VideoScrubSession",
    "PendingActionTriggerBinding",
    "HandsFreeActionTrigger",
    "ExtractedItem",
    "WebcamObjectActionMapper",
    "QuickScreenClipAttachmentPlan",
]

# ---------------------------------------------------------------------------
# 1. Interactive overlay checklist
# ---------------------------------------------------------------------------


@dataclass
class ChecklistItem:
    item_id: str
    label: str
    done: bool = False
    completed_at: float | None = None


class OverlayChecklist:
    """Tracks on-screen checklist items that the agent checks off in real time."""

    def __init__(self, title: str = "Checklist") -> None:
        self.title = title
        self._items: list[ChecklistItem] = []

    def add(self, label: str, item_id: str | None = None) -> ChecklistItem:
        clean = label.strip()
        if not clean:
            raise ValueError("Checklist item label must not be empty")
        idx = len(self._items) + 1
        entry = ChecklistItem(item_id=item_id or f"item-{idx}", label=clean)
        self._items.append(entry)
        return entry

    def mark_done(self, item_id: str, now: float | None = None) -> bool:
        for item in self._items:
            if item.item_id == item_id:
                item.done = True
                item.completed_at = time.monotonic() if now is None else now
                return True
        return False

    def mark_pending(self, item_id: str) -> bool:
        for item in self._items:
            if item.item_id == item_id:
                item.done = False
                item.completed_at = None
                return True
        return False

    @property
    def items(self) -> tuple[ChecklistItem, ...]:
        return tuple(self._items)

    def progress(self) -> tuple[int, int]:
        done = sum(1 for item in self._items if item.done)
        return done, len(self._items)

    def is_complete(self) -> bool:
        return bool(self._items) and all(item.done for item in self._items)

    def render_lines(self) -> list[str]:
        return [f"[{'x' if it.done else ' '}] {it.label}" for it in self._items]


# ---------------------------------------------------------------------------
# 2. Multi-speaker diarization tracker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpeakerSegment:
    speaker_id: str
    text: str
    start_s: float
    end_s: float
    is_primary: bool = False


class SpeakerTracker:
    """Lightweight room diarization state distinguishing who is speaking."""

    def __init__(self, primary_speaker_id: str = "speaker-1") -> None:
        self.primary_speaker_id = primary_speaker_id
        self._labels: dict[str, str] = {}
        self._history: list[SpeakerSegment] = []

    def register_speaker(self, speaker_id: str, display_name: str) -> None:
        self._labels[speaker_id] = display_name.strip() or speaker_id

    def label_for(self, speaker_id: str) -> str:
        return self._labels.get(speaker_id, speaker_id)

    def record(
        self,
        speaker_id: str,
        text: str,
        start_s: float,
        end_s: float,
    ) -> SpeakerSegment:
        seg = SpeakerSegment(
            speaker_id=speaker_id,
            text=text.strip(),
            start_s=float(start_s),
            end_s=float(max(start_s, end_s)),
            is_primary=(speaker_id == self.primary_speaker_id),
        )
        self._history.append(seg)
        return seg

    def last_speaker(self) -> str | None:
        return self._history[-1].speaker_id if self._history else None

    def active_speakers(self) -> list[str]:
        seen: list[str] = []
        for seg in self._history:
            if seg.speaker_id not in seen:
                seen.append(seg.speaker_id)
        return seen

    def primary_segments(self) -> list[SpeakerSegment]:
        return [s for s in self._history if s.is_primary]


# ---------------------------------------------------------------------------
# 3. Autonomous local video scrubbing planner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScrubStep:
    position_s: float
    action: Literal["seek", "pause", "inspect"]
    reason: str


class VideoScrubSession:
    """Binary/coarse-to-fine scrub planner to locate a described visual moment."""

    def __init__(
        self,
        video_path: str,
        duration_s: float,
        target_description: str,
        coarse_step_s: float = 10.0,
    ) -> None:
        if duration_s <= 0:
            raise ValueError("duration_s must be positive")
        self.video_path = video_path
        self.duration_s = float(duration_s)
        self.target_description = target_description.strip()
        self.coarse_step_s = max(1.0, float(coarse_step_s))
        self.position_s: float = 0.0
        self.found: bool = False
        self.steps: list[ScrubStep] = []

    def next_probe_position(self) -> float | None:
        if self.found:
            return None
        candidate = min(self.duration_s, self.position_s + self.coarse_step_s)
        if candidate == self.position_s and self.steps:
            return None
        self.position_s = candidate
        self.steps.append(
            ScrubStep(
                position_s=candidate,
                action="seek",
                reason=f"probe:{self.target_description}",
            )
        )
        return candidate

    def mark_found(self, position_s: float | None = None) -> ScrubStep:
        if position_s is not None:
            self.position_s = max(0.0, min(self.duration_s, float(position_s)))
        self.found = True
        step = ScrubStep(
            position_s=self.position_s,
            action="pause",
            reason=f"matched:{self.target_description}",
        )
        self.steps.append(step)
        return step


# ---------------------------------------------------------------------------
# 4. Hands-free audio/gesture trigger for pending actions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingActionTriggerBinding:
    trigger_kind: Literal["snap", "clap", "double_tap", "nod", "custom_voice"]
    action_id: str
    description: str
    armed_at: float


class HandsFreeActionTrigger:
    """Binds a hands-free cue (e.g. finger snap) to fire a single pending action."""

    def __init__(self) -> None:
        self._bindings: dict[str, PendingActionTriggerBinding] = {}

    def arm(
        self,
        trigger_kind: Literal["snap", "clap", "double_tap", "nod", "custom_voice"],
        action_id: str,
        description: str,
        now: float | None = None,
    ) -> PendingActionTriggerBinding:
        binding = PendingActionTriggerBinding(
            trigger_kind=trigger_kind,
            action_id=action_id,
            description=description.strip(),
            armed_at=time.monotonic() if now is None else now,
        )
        self._bindings[trigger_kind] = binding
        return binding

    def fire(self, trigger_kind: str) -> PendingActionTriggerBinding | None:
        return self._bindings.pop(trigger_kind, None)

    def disarm(self, trigger_kind: str) -> bool:
        return self._bindings.pop(trigger_kind, None) is not None

    def armed_triggers(self) -> list[PendingActionTriggerBinding]:
        return list(self._bindings.values())


# ---------------------------------------------------------------------------
# 5. Webcam physical object / recipe text -> action list mapper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtractedItem:
    text: str
    quantity: str | None = None


_QTY_PREFIX_RE = re.compile(r"^\s*(\d+(?:[.,/]\d+)?\s*(?:g|kg|ml|l|oz|lb|cup|cups|tbsp|tsp|x)?)\s+(.+)$", re.I)


class WebcamObjectActionMapper:
    """Parses OCR/vision lines from a webcam snapshot into structured action items."""

    @staticmethod
    def parse_lines(raw_text: str) -> list[ExtractedItem]:
        items: list[ExtractedItem] = []
        for raw in raw_text.splitlines():
            line = raw.strip(" \t-*•·0123456789.)")
            if not line or len(line) < 2:
                continue
            match = _QTY_PREFIX_RE.match(raw.strip(" \t-*•·"))
            if match:
                items.append(ExtractedItem(text=match.group(2).strip(), quantity=match.group(1).strip()))
            else:
                items.append(ExtractedItem(text=line))
        return items

    @staticmethod
    def to_checklist(raw_text: str, title: str = "Webcam items") -> OverlayChecklist:
        cl = OverlayChecklist(title=title)
        for item in WebcamObjectActionMapper.parse_lines(raw_text):
            label = f"{item.quantity} {item.text}".strip() if item.quantity else item.text
            cl.add(label)
        return cl


# ---------------------------------------------------------------------------
# 6. Quick 3s screen clip attachment plan for email drafts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuickScreenClipAttachmentPlan:
    output_path: str
    duration_s: float = 3.0
    attach_to_draft_id: str | None = None
    region: tuple[int, int, int, int] | None = None

    def is_valid(self) -> bool:
        if not self.output_path.strip():
            return False
        if not (0.5 <= self.duration_s <= 30.0):
            return False
        if self.region is not None:
            x, y, w, h = self.region
            if w <= 0 or h <= 0 or x < 0 or y < 0:
                return False
        return True
