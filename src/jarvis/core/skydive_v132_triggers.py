"""Skydive v132 live coordinator for hands-free pending-action triggers.

Wraps :class:`jarvis.core.skydive_v128.HandsFreeActionTrigger` together with
:class:`jarvis.core.skydive_v127.IrreversibleActionGate` so that a detected
hands-free cue (``snap``, ``clap``, ``double_tap``, ``nod``, ``custom_voice``)
fires its registered callback at most once, routes irreversible actions through
the confirmation gate, and clears the binding after execution or cancellation.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from jarvis.core.skydive_v127 import GateDecision, IrreversibleActionGate
from jarvis.core.skydive_v128 import HandsFreeActionTrigger, PendingActionTriggerBinding

__all__ = [
    "TriggerKind",
    "VALID_TRIGGER_KINDS",
    "TriggerDispatchStatus",
    "TriggerDispatchResult",
    "LiveHandsFreeCoordinator",
]

TriggerKind = Literal["snap", "clap", "double_tap", "nod", "custom_voice"]
VALID_TRIGGER_KINDS: tuple[TriggerKind, ...] = (
    "snap",
    "clap",
    "double_tap",
    "nod",
    "custom_voice",
)
TriggerDispatchStatus = Literal[
    "executed",
    "awaiting_confirmation",
    "cancelled",
    "unarmed",
    "invalid_trigger",
]
TriggerCallback = Callable[[PendingActionTriggerBinding], Any]


def _action_text_for_binding(binding: PendingActionTriggerBinding) -> str:
    return binding.description or binding.action_id


@dataclass(frozen=True)
class TriggerDispatchResult:
    """Outcome of handling a hands-free cue or confirmation reply."""

    status: TriggerDispatchStatus
    trigger_kind: str
    binding: PendingActionTriggerBinding | None = None
    callback_result: Any = None
    gate_decision: GateDecision | None = None


class LiveHandsFreeCoordinator:
    """Coordinates one-shot hands-free triggers with an irreversible-action gate."""

    def __init__(
        self,
        *,
        trigger: HandsFreeActionTrigger | None = None,
        gate: IrreversibleActionGate | None = None,
    ) -> None:
        self.trigger = trigger if trigger is not None else HandsFreeActionTrigger()
        self.gate = gate if gate is not None else IrreversibleActionGate()
        self._callbacks: dict[TriggerKind, TriggerCallback] = {}
        self._pending_trigger_kind: TriggerKind | None = None
        self._pending_binding: PendingActionTriggerBinding | None = None
        self._pending_callback: TriggerCallback | None = None

    def arm(
        self,
        trigger_kind: TriggerKind,
        action_id: str,
        description: str,
        callback: TriggerCallback,
        *,
        now: float | None = None,
    ) -> PendingActionTriggerBinding:
        """Bind ``trigger_kind`` to a one-shot ``callback`` and pending action."""
        if trigger_kind not in VALID_TRIGGER_KINDS:
            raise ValueError(
                f"Unsupported trigger_kind {trigger_kind!r}; expected one of {VALID_TRIGGER_KINDS}"
            )
        clean_action_id = action_id.strip()
        if not clean_action_id:
            raise ValueError("action_id must not be empty")
        if not callable(callback):
            raise TypeError("callback must be callable")

        if self._pending_trigger_kind == trigger_kind:
            self._clear_pending(clear_gate=True)

        binding = self.trigger.arm(trigger_kind, clean_action_id, description, now=now)
        self._callbacks[trigger_kind] = callback
        return binding

    def disarm(self, trigger_kind: str) -> bool:
        """Cancel an armed or awaiting-confirmation binding for ``trigger_kind``."""
        removed_binding = self.trigger.disarm(trigger_kind)
        removed_callback = self._callbacks.pop(trigger_kind, None) is not None  # type: ignore[arg-type]
        removed_pending = False
        if self._pending_trigger_kind == trigger_kind:
            self._clear_pending(clear_gate=True)
            removed_pending = True
        return removed_binding or removed_callback or removed_pending

    def handle_trigger(self, trigger_kind: str) -> TriggerDispatchResult:
        """Handle a detected hands-free cue, firing at most once."""
        if trigger_kind not in VALID_TRIGGER_KINDS:
            return TriggerDispatchResult(status="invalid_trigger", trigger_kind=trigger_kind)

        binding = self.trigger.fire(trigger_kind)
        callback = self._callbacks.pop(trigger_kind, None)  # type: ignore[arg-type]
        if binding is None:
            if self._pending_trigger_kind == trigger_kind and self._pending_binding is not None:
                return TriggerDispatchResult(
                    status="awaiting_confirmation",
                    trigger_kind=trigger_kind,
                    binding=self._pending_binding,
                )
            return TriggerDispatchResult(status="unarmed", trigger_kind=trigger_kind)

        decision = self.gate.evaluate(_action_text_for_binding(binding))
        if decision.requires_confirmation and not decision.allowed:
            self._pending_trigger_kind = trigger_kind  # type: ignore[assignment]
            self._pending_binding = binding
            self._pending_callback = callback
            return TriggerDispatchResult(
                status="awaiting_confirmation",
                trigger_kind=trigger_kind,
                binding=binding,
                gate_decision=decision,
            )

        callback_result = callback(binding) if callback is not None else None
        return TriggerDispatchResult(
            status="executed",
            trigger_kind=trigger_kind,
            binding=binding,
            callback_result=callback_result,
            gate_decision=decision,
        )

    def confirm(self, reply: str) -> TriggerDispatchResult:
        """Resolve a pending irreversible trigger using the user's confirmation reply."""
        if self._pending_trigger_kind is None or self._pending_binding is None:
            return TriggerDispatchResult(status="unarmed", trigger_kind="")

        trigger_kind = self._pending_trigger_kind
        binding = self._pending_binding
        callback = self._pending_callback

        approved = self.gate.handle_confirmation_reply(reply)
        if approved:
            self._clear_pending(clear_gate=False)
            decision = self.gate.evaluate(_action_text_for_binding(binding))
            callback_result = callback(binding) if callback is not None else None
            return TriggerDispatchResult(
                status="executed",
                trigger_kind=trigger_kind,
                binding=binding,
                callback_result=callback_result,
                gate_decision=decision,
            )

        if self.gate.pending_action is None:
            self._clear_pending(clear_gate=False)
            return TriggerDispatchResult(
                status="cancelled",
                trigger_kind=trigger_kind,
                binding=binding,
            )

        return TriggerDispatchResult(
            status="awaiting_confirmation",
            trigger_kind=trigger_kind,
            binding=binding,
        )

    def armed_triggers(self) -> list[PendingActionTriggerBinding]:
        """Return currently armed (not yet fired) trigger bindings."""
        return self.trigger.armed_triggers()

    def pending_confirmation(self) -> PendingActionTriggerBinding | None:
        """Return the fired binding currently awaiting confirmation, if any."""
        return self._pending_binding

    def clear(self) -> int:
        """Disarm all triggers and clear any pending confirmation."""
        count = 0
        for binding in self.trigger.armed_triggers():
            if self.disarm(binding.trigger_kind):
                count += 1
        if self._pending_trigger_kind is not None:
            self._clear_pending(clear_gate=True)
            count += 1
        self._callbacks.clear()
        return count

    def _clear_pending(self, *, clear_gate: bool) -> None:
        binding = self._pending_binding
        self._pending_trigger_kind = None
        self._pending_binding = None
        self._pending_callback = None
        if clear_gate and binding is not None:
            action_text = _action_text_for_binding(binding)
            if self.gate.pending_action == action_text:
                self.gate.pending_action = None
                self.gate.pending_category = None
