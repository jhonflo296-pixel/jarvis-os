"""Unit tests for v144 no-auto-send deterministic guard in live_session and windows_control."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.tools import windows_control as wc
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
)


def _make_stub_bridge(captured: list[tuple[str, dict[str, Any]]]) -> LiveVoiceBridge:
    bridge = object.__new__(LiveVoiceBridge)
    bridge.runtime = SimpleNamespace(
        realtime_adapter=None,
        voice=SimpleNamespace(latency_telemetry=None, command_ledger=None),
    )
    bridge._visual_op_lock = threading.RLock()
    bridge._local_text_inflight = False
    bridge._control_state = "active"
    bridge._voice_control_state = "active"
    bridge._visual_paused = False
    bridge._control_lock = threading.RLock()
    bridge._VISUAL_BOOST_TOOLS = frozenset()
    bridge._pending_user_handoff = None
    bridge._last_user_utterance = ""
    bridge._apply_truthful_verification_gate = lambda _name, r: r  # type: ignore[method-assign]

    async def _fake_delegated(name: str, args: dict[str, Any]) -> dict[str, Any]:
        captured.append((name, dict(args)))
        return {"ok": True, "verified": True, "mode": "instant_direct"}

    bridge._dispatch_delegated_tool = _fake_delegated  # type: ignore[method-assign]
    return bridge


@pytest.mark.parametrize(
    ("utterance", "expected_send"),
    [
        ("escribe hola", False),
        ("escribe hola en WhatsApp", False),
        ("escribe hola y envíalo", True),
        ("escribe hola sin enviar", False),
        ("escribe hola y no lo envíes", False),
        ("escribe hola sin pulsar enter", False),
        ("escribe hola y no presiones enter", False),
        ("manda buenas tardes", True),
        ("envía el mensaje", True),
        ("mándalo", True),
        ("escribe hola y pulsa enter", True),
        ("escribe hola y presiona enter", True),
        ("escribe hola y dale enter", True),
        ("type hello", False),
        ("type hello and send", True),
        ("type hello and press enter", True),
        ("type hello, don't send", False),
        ("type hello without sending", False),
        ("type hello don't press enter", False),
        ("", False),
    ],
)
def test_user_explicitly_requested_send_matrix(utterance: str, expected_send: bool) -> None:
    assert LiveVoiceBridge._user_explicitly_requested_send(utterance) is expected_send


@pytest.mark.parametrize(
    ("utterance", "model_args", "expected_press_enter", "expected_suppressed"),
    [
        ("escribe hola", {"text": "hola"}, False, False),
        ("escribe hola", {"text": "hola", "press_enter": True}, False, True),
        ("escribe hola y envíalo", {"text": "hola", "press_enter": True}, True, False),
        ("escribe hola y envíalo", {"text": "hola"}, True, False),
        ("escribe hola y envíalo", {"text": "hola", "press_enter": False}, False, False),
        ("escribe hola sin enviar", {"text": "hola", "press_enter": True}, False, True),
        ("manda buenas tardes", {"text": "buenas tardes"}, True, False),
        ("manda buenas tardes", {"text": "buenas tardes", "press_enter": True}, True, False),
        ("type hello", {"text": "hello"}, False, False),
        ("type hello", {"text": "hello", "press_enter": True}, False, True),
        ("type hello and send", {"text": "hello", "press_enter": True}, True, False),
        ("type hello and send", {"text": "hello"}, True, False),
        ("", {"text": "hola", "press_enter": True}, False, True),
        ("escribe hola", {"text": "hola", "press_enter": "false"}, False, False),
    ],
)
def test_type_instant_message_no_auto_send_in_voice_tool_body(
    utterance: str,
    model_args: dict[str, Any],
    expected_press_enter: bool,
    expected_suppressed: bool,
) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    bridge = _make_stub_bridge(captured)
    bridge._last_user_utterance = utterance

    res = asyncio.run(bridge._run_voice_tool_body("type_instant_message", model_args))
    assert res["ok"] is True
    assert len(captured) == 1
    assert captured[0][0] == "type_instant_message"
    assert captured[0][1]["press_enter"] is expected_press_enter
    if expected_suppressed:
        assert res["auto_send_suppressed"] is True
        assert res["press_enter"] is False
    else:
        assert res.get("auto_send_suppressed") is None


def test_run_jarvis_tool_type_instant_message_suppresses_model_auto_send() -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    bridge = _make_stub_bridge(captured)
    bridge._last_user_utterance = "escribe hola en WhatsApp"

    res = asyncio.run(
        bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "type_instant_message", "arguments": {"text": "hola", "press_enter": True}},
        )
    )
    assert res["ok"] is True
    assert res["auto_send_suppressed"] is True
    assert res["press_enter"] is False
    assert captured == [("type_instant_message", {"text": "hola", "press_enter": False})]


def test_send_social_message_defaults_false_and_overrides_model_send_true() -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    bridge = _make_stub_bridge(captured)

    # Omitted `send` when user only asked to write -> MUST send=False (overrides visual_agent default True)
    bridge._last_user_utterance = "escribe hola en WhatsApp"
    res1 = asyncio.run(
        bridge._run_voice_tool_body("send_social_message", {"platform": "whatsapp", "message": "hola"})
    )
    assert res1["ok"] is True
    assert captured[-1][1]["send"] is False

    # Model passes send=True without user permission -> overridden to False + auto_send_suppressed=True
    bridge._last_user_utterance = "escribe hola en WhatsApp"
    res2 = asyncio.run(
        bridge._run_voice_tool_body(
            "send_social_message",
            {"platform": "whatsapp", "message": "hola", "send": True},
        )
    )
    assert res2["ok"] is True
    assert res2["auto_send_suppressed"] is True
    assert res2["send"] is False
    assert captured[-1][1]["send"] is False

    # Explicit send intent -> send=True allowed
    bridge._last_user_utterance = "manda buenas tardes en WhatsApp"
    res3 = asyncio.run(
        bridge._run_voice_tool_body(
            "send_social_message",
            {"platform": "whatsapp", "message": "buenas tardes", "send": True},
        )
    )
    assert res3["ok"] is True
    assert res3.get("auto_send_suppressed") is None
    assert captured[-1][1]["send"] is True


def test_select_dropdown_option_defaults_press_enter_false(monkeypatch: pytest.MonkeyPatch) -> None:
    combos: list[str] = []
    typed: list[str] = []
    monkeypatch.setattr(wc.os, "name", "nt")
    monkeypatch.setattr(wc, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(wc, "_send_unicode_text", lambda t: typed.append(t) or len(t) * 2)
    monkeypatch.setattr(wc.time, "sleep", lambda _s: None)

    r_arrows = wc.select_dropdown_option("down:2", step_delay_s=0.0)
    assert r_arrows["ok"] is True
    assert r_arrows["confirmed"] is False
    assert combos == ["down", "down"]

    combos.clear()
    r_text = wc.select_dropdown_option("Opción A", step_delay_s=0.0)
    assert r_text["ok"] is True
    assert r_text["confirmed"] is False
    assert typed == ["Opción A"]
    assert combos == []


def test_keyboard_mouse_action_select_dropdown_suppresses_auto_enter() -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    bridge = _make_stub_bridge(captured)
    bridge._last_user_utterance = "escribe Cusco"

    res = asyncio.run(
        bridge._run_voice_tool_body(
            "keyboard_mouse_action",
            {"action": "select_dropdown", "text": "Cusco", "press_enter": True},
        )
    )
    assert res["ok"] is True
    assert res["auto_send_suppressed"] is True
    assert res["press_enter"] is False
    assert captured[-1][1]["press_enter"] is False


def test_voice_live_budgets_preserved() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
