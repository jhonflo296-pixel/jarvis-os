"""Unit tests for v143 unified Computer Use facade and Windows readiness probe."""

from __future__ import annotations

from typing import Any

from jarvis.core.computer_use import (
    ComputerUseController,
    describe_windows_permissions_es,
    probe_windows_computer_use_readiness,
)


def test_probe_windows_readiness_and_checklist() -> None:
    snap = probe_windows_computer_use_readiness(
        screen_enabled=True,
        screen_consent_active=True,
        keyboard_mouse_allowed=True,
    )
    data = snap.to_dict()
    assert data["is_windows"] is True
    assert data["send_input_available"] is True
    assert data["mss_available"] is True
    assert data["pil_available"] is True
    assert data["ready"] is True

    checklist = describe_windows_permissions_es(snap)
    assert len(checklist) == 5
    titles = " | ".join(item["permiso"] for item in checklist)
    assert "SendInput" in titles
    assert "UIPI" in titles
    assert "Micrófono" in titles


def test_probe_flags_disabled_consent_and_keyboard() -> None:
    snap = probe_windows_computer_use_readiness(
        screen_enabled=False,
        screen_consent_active=False,
        keyboard_mouse_allowed=False,
    )
    assert snap.can_observe is False
    assert snap.can_act is False
    assert snap.ready is False
    assert len(snap.warnings) >= 3


def test_controller_routes_observe_guide_draw_and_input() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    ctrl = ComputerUseController(
        capture_fn=lambda: {"ok": True, "width": 1920, "height": 1080},
        guide_fn=lambda p: calls.append(("guide", p)) or {"ok": True, "found": True},
        draw_fn=lambda p: calls.append(("draw", p)) or {"ok": True, "status": "completed", "strokes_drawn": 3},
        input_fn=lambda p: calls.append(("input", p)) or {"ok": True, "status": "completed"},
        operate_fn=lambda p: calls.append(("operate", p)) or {"ok": True, "status": "completed"},
    )

    r_obs = ctrl.execute("observe")
    assert r_obs.ok and r_obs.output["width"] == 1920

    r_guide = ctrl.execute("guide", {"goal": "Suscribirse"})
    assert r_guide.ok and r_guide.output["found"] is True

    r_draw = ctrl.execute("draw", {"target_app": "Paint", "subject": "reloj"})
    assert r_draw.ok and r_draw.output["strokes_drawn"] == 3

    r_click = ctrl.execute("click", {"x": 100, "y": 200, "goal": "Abrir menú"})
    assert r_click.ok and calls[-1][1]["action"] == "click"

    r_type = ctrl.execute("type", {"text": "hola mundo"})
    assert r_type.ok and calls[-1][1]["action"] == "type"

    r_hk = ctrl.execute("hotkey", {"keys": ["ctrl", "s"]})
    assert r_hk.ok and calls[-1][1]["action"] == "hotkey"


def test_controller_gates_irreversible_actions_until_confirmed() -> None:
    ran: list[str] = []
    ctrl = ComputerUseController(
        operate_fn=lambda p: ran.append(str(p.get("goal"))) or {"ok": True, "status": "completed"},
        enforce_confirmation_gate=True,
    )

    paused = ctrl.execute("operate", {"goal": "enviar correo a cliente"})
    assert paused.ok is True
    assert paused.status == "awaiting_user_input"
    assert paused.requires_confirmation is True
    assert paused.confirmation_prompt_es
    assert ran == []

    allowed = ctrl.execute("operate", {"goal": "enviar correo a cliente"}, user_confirmed=True)
    assert allowed.ok is True
    assert allowed.status == "completed"
    assert ran == ["enviar correo a cliente"]


def test_controller_unavailable_backend_and_exception_safety() -> None:
    ctrl = ComputerUseController(
        draw_fn=lambda _p: (_ for _ in ()).throw(RuntimeError("paint busy")),
    )
    missing = ctrl.execute("scroll", {"delta": -120})
    assert missing.ok is False and missing.status == "unavailable"

    err = ctrl.execute("draw", {"target_app": "Paint", "subject": "círculo"})
    assert err.ok is False and err.status == "error" and "RuntimeError" in err.error
