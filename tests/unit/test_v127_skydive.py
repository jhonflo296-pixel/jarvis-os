"""Unit tests for v127 Skydive helpers."""

from __future__ import annotations

import pytest

from jarvis.core.skydive_v127 import (
    FastRiskProbe,
    IrreversibleActionGate,
    TemporalTickScheduler,
    ZeroRetentionStatus,
    classify_action_risk_tier,
    contains_stop_word,
    format_zero_retention_badge,
    is_irreversible_action,
    should_ignore_background_chatter,
)


class TestStopWordsAndChatterFilter:
    @pytest.mark.parametrize(
        "phrase",
        ["stop", "para", "detén", "deten", "cancela", "espera", "pausa", "wait", "pause"],
    )
    def test_stop_words_never_ignored(self, phrase: str) -> None:
        assert contains_stop_word(phrase) is True
        assert (
            should_ignore_background_chatter(
                phrase, multistep_active=True, confidence=0.1
            )
            is False
        )

    def test_background_chatter_ignored_during_multistep(self) -> None:
        assert should_ignore_background_chatter("mmm", multistep_active=True) is True
        assert should_ignore_background_chatter("jajaja", multistep_active=True) is True
        assert (
            should_ignore_background_chatter(
                "el partido de anoche estuvo loco", multistep_active=True, confidence=0.3
            )
            is True
        )
        assert (
            should_ignore_background_chatter("pásame la sal", multistep_active=True)
            is True
        )

    def test_direct_commands_and_questions_preserved(self) -> None:
        assert (
            should_ignore_background_chatter(
                "¿Qué estás haciendo ahora?", multistep_active=True
            )
            is False
        )
        assert (
            should_ignore_background_chatter(
                "What step are you on?", multistep_active=True
            )
            is False
        )
        assert (
            should_ignore_background_chatter(
                "Jarvis cambia el archivo", multistep_active=True
            )
            is False
        )
        assert (
            should_ignore_background_chatter(
                "No, mejor usa el otro botón", multistep_active=True
            )
            is False
        )


class TestIrreversibleActionGate:
    @pytest.mark.parametrize(
        "action",
        [
            "enviar correo a cliente@empresa.com",
            "send email to boss",
            "borrar permanentemente todos los archivos",
            "delete files permanently",
            "pagar factura con tarjeta 4242",
            "complete purchase of $99",
            "publicar video en youtube",
            "git push origin main",
            "cerrar sesión en Google",
            "formatear disco D:",
        ],
    )
    def test_detects_irreversible_actions(self, action: str) -> None:
        assert is_irreversible_action(action) is True

    @pytest.mark.parametrize(
        "action",
        [
            "leer correo de cliente",
            "solo borrador de email sin enviar",
            "show draft message",
            "listar archivos de la carpeta",
            "buscar precios de vuelos",
            "vista previa del video",
        ],
    )
    def test_avoids_false_positives(self, action: str) -> None:
        assert is_irreversible_action(action) is False

    def test_gate_requires_and_consumes_confirmation(self) -> None:
        gate = IrreversibleActionGate()
        decision = gate.evaluate("enviar correo al equipo")
        assert decision.allowed is False
        assert decision.requires_confirmation is True
        assert decision.category == "send_communication"
        assert "Confirmas" in decision.prompt_es

        assert gate.handle_confirmation_reply("sí, confirmo") is True
        approved = gate.evaluate("enviar correo al equipo")
        assert approved.allowed is True
        assert approved.requires_confirmation is False

        # Confirmation is one-shot.
        second = gate.evaluate("enviar correo al equipo")
        assert second.allowed is False
        assert gate.handle_confirmation_reply("no, cancela") is False
        assert gate.pending_action is None


class TestFastRiskProbe:
    def test_three_tiers_and_stage2_routing(self) -> None:
        probe = FastRiskProbe()

        low = probe.probe("leer resumen de notas")
        assert low.tier == "low"
        assert low.requires_stage2 is False
        assert classify_action_risk_tier("search local files") == "low"

        elevated = probe.probe("editar archivo config.yaml")
        assert elevated.tier == "elevated"
        assert elevated.requires_stage2 is True

        critical = probe.probe("borrar permanentemente base de datos")
        assert critical.tier == "critical"
        assert critical.requires_stage2 is True


class TestZeroRetentionBadge:
    def test_spanish_and_english_badges(self) -> None:
        es = ZeroRetentionStatus(language="es")
        badge_es = format_zero_retention_badge(es)
        assert "Cero retención" in badge_es
        assert "pantalla" in badge_es
        assert "micrófono" in badge_es
        assert "entrenamiento" in badge_es

        en = ZeroRetentionStatus(language="en")
        badge_en = format_zero_retention_badge(en)
        assert "Zero-retention" in badge_en
        assert "screen" in badge_en
        assert "mic" in badge_en
        assert "training" in badge_en


class TestTemporalTickScheduler:
    def test_aligned_ticks_without_drift(self) -> None:
        now = [100.0]
        scheduler = TemporalTickScheduler(interval_seconds=1.0, clock=lambda: now[0])

        assert scheduler.poll_due_tick() == 0
        assert scheduler.poll_due_tick() is None

        # Small jitter before next second should not emit a new tick.
        now[0] = 100.8
        assert scheduler.poll_due_tick() is None
        assert scheduler.next_tick_delay() == pytest.approx(0.2, abs=1e-6)

        # Even if caller runs late (102.35), tick index aligns to origin.
        now[0] = 102.35
        assert scheduler.poll_due_tick() == 2
        assert scheduler.next_tick_delay() == pytest.approx(0.65, abs=1e-6)

        now[0] = 103.01
        assert scheduler.poll_due_tick() == 3

    def test_rejects_non_positive_interval(self) -> None:
        with pytest.raises(ValueError):
            TemporalTickScheduler(interval_seconds=0.0)
