"""Skydive v132 media assist: live orchestration for autonomous local video
scrubbing and quick 3-second screen-clip draft attachments.

Wraps :class:`VideoScrubSession` and :class:`QuickScreenClipAttachmentPlan`
from :mod:`jarvis.core.skydive_v128` behind injectable callbacks so hardware,
media players, screen capture, and email draft layers stay decoupled.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jarvis.core.skydive_v128 import (
    QuickScreenClipAttachmentPlan,
    ScrubStep,
    VideoScrubSession,
)

__all__ = [
    "SeekFn",
    "MatchFn",
    "PauseFn",
    "RecordClipFn",
    "AttachClipFn",
    "ScrubResult",
    "ClipAttachmentResult",
    "LiveMediaAssist",
]

SeekFn = Callable[[str, float], Any]
MatchFn = Callable[[str, float, str], bool | float | None]
PauseFn = Callable[[str, float], Any]
RecordClipFn = Callable[[QuickScreenClipAttachmentPlan], str | None]
AttachClipFn = Callable[[str, str], Any]


@dataclass(frozen=True)
class ScrubResult:
    """Outcome of advancing a :class:`VideoScrubSession` across a local video."""

    found: bool
    position_s: float | None
    steps: tuple[ScrubStep, ...]
    paused: bool
    probes_run: int
    target_description: str
    video_path: str


@dataclass(frozen=True)
class ClipAttachmentResult:
    """Outcome of validating, recording, and optionally attaching a screen clip."""

    ok: bool
    output_path: str
    duration_s: float
    attached: bool
    draft_id: str | None
    recorded_path: str | None = None
    error: str | None = None


class LiveMediaAssist:
    """Coordinates autonomous video scrubbing and quick screen-clip attachment.

    Callbacks can be supplied at construction time or overridden per call:
    - ``seek_fn(video_path, position_s)`` moves the player to ``position_s``.
    - ``match_fn(video_path, position_s, target_description)`` returns ``True``
      when the scene matches at ``position_s``, a ``float`` timestamp if refined,
      or ``False``/``None`` when not matched.
    - ``pause_fn(video_path, position_s)`` pauses playback at ``position_s``.
    - ``record_fn(plan)`` records the clip and returns its path (or ``None`` to
      reuse ``plan.output_path``).
    - ``attach_fn(clip_path, draft_id)`` attaches the recorded clip to a draft.
    """

    def __init__(
        self,
        *,
        seek_fn: SeekFn | None = None,
        match_fn: MatchFn | None = None,
        pause_fn: PauseFn | None = None,
        record_fn: RecordClipFn | None = None,
        attach_fn: AttachClipFn | None = None,
    ) -> None:
        self._seek_fn = seek_fn
        self._match_fn = match_fn
        self._pause_fn = pause_fn
        self._record_fn = record_fn
        self._attach_fn = attach_fn

    def scrub_to_scene(
        self,
        session: VideoScrubSession,
        *,
        seek_fn: SeekFn | None = None,
        match_fn: MatchFn | None = None,
        pause_fn: PauseFn | None = None,
    ) -> ScrubResult:
        """Advance ``session`` until the target scene is matched or duration ends."""
        seeker = seek_fn if seek_fn is not None else self._seek_fn
        matcher = match_fn if match_fn is not None else self._match_fn
        pauser = pause_fn if pause_fn is not None else self._pause_fn

        if seeker is None or matcher is None or pauser is None:
            raise ValueError("seek_fn, match_fn, and pause_fn are required for scrubbing")

        if session.found:
            return ScrubResult(
                found=True,
                position_s=session.position_s,
                steps=tuple(session.steps),
                paused=False,
                probes_run=0,
                target_description=session.target_description,
                video_path=session.video_path,
            )

        probes_run = 0
        while (candidate := session.next_probe_position()) is not None:
            probes_run += 1
            seeker(session.video_path, candidate)
            match_result = matcher(session.video_path, candidate, session.target_description)
            if isinstance(match_result, bool):
                matched = match_result
                match_pos: float | None = candidate if matched else None
            elif match_result is not None:
                matched = True
                match_pos = float(match_result)
            else:
                matched = False
                match_pos = None

            if matched:
                pause_step = session.mark_found(match_pos)
                pauser(session.video_path, pause_step.position_s)
                return ScrubResult(
                    found=True,
                    position_s=pause_step.position_s,
                    steps=tuple(session.steps),
                    paused=True,
                    probes_run=probes_run,
                    target_description=session.target_description,
                    video_path=session.video_path,
                )

        return ScrubResult(
            found=False,
            position_s=None,
            steps=tuple(session.steps),
            paused=False,
            probes_run=probes_run,
            target_description=session.target_description,
            video_path=session.video_path,
        )

    @staticmethod
    def validate_clip_plan(plan: QuickScreenClipAttachmentPlan) -> str | None:
        """Return an error reason if ``plan`` is invalid, otherwise ``None``."""
        if not plan.output_path.strip():
            return "output_path must not be empty"
        if not (0.5 <= plan.duration_s <= 30.0):
            return "duration_s must be between 0.5 and 30.0 seconds"
        if plan.region is not None:
            x, y, w, h = plan.region
            if w <= 0 or h <= 0 or x < 0 or y < 0:
                return "region must have non-negative origin and positive size"
        if plan.attach_to_draft_id is not None and not plan.attach_to_draft_id.strip():
            return "attach_to_draft_id must not be blank"
        if not plan.is_valid():
            return "clip plan is invalid"
        return None

    def execute_clip_plan(
        self,
        plan: QuickScreenClipAttachmentPlan,
        *,
        record_fn: RecordClipFn | None = None,
        attach_fn: AttachClipFn | None = None,
    ) -> ClipAttachmentResult:
        """Validate ``plan``, record the clip, and attach it when a draft id is set."""
        error = self.validate_clip_plan(plan)
        if error is not None:
            return ClipAttachmentResult(
                ok=False,
                output_path=plan.output_path,
                duration_s=plan.duration_s,
                attached=False,
                draft_id=plan.attach_to_draft_id,
                recorded_path=None,
                error=error,
            )

        recorder = record_fn if record_fn is not None else self._record_fn
        attacher = attach_fn if attach_fn is not None else self._attach_fn
        if recorder is None:
            raise ValueError("record_fn is required to execute a clip plan")
        if plan.attach_to_draft_id is not None and attacher is None:
            raise ValueError("attach_fn is required when attach_to_draft_id is set")

        recorded = recorder(plan)
        if recorded is None:
            recorded_path = plan.output_path
        else:
            if not recorded.strip():
                return ClipAttachmentResult(
                    ok=False,
                    output_path=plan.output_path,
                    duration_s=plan.duration_s,
                    attached=False,
                    draft_id=plan.attach_to_draft_id,
                    recorded_path=None,
                    error="record_fn returned an empty clip path",
                )
            recorded_path = recorded

        attached = False
        if plan.attach_to_draft_id is not None and attacher is not None:
            attacher(recorded_path, plan.attach_to_draft_id)
            attached = True

        return ClipAttachmentResult(
            ok=True,
            output_path=plan.output_path,
            duration_s=plan.duration_s,
            attached=attached,
            draft_id=plan.attach_to_draft_id,
            recorded_path=recorded_path,
            error=None,
        )
