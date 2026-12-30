"""Unit tests for Skydive v132 LiveHandsFreeCoordinator."""

from __future__ import annotations

import pytest

from jarvis.core.skydive_v127 import IrreversibleActionGate
from jarvis.core.skydive_v128 import HandsFreeActionTrigger, PendingActionTriggerBinding
from jarvis.core.skydive_v132_triggers import (
    VALID_TRIGGER_KINDS,
    LiveHandsFreeCoordinator,
)


class TestLiveHandsFreeCoordinatorArmAndFire:
    @pytest.mark.parametrize("kind", VALID_TRIGGER_KINDS)
    def test_all_supported_trigger_kinds_fire_once(self, kind: str) -> None:
        coord = LiveHandsFreeCoordinator()
        calls: list[PendingActionTriggerBinding] = []

        binding = coord.arm(
            kind,  # type: ignore[arg-type]
            f"act-{kind}",
            "Tomar captura de pantalla",
            lambda b: (calls.append(b), f"ok:{b.action_id}")[1],
            now=1.0,
        )
        assert binding.trigger_kind == kind
        assert coord.armed_triggers() == [binding]

        first = coord.handle_trigger(kind)
        assert first.status == "executed"
        assert first.binding == binding
        assert first.callback_result == f"ok:act-{kind}"
        assert first.gate_decision is not None and first.gate_decision.allowed is True
        assert calls == [binding]
        assert coord.armed_triggers() == []

        second = coord.handle_trigger(kind)
        assert second.status == "unarmed"
        assert second.binding is None
        assert len(calls) == 1

    def test_invalid_inputs_rejected(self) -> None:
        coord = LiveHandsFreeCoordinator()
        with pytest.raises(ValueError):
            coord.arm("wave", "a1", "desc", lambda _b: None)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            coord.arm("snap", "   ", "desc", lambda _b: None)
        with pytest.raises(TypeError):
            coord.arm("snap", "a1", "desc", "not-callable")  # type: ignore[arg-type]

        res = coord.handle_trigger("wave")
        assert res.status == "invalid_trigger"

    def test_binding_cleared_even_if_callback_raises(self) -> None:
        coord = LiveHandsFreeCoordinator()
        attempts = 0

        def boom(_binding: PendingActionTriggerBinding) -> None:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("boom")

        coord.arm("snap", "boom-1", "Abrir notas", boom)
        with pytest.raises(RuntimeError, match="boom"):
            coord.handle_trigger("snap")

        assert attempts == 1
        assert coord.armed_triggers() == []
        assert coord.handle_trigger("snap").status == "unarmed"


class TestLiveHandsFreeCoordinatorDisarm:
    def test_disarm_prevents_execution(self) -> None:
        coord = LiveHandsFreeCoordinator()
        called = False

        def run(_b: PendingActionTriggerBinding) -> None:
            nonlocal called
            called = True

        coord.arm("clap", "photo-1", "Tomar foto", run, now=2.0)
        assert coord.disarm("clap") is True
        assert coord.disarm("clap") is False
        assert coord.armed_triggers() == []

        res = coord.handle_trigger("clap")
        assert res.status == "unarmed"
        assert called is False

    def test_disarm_cancels_pending_confirmation_and_clears_gate(self) -> None:
        gate = IrreversibleActionGate()
        coord = LiveHandsFreeCoordinator(gate=gate)
        calls: list[str] = []

        coord.arm("nod", "mail-1", "Enviar correo a gerencia", lambda b: calls.append(b.action_id))
        triggered = coord.handle_trigger("nod")
        assert triggered.status == "awaiting_confirmation"
        assert gate.pending_action == "Enviar correo a gerencia"
        assert coord.pending_confirmation() is not None

        assert coord.disarm("nod") is True
        assert coord.pending_confirmation() is None
        assert gate.pending_action is None

        confirmed = coord.confirm("sí")
        assert confirmed.status == "unarmed"
        assert calls == []

    def test_clear_disarms_armed_and_pending(self) -> None:
        gate = IrreversibleActionGate()
        coord = LiveHandsFreeCoordinator(gate=gate)
        coord.arm("snap", "s1", "Mostrar reloj", lambda _b: None)
        coord.arm("double_tap", "d1", "Borrar permanentemente archivos", lambda _b: None)

        assert coord.handle_trigger("double_tap").status == "awaiting_confirmation"
        cleared = coord.clear()
        assert cleared == 2
        assert coord.armed_triggers() == []
        assert coord.pending_confirmation() is None
        assert gate.pending_action is None


class TestLiveHandsFreeCoordinatorConfirmationGate:
    def test_irreversible_action_requires_confirmation_then_executes_once(self) -> None:
        trigger = HandsFreeActionTrigger()
        gate = IrreversibleActionGate()
        coord = LiveHandsFreeCoordinator(trigger=trigger, gate=gate)
        calls: list[str] = []

        coord.arm(
            "snap",
            "mail-99",
            "Enviar correo a cliente",
            lambda b: (calls.append(b.action_id), "sent")[1],
        )

        first = coord.handle_trigger("snap")
        assert first.status == "awaiting_confirmation"
        assert first.gate_decision is not None
        assert first.gate_decision.requires_confirmation is True
        assert first.gate_decision.allowed is False
        assert first.gate_decision.category == "send_communication"
        assert calls == []
        assert trigger.armed_triggers() == []
        assert coord.pending_confirmation() is not None

        # A repeated trigger while awaiting confirmation does not execute or drop state.
        repeated = coord.handle_trigger("snap")
        assert repeated.status == "awaiting_confirmation"
        assert calls == []

        # Ambiguous reply keeps confirmation pending.
        ambiguous = coord.confirm("mmm no sé")
        assert ambiguous.status == "awaiting_confirmation"
        assert calls == []
        assert coord.pending_confirmation() is not None

        # Affirmative reply executes once and clears pending state.
        approved = coord.confirm("sí confirmo")
        assert approved.status == "executed"
        assert approved.callback_result == "sent"
        assert approved.gate_decision is not None and approved.gate_decision.allowed is True
        assert calls == ["mail-99"]
        assert coord.pending_confirmation() is None
        assert gate.pending_action is None

        # Confirming again or re-firing does nothing.
        assert coord.confirm("sí").status == "unarmed"
        assert coord.handle_trigger("snap").status == "unarmed"
        assert len(calls) == 1

    def test_irreversible_action_cancelled_by_negative_reply(self) -> None:
        gate = IrreversibleActionGate()
        coord = LiveHandsFreeCoordinator(gate=gate)
        calls: list[str] = []

        coord.arm("custom_voice", "del-1", "Delete files permanently", lambda b: calls.append(b.action_id))
        first = coord.handle_trigger("custom_voice")
        assert first.status == "awaiting_confirmation"

        cancelled = coord.confirm("no, cancela")
        assert cancelled.status == "cancelled"
        assert cancelled.binding is not None and cancelled.binding.action_id == "del-1"
        assert coord.pending_confirmation() is None
        assert gate.pending_action is None
        assert calls == []

        assert coord.confirm("sí").status == "unarmed"
        assert calls == []

    def test_empty_description_falls_back_to_action_id_for_gate(self) -> None:
        coord = LiveHandsFreeCoordinator()
        calls: list[str] = []

        coord.arm("snap", "send_email", "", lambda b: calls.append(b.action_id))
        first = coord.handle_trigger("snap")
        assert first.status == "awaiting_confirmation"
        assert first.gate_decision is not None
        assert first.gate_decision.category == "send_communication"
        assert calls == []

        done = coord.confirm("confirmo")
        assert done.status == "executed"
        assert calls == ["send_email"]

    def test_rearming_same_trigger_clears_stale_pending_confirmation(self) -> None:
        gate = IrreversibleActionGate()
        coord = LiveHandsFreeCoordinator(gate=gate)
        calls: list[str] = []

        coord.arm("snap", "old-1", "Enviar correo viejo", lambda b: calls.append(b.action_id))
        assert coord.handle_trigger("snap").status == "awaiting_confirmation"

        coord.arm("snap", "new-1", "Abrir calculadora", lambda b: calls.append(b.action_id))
        assert coord.pending_confirmation() is None
        assert gate.pending_action is None

        res = coord.handle_trigger("snap")
        assert res.status == "executed"
        assert calls == ["new-1"]

    def test_reversible_trigger_does_not_clobber_pending_confirmation(self) -> None:
        gate = IrreversibleActionGate()
        coord = LiveHandsFreeCoordinator(gate=gate)
        calls: list[str] = []

        coord.arm("snap", "pay-1", "Pagar factura $50", lambda b: calls.append(b.action_id))
        coord.arm("clap", "view-1", "Mostrar resumen", lambda b: calls.append(b.action_id))

        assert coord.handle_trigger("snap").status == "awaiting_confirmation"
        assert coord.handle_trigger("clap").status == "executed"
        assert calls == ["view-1"]
        assert coord.pending_confirmation() is not None
        assert gate.pending_action == "Pagar factura $50"

        assert coord.confirm("adelante").status == "executed"
        assert calls == ["view-1", "pay-1"]
