"""Advanced Skydive-inspired session helpers for NOVA v124 (in-memory, safe by default)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class GestureTrigger:
    gesture: str
    action_label: str
    callback: Callable[[], Any] | None = None
    cooldown_s: float = 1.5
    last_fired_at: float = 0.0


class SessionGestureTriggerRegistry:
    """Maps session-scoped acoustic/gesture cues (e.g. finger snap) to prepared actions."""

    def __init__(self) -> None:
        self._triggers: dict[str, GestureTrigger] = {}

    @staticmethod
    def _norm(gesture: str) -> str:
        return " ".join(str(gesture or "").strip().lower().split())[:48]

    def register(
        self,
        gesture: str,
        action_label: str,
        *,
        callback: Callable[[], Any] | None = None,
        cooldown_s: float = 1.5,
    ) -> bool:
        key = self._norm(gesture)
        if not key:
            return False
        self._triggers[key] = GestureTrigger(
            gesture=key,
            action_label=str(action_label or "").strip()[:120],
            callback=callback,
            cooldown_s=max(0.2, float(cooldown_s)),
        )
        return True

    def fire(self, gesture: str, *, now: float | None = None, blocked: bool = False) -> dict[str, Any]:
        if blocked:
            return {"fired": False, "reason": "blocked"}
        key = self._norm(gesture)
        trig = self._triggers.get(key)
        if trig is None:
            return {"fired": False, "reason": "not_registered"}
        ts = time.monotonic() if now is None else float(now)
        if trig.last_fired_at > 0.0 and (ts - trig.last_fired_at) < trig.cooldown_s:
            return {"fired": False, "reason": "cooldown"}
        trig.last_fired_at = ts
        result = trig.callback() if callable(trig.callback) else None
        return {
            "fired": True,
            "gesture": trig.gesture,
            "action_label": trig.action_label,
            "result": result,
        }

    def clear(self) -> int:
        count = len(self._triggers)
        self._triggers.clear()
        return count

    def list_triggers(self) -> dict[str, str]:
        return {k: v.action_label for k, v in self._triggers.items()}


class TutorialAutoPauseController:
    """Decides when to auto-pause/resume a tutorial video while the user performs a manual step."""

    def __init__(self, *, idle_threshold_s: float = 4.0, cooldown_s: float = 2.0) -> None:
        self.idle_threshold_s = max(1.0, float(idle_threshold_s))
        self.cooldown_s = max(0.5, float(cooldown_s))
        self.is_paused: bool = False
        self._last_change_ts: float = -999.0

    def evaluate(
        self,
        *,
        user_busy_seconds: float,
        step_completed: bool = False,
        now: float | None = None,
    ) -> str | None:
        ts = time.monotonic() if now is None else float(now)
        if (ts - self._last_change_ts) < self.cooldown_s:
            return None
        if not self.is_paused and not step_completed and user_busy_seconds >= self.idle_threshold_s:
            self.is_paused = True
            self._last_change_ts = ts
            return "pause"
        if self.is_paused and step_completed:
            self.is_paused = False
            self._last_change_ts = ts
            return "resume"
        return None


@dataclass(slots=True)
class ScreenClipPlan:
    duration_s: float = 3.0
    max_duration_s: float = 10.0
    persist_to_disk: bool = False
    active: bool = False
    started_at: float = 0.0
    frames_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def start(self, *, duration_s: float = 3.0, now: float | None = None) -> dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        self.duration_s = max(0.5, min(self.max_duration_s, float(duration_s)))
        self.persist_to_disk = False  # in-memory only unless explicitly authorized elsewhere
        self.active = True
        self.started_at = ts
        self.frames_count = 0
        return {"active": True, "duration_s": self.duration_s, "persist_to_disk": False}

    def record_frame(self, *, now: float | None = None) -> bool:
        if not self.active:
            return False
        ts = time.monotonic() if now is None else float(now)
        if (ts - self.started_at) >= self.duration_s:
            self.active = False
            return False
        self.frames_count += 1
        return True

    def stop(self) -> dict[str, Any]:
        self.active = False
        return {"active": False, "frames_count": self.frames_count, "duration_s": self.duration_s}


def validate_mobile_bridge_command(
    payload: Any,
    *,
    session_state: str = "listening",
) -> dict[str, Any]:
    """Validates remote Pocket-Dive-style commands arriving from an authenticated mobile companion."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "invalid_payload"}
    if str(session_state or "").strip().lower() in ("paused", "stopped"):
        return {"ok": False, "error": "session_not_active", "state": session_state}
    text = str(payload.get("text") or "").strip()[:300]
    source = str(payload.get("source") or "mobile_bridge").strip()[:48] or "mobile_bridge"
    if not text:
        return {"ok": False, "error": "empty_command"}
    return {"ok": True, "text": text, "source": source, "requires_confirmation": bool(payload.get("sensitive", False))}
