"""Unit tests for v141 system-wide ResilienceGuard compatibility across canvas & general tools."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.intelligence.realtime_adaptation import ResilienceGuard


@pytest.mark.parametrize(
    ("tool_name", "res"),
    [
        # Normal user interruptions, stops, pauses, handoffs, permissions never trip circuits
        ("web_search", {"ok": False, "status": "stopped_by_user", "error": "Detenido por el usuario"}),
        ("open_or_focus_app", {"ok": False, "status": "paused", "error": "NOVA en pausa"}),
        ("control_chrome_tabs", {"ok": False, "status": "cancelled", "cancelled": True}),
        ("operate_screen_and_web", {"ok": False, "status": "yielded_to_user", "error": "Cedido al usuario"}),
        ("operate_screen_and_web", {"ok": False, "status": "awaiting_user_input", "error": ""}),
        ("guide_on_screen", {"ok": False, "status": "uncertain", "error": "No encontré el botón"}),
        ("guide_on_screen", {"ok": False, "status": "stale_target", "error": "La vista cambió"}),
        ("guide_on_screen", {"ok": False, "status": "privacy_blocked", "blocked": True, "error": "Bloqueado"}),
        ("draw_on_canvas", {"ok": False, "status": "stopped_by_user", "error": "STOP activo"}),
        ("draw_on_canvas", {"ok": False, "status": "partial", "error": "Trazo incompleto"}),
        ("draw_on_canvas", {"ok": False, "error": "Hay una orden local en ejecución; espera o detén la tarea."}),
        ("draw_on_canvas", {"ok": False, "error": "Tiempo de espera agotado en draw_on_canvas"}),
        ("operate_desktop_app", {"ok": False, "status": "verification_required", "error": "Sin confirmar"}),
        ("web_search", {"ok": False, "circuit_open": True, "error": "Circuito abierto"}),
    ],
)
def test_non_fault_outcomes_never_trip_circuit(tool_name: str, res: dict[str, Any]) -> None:
    assert ResilienceGuard.should_count_as_circuit_failure(tool_name, res) is False


def test_real_faults_and_unhandled_crashes_trip_circuit() -> None:
    assert ResilienceGuard.should_count_as_circuit_failure(
        "web_search", {"ok": False, "error": "ConnectionError: host unreachable"}
    ) is True
    assert ResilienceGuard.should_count_as_circuit_failure(
        "draw_on_canvas", {"ok": False, "unhandled_exception": True, "error": "RuntimeError: boom"}
    ) is True
    assert ResilienceGuard.should_count_as_circuit_failure(
        "guide_on_screen", {"ok": False, "fatal_error": True, "error": "Segfault"}
    ) is True


def test_reset_circuit_clears_single_or_all() -> None:
    g = ResilienceGuard(failure_threshold=2, cooldown_seconds=60.0)
    for _ in range(2):
        g.record_tool_outcome("tool_a", False, error="err")
        g.record_tool_outcome("tool_b", False, error="err")
    assert g.is_circuit_open("tool_a") is True
    assert g.is_circuit_open("tool_b") is True

    g.reset_circuit("tool_a")
    assert g.is_circuit_open("tool_a") is False
    assert g.is_circuit_open("tool_b") is True

    g.reset_circuit()
    assert g.is_circuit_open("tool_b") is False


def test_run_jarvis_tool_isolates_circuit_per_effective_tool() -> None:
    from jarvis.voice.live_session import LiveVoiceBridge

    guard = ResilienceGuard(failure_threshold=2, cooldown_seconds=60.0)
    # Trip ONLY 'web_search' — 'draw_on_canvas' and 'guide_on_screen' MUST stay open!
    guard.record_tool_outcome("web_search", False, error="err1")
    guard.record_tool_outcome("web_search", False, error="err2")
    assert guard.is_circuit_open("web_search") is True
    assert guard.is_circuit_open("run_jarvis_tool") is False
    assert guard.is_circuit_open("draw_on_canvas") is False

    bridge = object.__new__(LiveVoiceBridge)
    bridge.runtime = SimpleNamespace(
        realtime_adapter=SimpleNamespace(resilience=guard),
        voice=SimpleNamespace(latency_telemetry=None),
    )
    bridge._visual_op_lock = __import__("threading").RLock()
    bridge._local_text_inflight = False
    bridge._control_state = "active"
    bridge._voice_control_state = "active"
    bridge._visual_paused = False
    bridge._control_lock = __import__("threading").RLock()
    bridge._VISUAL_BOOST_TOOLS = frozenset()
    bridge._pending_user_handoff = None
    bridge._last_user_utterance = ""
    bridge._apply_truthful_verification_gate = lambda _name, r: r  # type: ignore[method-assign]

    res_blocked = asyncio.run(
        bridge._run_voice_tool_body("run_jarvis_tool", {"tool_name": "web_search", "query": "test"})
    )
    assert res_blocked.get("circuit_open") is True
    assert "web_search" in str(res_blocked.get("error") or "")

    # 'draw_on_canvas' via run_jarvis_tool is NOT blocked by 'web_search' being open!
    called: list[str] = []

    async def _fake_run(args: dict[str, Any]) -> dict[str, Any]:
        called.append(str(args.get("tool_name") or ""))
        return {"ok": True, "verified": True}

    bridge._dispatch_run_jarvis_tool = _fake_run  # type: ignore[method-assign]
    res_draw = asyncio.run(
        bridge._run_voice_tool_body("run_jarvis_tool", {"tool_name": "draw_on_canvas", "subject": "reloj"})
    )
    assert res_draw["ok"] is True
    assert called == ["draw_on_canvas"]
