"""Direct multimodal vision loop without rigid DOM/CSS/XPath selectors (v145).

Implements a Skydive-style observe → reason → act → verify loop that operates
over full-frame images and recent action history via injectable callbacks.
Includes:

- Adaptive frame digesting (``blake2b``) to detect unchanged screens.
- Stall recovery that emits an explicit Spanish ``replan_hint`` after
  ``stall_threshold`` consecutive similar actions fail to change the screen.
- Confidence floor (``min_confidence``) that pauses with ``await_user`` instead
  of guessing.
- Cooperative cancellation via ``cancel_event`` and bounded ``max_steps``.
- Optional ``IrreversibleActionGate`` integration (``skydive_v127``) before
  executing critical actions.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from jarvis.core.skydive_v127 import IrreversibleActionGate

VisionLoopActionKind = Literal[
    "click",
    "type",
    "hotkey",
    "scroll",
    "done",
    "await_user",
    "replan",
]

VisionLoopStatus = Literal[
    "completed",
    "awaiting_user",
    "cancelled",
    "max_steps",
    "error",
]

_VALID_ACTION_KINDS: frozenset[str] = frozenset(
    {"click", "type", "hotkey", "scroll", "done", "await_user", "replan"}
)
_EXECUTABLE_KINDS: frozenset[str] = frozenset({"click", "type", "hotkey", "scroll"})

__all__ = [
    "VisionLoopActionKind",
    "VisionLoopStatus",
    "CancelEventLike",
    "FrameObservation",
    "VisionLoopAction",
    "VisionLoopStepRecord",
    "VisionLoopResult",
    "DirectMultimodalVisionLoop",
    "compute_frame_digest",
    "actions_are_similar",
    "build_replan_hint_es",
]


class CancelEventLike(Protocol):
    """Minimal protocol satisfied by ``threading.Event`` and test fakes."""

    def is_set(self) -> bool: ...


def compute_frame_digest(frame_bytes: bytes, *, digest_size: int = 16) -> str:
    """Compute a fast deterministic ``blake2b`` hex digest for raw frame bytes."""
    if not (1 <= digest_size <= 64):
        raise ValueError("digest_size must be between 1 and 64 bytes")
    return hashlib.blake2b(bytes(frame_bytes), digest_size=digest_size).hexdigest()


@dataclass(frozen=True)
class FrameObservation:
    """Single full-frame visual observation passed to the multimodal reasoner."""

    frame_bytes: bytes
    width: int
    height: int
    digest: str = ""
    timestamp: float = field(default_factory=time.time)
    window_title: str = ""

    def __post_init__(self) -> None:
        if not self.digest:
            object.__setattr__(self, "digest", compute_frame_digest(self.frame_bytes))

    def pixel_coords(self, x_norm: float, y_norm: float) -> tuple[int, int]:
        """Convert normalized ``[0.0, 1.0]`` coordinates to pixel coordinates."""
        xn = min(1.0, max(0.0, float(x_norm)))
        yn = min(1.0, max(0.0, float(y_norm)))
        max_x = max(0, int(self.width) - 1)
        max_y = max(0, int(self.height) - 1)
        return (round(xn * max_x), round(yn * max_y))

    def metadata_dict(self) -> dict[str, Any]:
        """Return JSON-safe metadata omitting raw ``frame_bytes``."""
        return {
            "width": self.width,
            "height": self.height,
            "digest": self.digest,
            "timestamp": self.timestamp,
            "window_title": self.window_title,
            "byte_len": len(self.frame_bytes),
        }


@dataclass(frozen=True)
class VisionLoopAction:
    """Action proposed by the direct multimodal vision model."""

    kind: VisionLoopActionKind
    x_norm: float | None = None
    y_norm: float | None = None
    text: str = ""
    reason: str = ""
    confidence: float = 1.0

    def __post_init__(self) -> None:
        if self.kind not in _VALID_ACTION_KINDS:
            raise ValueError(f"Unsupported VisionLoopAction kind: {self.kind!r}")
        conf = float(self.confidence)
        if not math.isfinite(conf):
            conf = 0.0
        conf = min(1.0, max(0.0, conf))
        object.__setattr__(self, "confidence", conf)

    @property
    def is_executable(self) -> bool:
        """Return True when the action performs a real UI interaction."""
        return self.kind in _EXECUTABLE_KINDS

    def describe_for_gate(self) -> str:
        """Build a concise description string for ``IrreversibleActionGate``."""
        parts = [part.strip() for part in (self.reason, self.text) if part and part.strip()]
        return " ".join(parts) if parts else self.kind

    def summary_es(self) -> str:
        """Short Spanish description of this action for stall/replan hints."""
        if self.kind == "click" and self.x_norm is not None and self.y_norm is not None:
            return f"clic en ({self.x_norm:.2f}, {self.y_norm:.2f})"
        if self.kind == "type":
            snippet = self.text.strip()[:28]
            return f"escribir «{snippet}»" if snippet else "escribir texto"
        if self.kind == "hotkey":
            combo = self.text.strip()
            return f"atajo {combo}" if combo else "atajo de teclado"
        if self.kind == "scroll":
            detail = self.text.strip()
            return f"scroll {detail}" if detail else "scroll"
        return self.kind


def actions_are_similar(
    a: VisionLoopAction,
    b: VisionLoopAction,
    *,
    coord_tolerance: float = 0.04,
) -> bool:
    """Return True if two executable actions target essentially the same input."""
    if not a.is_executable or not b.is_executable:
        return False
    if a.kind != b.kind:
        return False
    if a.kind == "click":
        if a.x_norm is None and b.x_norm is None and a.y_norm is None and b.y_norm is None:
            return True
        if a.x_norm is None or b.x_norm is None or a.y_norm is None or b.y_norm is None:
            return False
        return (
            abs(float(a.x_norm) - float(b.x_norm)) <= coord_tolerance
            and abs(float(a.y_norm) - float(b.y_norm)) <= coord_tolerance
        )
    if a.kind in {"type", "hotkey"}:
        return a.text.strip().lower() == b.text.strip().lower()
    # scroll
    same_text = a.text.strip().lower() == b.text.strip().lower()
    if a.x_norm is not None and b.x_norm is not None and a.y_norm is not None and b.y_norm is not None:
        same_pos = (
            abs(float(a.x_norm) - float(b.x_norm)) <= coord_tolerance
            and abs(float(a.y_norm) - float(b.y_norm)) <= coord_tolerance
        )
        return same_text and same_pos
    return same_text


def build_replan_hint_es(
    action: VisionLoopAction,
    *,
    stalled_count: int,
    window_title: str = "",
) -> str:
    """Generate an explicit Spanish replanning hint after repeated stalled actions."""
    win_ctx = f" en «{window_title.strip()}»" if window_title and window_title.strip() else ""
    return (
        f"La pantalla no cambió tras {stalled_count} intentos similares "
        f"({action.summary_es()}){win_ctx}. "
        "Revisa la imagen completa y elige una alternativa visual distinta "
        "(otro control, menú, desplazamiento o atajo) en lugar de repetir la misma acción."
    )


@dataclass(frozen=True)
class VisionLoopStepRecord:
    """Audit record for one iteration of ``DirectMultimodalVisionLoop``."""

    step_index: int
    observation_digest: str
    window_title: str
    action: VisionLoopAction
    replan_hint_used: str = ""
    executed: bool = False
    act_result: dict[str, Any] = field(default_factory=dict)
    next_observation_digest: str = ""
    screen_changed: bool | None = None
    stalled_count: int = 0
    timestamp: float = field(default_factory=time.time)


@dataclass
class VisionLoopResult:
    """Terminal result returned by ``DirectMultimodalVisionLoop.run(...)``."""

    ok: bool
    status: VisionLoopStatus
    steps: list[VisionLoopStepRecord] = field(default_factory=list)
    final_observation: FrameObservation | None = None
    final_action: VisionLoopAction | None = None
    message: str = ""
    requires_confirmation: bool = False
    confirmation_prompt_es: str = ""
    replan_count: int = 0
    stall_events: int = 0
    error: str = ""


CaptureFn = Callable[[], FrameObservation]
ReasonFn = Callable[
    [FrameObservation, Sequence[VisionLoopStepRecord], str, str],
    VisionLoopAction,
]
ActFn = Callable[[VisionLoopAction, FrameObservation], Any]


def _normalize_act_result(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    return {"value": raw}


class DirectMultimodalVisionLoop:
    """Selector-free observe → reason → act vision loop with stall recovery."""

    def __init__(
        self,
        capture_fn: CaptureFn,
        reason_fn: ReasonFn,
        act_fn: ActFn,
        *,
        max_steps: int = 12,
        min_confidence: float = 0.55,
        stall_threshold: int = 2,
        history_window: int = 8,
        coord_tolerance: float = 0.04,
        confirmation_gate: IrreversibleActionGate | None = None,
        cancel_event: CancelEventLike | None = None,
        digest_size: int = 16,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        if not (0.0 <= min_confidence <= 1.0):
            raise ValueError("min_confidence must be in [0.0, 1.0]")
        if stall_threshold < 1:
            raise ValueError("stall_threshold must be >= 1")
        if history_window < 1:
            raise ValueError("history_window must be >= 1")
        if coord_tolerance < 0.0:
            raise ValueError("coord_tolerance must be >= 0.0")
        if not (4 <= digest_size <= 64):
            raise ValueError("digest_size must be between 4 and 64 bytes")

        self._capture_fn = capture_fn
        self._reason_fn = reason_fn
        self._act_fn = act_fn
        self.max_steps = int(max_steps)
        self.min_confidence = float(min_confidence)
        self.stall_threshold = int(stall_threshold)
        self.history_window = int(history_window)
        self.coord_tolerance = float(coord_tolerance)
        self._confirmation_gate = confirmation_gate
        self._cancel_event = cancel_event
        self.digest_size = int(digest_size)

    def _ensure_observation(self, obs: FrameObservation) -> FrameObservation:
        if obs.digest:
            return obs
        return FrameObservation(
            frame_bytes=obs.frame_bytes,
            width=obs.width,
            height=obs.height,
            digest=compute_frame_digest(obs.frame_bytes, digest_size=self.digest_size),
            timestamp=obs.timestamp,
            window_title=obs.window_title,
        )

    @staticmethod
    def _is_cancelled(event: CancelEventLike | None) -> bool:
        return bool(event is not None and event.is_set())

    def run(
        self,
        goal: str,
        *,
        cancel_event: CancelEventLike | None = None,
    ) -> VisionLoopResult:
        """Execute the direct multimodal vision loop for ``goal``."""
        active_cancel = cancel_event if cancel_event is not None else self._cancel_event
        steps: list[VisionLoopStepRecord] = []
        replan_count = 0
        stall_events = 0
        stalled_count = 0
        last_stalled_action: VisionLoopAction | None = None
        pending_replan_hint = ""
        current_obs: FrameObservation | None = None

        if self._is_cancelled(active_cancel):
            return VisionLoopResult(
                ok=False,
                status="cancelled",
                steps=steps,
                message="Ejecución cancelada antes de iniciar.",
            )

        try:
            current_obs = self._ensure_observation(self._capture_fn())
        except Exception as exc:
            return VisionLoopResult(
                ok=False,
                status="error",
                steps=steps,
                error=f"{type(exc).__name__}: {exc}",
                message="Error al capturar la pantalla inicial.",
            )

        for step_index in range(1, self.max_steps + 1):
            if self._is_cancelled(active_cancel):
                return VisionLoopResult(
                    ok=False,
                    status="cancelled",
                    steps=steps,
                    final_observation=current_obs,
                    replan_count=replan_count,
                    stall_events=stall_events,
                    message="Ejecución cancelada por el usuario.",
                )

            history_slice = list(steps[-self.history_window :])
            hint_for_step = pending_replan_hint

            try:
                action = self._reason_fn(current_obs, history_slice, goal, hint_for_step)
            except Exception as exc:
                return VisionLoopResult(
                    ok=False,
                    status="error",
                    steps=steps,
                    final_observation=current_obs,
                    replan_count=replan_count,
                    stall_events=stall_events,
                    error=f"{type(exc).__name__}: {exc}",
                    message="Error al razonar sobre la observación visual.",
                )

            if self._is_cancelled(active_cancel):
                return VisionLoopResult(
                    ok=False,
                    status="cancelled",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=action,
                    replan_count=replan_count,
                    stall_events=stall_events,
                    message="Ejecución cancelada antes de actuar.",
                )

            # Explicit pause requested by the model.
            if action.kind == "await_user":
                steps.append(
                    VisionLoopStepRecord(
                        step_index=step_index,
                        observation_digest=current_obs.digest,
                        window_title=current_obs.window_title,
                        action=action,
                        replan_hint_used=hint_for_step,
                        executed=False,
                    )
                )
                return VisionLoopResult(
                    ok=True,
                    status="awaiting_user",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=action,
                    message=action.reason or "Se requiere aclaración del usuario para continuar.",
                    replan_count=replan_count,
                    stall_events=stall_events,
                )

            # Model requested an explicit replan turn (no UI action executed).
            if action.kind == "replan":
                replan_count += 1
                next_hint = pending_replan_hint
                if action.reason.strip():
                    next_hint = (
                        f"{pending_replan_hint} Motivo de replanificación: {action.reason.strip()}".strip()
                        if pending_replan_hint
                        else f"Replanificación solicitada: {action.reason.strip()}"
                    )
                pending_replan_hint = next_hint
                steps.append(
                    VisionLoopStepRecord(
                        step_index=step_index,
                        observation_digest=current_obs.digest,
                        window_title=current_obs.window_title,
                        action=action,
                        replan_hint_used=hint_for_step,
                        executed=False,
                        stalled_count=stalled_count,
                    )
                )
                continue

            # Confidence floor: pause and ask instead of guessing.
            if action.confidence < self.min_confidence:
                pause_reason = (
                    f"Confianza insuficiente ({action.confidence:.2f} < {self.min_confidence:.2f}) "
                    f"para «{action.summary_es()}»"
                    + (f": {action.reason}" if action.reason else ".")
                )
                pause_action = VisionLoopAction(
                    kind="await_user",
                    x_norm=action.x_norm,
                    y_norm=action.y_norm,
                    text=action.text,
                    reason=pause_reason,
                    confidence=action.confidence,
                )
                steps.append(
                    VisionLoopStepRecord(
                        step_index=step_index,
                        observation_digest=current_obs.digest,
                        window_title=current_obs.window_title,
                        action=action,
                        replan_hint_used=hint_for_step,
                        executed=False,
                    )
                )
                return VisionLoopResult(
                    ok=True,
                    status="awaiting_user",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=pause_action,
                    message=pause_reason,
                    replan_count=replan_count,
                    stall_events=stall_events,
                )

            # Goal complete.
            if action.kind == "done":
                steps.append(
                    VisionLoopStepRecord(
                        step_index=step_index,
                        observation_digest=current_obs.digest,
                        window_title=current_obs.window_title,
                        action=action,
                        replan_hint_used=hint_for_step,
                        executed=False,
                    )
                )
                return VisionLoopResult(
                    ok=True,
                    status="completed",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=action,
                    message=action.reason or "Objetivo completado.",
                    replan_count=replan_count,
                    stall_events=stall_events,
                )

            # Optional irreversible action gate before executing UI action.
            if self._confirmation_gate is not None:
                gate_decision = self._confirmation_gate.evaluate(action.describe_for_gate())
                if not gate_decision.allowed:
                    pause_action = VisionLoopAction(
                        kind="await_user",
                        x_norm=action.x_norm,
                        y_norm=action.y_norm,
                        text=action.text,
                        reason=gate_decision.prompt_es,
                        confidence=action.confidence,
                    )
                    steps.append(
                        VisionLoopStepRecord(
                            step_index=step_index,
                            observation_digest=current_obs.digest,
                            window_title=current_obs.window_title,
                            action=action,
                            replan_hint_used=hint_for_step,
                            executed=False,
                        )
                    )
                    return VisionLoopResult(
                        ok=True,
                        status="awaiting_user",
                        steps=steps,
                        final_observation=current_obs,
                        final_action=pause_action,
                        message=gate_decision.prompt_es,
                        requires_confirmation=True,
                        confirmation_prompt_es=gate_decision.prompt_es,
                        replan_count=replan_count,
                        stall_events=stall_events,
                    )

            # Execute action on screen.
            try:
                raw_act_result = self._act_fn(action, current_obs)
            except Exception as exc:
                return VisionLoopResult(
                    ok=False,
                    status="error",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=action,
                    replan_count=replan_count,
                    stall_events=stall_events,
                    error=f"{type(exc).__name__}: {exc}",
                    message="Error al ejecutar la acción visual.",
                )

            if self._is_cancelled(active_cancel):
                steps.append(
                    VisionLoopStepRecord(
                        step_index=step_index,
                        observation_digest=current_obs.digest,
                        window_title=current_obs.window_title,
                        action=action,
                        replan_hint_used=hint_for_step,
                        executed=True,
                        act_result=_normalize_act_result(raw_act_result),
                    )
                )
                return VisionLoopResult(
                    ok=False,
                    status="cancelled",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=action,
                    replan_count=replan_count,
                    stall_events=stall_events,
                    message="Ejecución cancelada tras ejecutar la acción.",
                )

            # Capture post-action frame to verify visual state change via blake2b digest.
            try:
                next_obs = self._ensure_observation(self._capture_fn())
            except Exception as exc:
                steps.append(
                    VisionLoopStepRecord(
                        step_index=step_index,
                        observation_digest=current_obs.digest,
                        window_title=current_obs.window_title,
                        action=action,
                        replan_hint_used=hint_for_step,
                        executed=True,
                        act_result=_normalize_act_result(raw_act_result),
                    )
                )
                return VisionLoopResult(
                    ok=False,
                    status="error",
                    steps=steps,
                    final_observation=current_obs,
                    final_action=action,
                    replan_count=replan_count,
                    stall_events=stall_events,
                    error=f"{type(exc).__name__}: {exc}",
                    message="Error al capturar la pantalla tras la acción.",
                )

            screen_changed = next_obs.digest != current_obs.digest
            if screen_changed:
                stalled_count = 0
                last_stalled_action = None
                pending_replan_hint = ""
            else:
                if last_stalled_action is not None and actions_are_similar(
                    action,
                    last_stalled_action,
                    coord_tolerance=self.coord_tolerance,
                ):
                    stalled_count += 1
                else:
                    stalled_count = 1
                    last_stalled_action = action

                if stalled_count >= self.stall_threshold:
                    stall_events += 1
                    pending_replan_hint = build_replan_hint_es(
                        action,
                        stalled_count=stalled_count,
                        window_title=next_obs.window_title,
                    )
                else:
                    pending_replan_hint = ""

            steps.append(
                VisionLoopStepRecord(
                    step_index=step_index,
                    observation_digest=current_obs.digest,
                    window_title=current_obs.window_title,
                    action=action,
                    replan_hint_used=hint_for_step,
                    executed=True,
                    act_result=_normalize_act_result(raw_act_result),
                    next_observation_digest=next_obs.digest,
                    screen_changed=screen_changed,
                    stalled_count=stalled_count,
                )
            )
            current_obs = next_obs

        return VisionLoopResult(
            ok=False,
            status="max_steps",
            steps=steps,
            final_observation=current_obs,
            final_action=steps[-1].action if steps else None,
            replan_count=replan_count,
            stall_events=stall_events,
            message=f"Se alcanzó el límite de pasos ({self.max_steps}) sin completar el objetivo.",
        )
