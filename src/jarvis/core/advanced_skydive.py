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


def compute_2x2_tile_rects(bounds: dict[str, int], *, gap: int = 8) -> list[dict[str, int]]:
    """Computes 4 non-overlapping 2x2 window tile rectangles inside bounds."""
    left = int(bounds.get("left", 0))
    top = int(bounds.get("top", 0))
    width = max(2, int(bounds.get("width", 1280)))
    height = max(2, int(bounds.get("height", 720)))
    gx = min(max(0, int(gap)), max(0, width - 2))
    gy = min(max(0, int(gap)), max(0, height - 2))
    cell_w = max(1, (width - gx) // 2)
    cell_h = max(1, (height - gy) // 2)
    right_left = left + cell_w + gx
    bottom_top = top + cell_h + gy
    right_w = max(1, (left + width) - right_left)
    bottom_h = max(1, (top + height) - bottom_top)
    return [
        {"left": left, "top": top, "width": cell_w, "height": cell_h},
        {"left": right_left, "top": top, "width": right_w, "height": cell_h},
        {"left": left, "top": bottom_top, "width": cell_w, "height": bottom_h},
        {"left": right_left, "top": bottom_top, "width": right_w, "height": bottom_h},
    ]


@dataclass(frozen=True, slots=True)
class ModelSpeedProfile:
    """Model inference speed profile, separate from mouse_speed_preset."""

    preset: str
    label: str
    quota_multiplier_hint: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset": self.preset,
            "label": self.label,
            "quota_multiplier_hint": self.quota_multiplier_hint,
        }


_MODEL_SPEED_PROFILES: dict[str, ModelSpeedProfile] = {
    "deliberate": ModelSpeedProfile(preset="deliberate", label="Deliberate", quota_multiplier_hint=0.5),
    "balanced": ModelSpeedProfile(preset="balanced", label="Balanced", quota_multiplier_hint=1.0),
    "fastest": ModelSpeedProfile(preset="fastest", label="Fastest", quota_multiplier_hint=9.0),
}


def resolve_model_speed_profile(preset: str) -> dict[str, Any]:
    """Resolves a model speed preset to its profile dict, defaulting to 'balanced'."""
    key = str(preset or "").strip().lower()
    profile = _MODEL_SPEED_PROFILES.get(key, _MODEL_SPEED_PROFILES["balanced"])
    return profile.to_dict()


class ControlHandoffTracker:
    """Tracks whether the AI, user, pause, or stop currently owns control."""

    _LABELS: dict[str, str] = {
        "ai": "IA",
        "user": "Usuario",
        "paused": "Pausado",
        "stopped": "Detenido",
    }

    def __init__(self, *, initial_owner: str = "user", reason: str = "") -> None:
        key = str(initial_owner or "").strip().lower()
        self.owner: str = key if key in self._LABELS else "user"
        self.reason: str = str(reason or "").strip()[:120]

    def take_ai_control(self, reason: str = "") -> str:
        self.owner = "ai"
        self.reason = str(reason or "").strip()[:120]
        return self.owner

    def yield_to_user(self, reason: str = "") -> str:
        self.owner = "user"
        self.reason = str(reason or "").strip()[:120]
        return self.owner

    def pause(self, reason: str = "") -> str:
        self.owner = "paused"
        self.reason = str(reason or "").strip()[:120]
        return self.owner

    def stop(self, reason: str = "") -> str:
        self.owner = "stopped"
        self.reason = str(reason or "").strip()[:120]
        return self.owner

    def banner_text(self) -> str:
        base = f"Control: {self._LABELS.get(self.owner, 'Usuario')}"
        if self.reason:
            return f"{base} ({self.reason})"
        return base


def format_shortcut_hint_label(label: str, shortcut: str = "") -> str:
    """Formats a compact callout label with an optional inline keyboard shortcut."""
    clean_label = " ".join(str(label or "").strip().split())
    clean_shortcut = " ".join(str(shortcut or "").strip().split())
    if clean_label and clean_shortcut:
        return f"{clean_label} ({clean_shortcut})"
    if clean_label:
        return clean_label
    if clean_shortcut:
        return f"({clean_shortcut})"
    return ""
