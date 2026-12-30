"""Skydive v132 session handoff, gesture trigger, and tutorial auto-pause helper.

Wraps the existing in-memory primitives from ``jarvis.core.advanced_skydive``
without introducing UI clutter or touching protected paths.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from jarvis.core.advanced_skydive import (
    ControlHandoffTracker,
    SessionGestureTriggerRegistry,
    TutorialAutoPauseController,
)

__all__ = [
    "SkydiveSessionState",
    "create_skydive_session_state",
]

_AI_STATES: frozenset[str] = frozenset({"acting", "thinking", "writing"})


@dataclass
class SkydiveSessionState:
    """Lightweight session-scoped state for control handoff, gestures, and tutorial auto-pause."""

    handoff: ControlHandoffTracker = field(default_factory=ControlHandoffTracker)
    gestures: SessionGestureTriggerRegistry = field(default_factory=SessionGestureTriggerRegistry)
    tutorial_pause: TutorialAutoPauseController = field(default_factory=TutorialAutoPauseController)

    def apply_bar_state(self, state: str, *, reason: str = "") -> str:
        """Maps a Skydive bar/session state to the corresponding control handoff owner."""
        norm = str(state or "").strip().lower()
        clean_reason = str(reason or "").strip()
        if norm == "stopped":
            return self.handoff.stop(clean_reason)
        if norm == "paused":
            return self.handoff.pause(clean_reason)
        if norm in _AI_STATES or norm == "ai":
            return self.handoff.take_ai_control(clean_reason)
        return self.handoff.yield_to_user(clean_reason)

    def register_gesture(
        self,
        gesture: str,
        action_label: str,
        *,
        callback: Callable[[], Any] | None = None,
        cooldown_s: float = 1.5,
    ) -> bool:
        """Registers a session-scoped gesture/acoustic trigger."""
        return self.gestures.register(
            gesture,
            action_label,
            callback=callback,
            cooldown_s=cooldown_s,
        )

    def fire_gesture(
        self,
        gesture: str,
        *,
        now: float | None = None,
        blocked: bool | None = None,
    ) -> dict[str, Any]:
        """Fires a registered gesture trigger, auto-blocking while paused or stopped."""
        is_blocked = (self.handoff.owner in ("paused", "stopped")) if blocked is None else bool(blocked)
        return self.gestures.fire(gesture, now=now, blocked=is_blocked)

    def clear_gestures(self) -> int:
        """Removes all registered session gesture triggers and returns how many were cleared."""
        return self.gestures.clear()

    def evaluate_tutorial_pause(
        self,
        *,
        user_busy_seconds: float,
        step_completed: bool = False,
        now: float | None = None,
    ) -> str | None:
        """Evaluates tutorial auto-pause/resume and keeps control handoff owner in sync."""
        decision = self.tutorial_pause.evaluate(
            user_busy_seconds=user_busy_seconds,
            step_completed=step_completed,
            now=now,
        )
        if decision == "pause":
            self.handoff.pause("tutorial_manual_step")
        elif decision == "resume":
            self.handoff.yield_to_user("tutorial_step_completed")
        return decision

    def snapshot(self) -> dict[str, Any]:
        """Returns a compact serializable summary of the current session state."""
        return {
            "owner": self.handoff.owner,
            "reason": self.handoff.reason,
            "banner_text": self.handoff.banner_text(),
            "tutorial_paused": self.tutorial_pause.is_paused,
            "gestures": self.gestures.list_triggers(),
        }


def create_skydive_session_state(
    *,
    initial_owner: str = "user",
    idle_threshold_s: float = 4.0,
    cooldown_s: float = 2.0,
) -> SkydiveSessionState:
    """Builds a fresh ``SkydiveSessionState`` backed by ``advanced_skydive`` primitives."""
    return SkydiveSessionState(
        handoff=ControlHandoffTracker(initial_owner=initial_owner),
        gestures=SessionGestureTriggerRegistry(),
        tutorial_pause=TutorialAutoPauseController(
            idle_threshold_s=idle_threshold_s,
            cooldown_s=cooldown_s,
        ),
    )
