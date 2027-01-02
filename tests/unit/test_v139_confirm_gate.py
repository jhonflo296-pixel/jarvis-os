"""Unit tests for v139 real confirmation gate on irreversible actions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jarvis.core.skydive_v127 import IrreversibleActionGate
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    check_irreversible_gate_v139,
    register_visual_agent_tools,
)


class _CountingCaptureService:
    screen_enabled = True

    def __init__(self) -> None:
        self.calls = 0

    def capture_screen(self, **_kw: Any) -> dict[str, Any]:
        self.calls += 1
        return {
            "ok": True,
            "jpeg_bytes": b"fake-jpeg",
            "width": 1920,
            "height": 1080,
            "window_title": "Gmail - Google Chrome",
            "screen_changed": True,
        }


class _EmptySecrets:
    def get_secret(self, _key: str) -> str | None:
        return None


def _build_registry(tmp_path: Path) -> tuple[InMemoryToolRegistry, _CountingCaptureService]:
    capture = _CountingCaptureService()
    registry = InMemoryToolRegistry()
    register_visual_agent_tools(
        registry,
        capture_service=capture,  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        data_dir=tmp_path,
    )
    return registry, capture


_IRREVERSIBLE_CASES = [
    ("enviar correo a cliente@empresa.com", "send_communication"),
    ("borrar permanentemente todos los archivos del proyecto", "permanent_delete"),
    ("pagar factura de 250 dolares con tarjeta", "financial_transaction"),
    ("publicar video en youtube", "publish_or_upload"),
]


@pytest.mark.parametrize(("goal", "expected_category"), _IRREVERSIBLE_CASES)
def test_check_irreversible_gate_v139_helper(goal: str, expected_category: str) -> None:
    # Default (enforce=False) never blocks
    passive = check_irreversible_gate_v139(goal, user_confirmed=False, enforce=False)
    assert passive["paused"] is False
    assert passive["allowed"] is True
    assert passive["blocker_type"] == "none"
    assert passive["risk_probe_v127"]["requires_confirmation"] is True
    assert passive["risk_probe_v127"]["category"] == expected_category

    # Enforced without confirmation pauses with Spanish prompt
    enforced = check_irreversible_gate_v139(goal, user_confirmed=False, enforce=True)
    assert enforced["paused"] is True
    assert enforced["allowed"] is False
    assert enforced["blocker_type"] == "irreversible_confirmation"
    assert "Confirmas" in enforced["user_action_prompt"]
    assert enforced["user_action_prompt"] == enforced["risk_probe_v127"]["prompt_es"]

    # Enforced with user_confirmed=True allows execution
    confirmed = check_irreversible_gate_v139(goal, user_confirmed=True, enforce=True)
    assert confirmed["paused"] is False
    assert confirmed["allowed"] is True
    assert confirmed["blocker_type"] == "none"
    assert confirmed["user_action_prompt"] == ""


def test_check_irreversible_gate_v139_respects_injected_gate() -> None:
    gate = IrreversibleActionGate()
    goal = "enviar correo al director"

    first = check_irreversible_gate_v139(goal, enforce=True, gate=gate)
    assert first["paused"] is True
    assert first["blocker_type"] == "irreversible_confirmation"

    assert gate.handle_confirmation_reply("sí, confirmo") is True
    second = check_irreversible_gate_v139(goal, enforce=True, gate=gate)
    assert second["paused"] is False
    assert second["allowed"] is True
    assert second["blocker_type"] == "none"
    assert second["risk_probe_v127"]["requires_confirmation"] is False


@pytest.mark.parametrize(("goal", "expected_category"), _IRREVERSIBLE_CASES)
def test_operate_screen_and_web_pauses_before_execution_when_enforced(
    tmp_path: Path,
    goal: str,
    expected_category: str,
) -> None:
    registry, capture = _build_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler(
        {
            "goal": goal,
            "dry_run": True,
            "speed": "turbo",
            "enforce_confirmation_gate": True,
            "user_confirmed": False,
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "No debe ejecutarse sin confirmación.",
                }
            ],
        }
    )
    assert out["ok"] is True
    assert out["status"] == "awaiting_user_input"
    assert out["blocker_type"] == "irreversible_confirmation"
    assert out["can_resume"] is True
    assert out["steps_completed"] == 0
    assert out["steps_log"] == []
    assert "Confirmas" in out["user_action_prompt"]
    assert out["user_action_prompt"] == out["risk_probe_v127"]["prompt_es"]
    assert out["risk_probe_v127"]["tier"] == "critical"
    assert out["risk_probe_v127"]["requires_confirmation"] is True
    assert out["risk_probe_v127"]["category"] == expected_category
    assert capture.calls == 0

    # Verify tool verifier accepts the awaiting_user_input pause cleanly
    assert tool.verifier is not None
    verification = tool.verifier({}, out)
    assert verification.verified is True


@pytest.mark.parametrize(("goal", "expected_category"), _IRREVERSIBLE_CASES)
def test_operate_screen_and_web_allows_execution_after_user_confirmed(
    tmp_path: Path,
    goal: str,
    expected_category: str,
) -> None:
    registry, _capture = _build_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler(
        {
            "goal": goal,
            "dry_run": True,
            "speed": "turbo",
            "enforce_confirmation_gate": True,
            "user_confirmed": True,
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "Ejecución simulada tras confirmación.",
                }
            ],
        }
    )
    assert out["ok"] is True
    assert out["status"] == "completed"
    assert out["risk_probe_v127"]["category"] == expected_category


def test_operate_screen_and_web_default_mode_has_no_regression(tmp_path: Path) -> None:
    registry, _capture = _build_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    # v165: default enforce_confirmation_gate is now True for critical goals
    paused = tool.handler(
        {
            "goal": "enviar correo al equipo",
            "dry_run": True,
            "speed": "turbo",
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "Por defecto pausa antes de acción crítica.",
                }
            ],
        }
    )
    assert paused["ok"] is True
    assert paused["status"] == "awaiting_user_input"
    assert paused["blocker_type"] == "irreversible_confirmation"
    assert paused["risk_probe_v127"]["requires_confirmation"] is True
    assert paused["risk_probe_v127"]["category"] == "send_communication"

    # Explicit enforce_confirmation_gate=False still allows non-enforced simulation
    out = tool.handler(
        {
            "goal": "enviar correo al equipo",
            "dry_run": True,
            "speed": "turbo",
            "enforce_confirmation_gate": False,
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "Con enforce=False explícito, permite simulación.",
                }
            ],
        }
    )
    assert out["ok"] is True
    assert out["status"] == "completed"
    assert out["risk_probe_v127"]["requires_confirmation"] is True
    assert out["risk_probe_v127"]["category"] == "send_communication"


def test_operate_screen_and_web_enforced_does_not_pause_low_risk(tmp_path: Path) -> None:
    registry, _capture = _build_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler(
        {
            "goal": "leer correo de soporte",
            "dry_run": True,
            "speed": "turbo",
            "enforce_confirmation_gate": True,
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "Lectura de bajo riesgo permitida.",
                }
            ],
        }
    )
    assert out["ok"] is True
    assert out["status"] == "completed"
    assert out["risk_probe_v127"]["requires_confirmation"] is False
