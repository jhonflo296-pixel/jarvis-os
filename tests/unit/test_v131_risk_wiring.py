"""Unit tests for v127 FastRiskProbe / IrreversibleActionGate wiring into visual_agent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jarvis.core.skydive_v127 import FastRiskProbe, IrreversibleActionGate
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    evaluate_action_risk_v127,
    register_visual_agent_tools,
)


class _FakeCaptureService:
    screen_enabled = True

    def capture_screen(self, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "jpeg_bytes": b"fake-jpeg",
            "width": 1920,
            "height": 1080,
            "window_title": "Correo - Google Chrome",
            "screen_changed": True,
        }


class _EmptySecrets:
    def get_secret(self, _key: str) -> str | None:
        return None


def _build_registry(tmp_path: Path) -> InMemoryToolRegistry:
    registry = InMemoryToolRegistry()
    register_visual_agent_tools(
        registry,
        capture_service=_FakeCaptureService(),  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        data_dir=tmp_path,
    )
    return registry


def test_evaluate_action_risk_v127_low_elevated_critical() -> None:
    low = evaluate_action_risk_v127("leer correo de cliente")
    assert low == {
        "tier": "low",
        "requires_stage2": False,
        "requires_confirmation": False,
        "category": None,
        "prompt_es": "",
    }

    elevated = evaluate_action_risk_v127("editar archivo notas.txt")
    assert elevated == {
        "tier": "elevated",
        "requires_stage2": True,
        "requires_confirmation": False,
        "category": "state_change",
        "prompt_es": "",
    }

    critical = evaluate_action_risk_v127("enviar correo a cliente@empresa.com")
    assert critical["tier"] == "critical"
    assert critical["requires_stage2"] is True
    assert critical["requires_confirmation"] is True
    assert critical["category"] == "send_communication"
    assert "Confirmas" in critical["prompt_es"]


def test_evaluate_action_risk_v127_respects_injected_gate_and_probe() -> None:
    gate = IrreversibleActionGate()
    probe = FastRiskProbe()
    action = "borrar permanentemente todos los archivos"

    first = evaluate_action_risk_v127(action, gate=gate, probe=probe)
    assert first["tier"] == "critical"
    assert first["requires_stage2"] is True
    assert first["requires_confirmation"] is True
    assert first["category"] == "permanent_delete"
    assert first["prompt_es"]

    assert gate.handle_confirmation_reply("sí, confirmo") is True
    second = evaluate_action_risk_v127(action, gate=gate, probe=probe)
    assert second["tier"] == "critical"
    assert second["requires_stage2"] is True
    assert second["requires_confirmation"] is False
    assert second["category"] == "permanent_delete"
    assert second["prompt_es"] == ""


def test_operate_screen_and_web_attaches_risk_probe_v127_without_blocking(
    tmp_path: Path,
) -> None:
    registry = _build_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler(
        {
            "goal": "enviar correo al equipo",
            "dry_run": True,
            "speed": "turbo",
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "Simulación terminada.",
                }
            ],
        }
    )
    assert out["ok"] is True
    assert out["status"] == "completed"
    risk = out["risk_probe_v127"]
    assert risk["tier"] == "critical"
    assert risk["requires_stage2"] is True
    assert risk["requires_confirmation"] is True
    assert risk["category"] == "send_communication"
    assert "Confirmas" in risk["prompt_es"]


def test_operate_screen_and_web_low_risk_metadata(tmp_path: Path) -> None:
    registry = _build_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    out = tool.handler(
        {
            "goal": "leer correo de soporte",
            "dry_run": True,
            "speed": "turbo",
            "override_steps": [
                {
                    "status": "completed",
                    "action": "done",
                    "thought": "Lectura simulada.",
                }
            ],
        }
    )
    assert out["ok"] is True
    assert out["risk_probe_v127"] == {
        "tier": "low",
        "requires_stage2": False,
        "requires_confirmation": False,
        "category": None,
        "prompt_es": "",
    }
