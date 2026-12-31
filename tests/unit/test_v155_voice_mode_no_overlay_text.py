"""Tests for NOVA v155: voice mode never auto-writes replies onto the screen overlay."""

from __future__ import annotations

import asyncio
import math
import shutil
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.tools import visual_agent
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.voice.live_session import LiveVoiceBridge, classify_screen_note_eligibility

REPO_ROOT = Path(__file__).resolve().parents[2]
MONITOR = {"left": 0, "top": 0, "width": 1280, "height": 720}


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _tone_pcm16(n_samples: int = 320, amp: int = 4000) -> bytes:
    return struct.pack(f"<{n_samples}h", *[int(amp * math.sin(i * 0.2)) for i in range(n_samples)])


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    turn_complete: bool = False,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None, thought=False))
    sc = SimpleNamespace(
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        interaction_status=None,
        turn_complete=turn_complete,
        interrupted=False,
    )
    return SimpleNamespace(
        server_content=sc,
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        tool_call=None,
    )


def _build_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, *, silent_mode: bool):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, name), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.voice.set_skydive_silent_mode(silent_mode, event_bus=None, source="test")
    rt.voice.set_passive_listening(True, event_bus=None, source="test")
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda _hwnd: [])
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        backdrop_luminance_probe=lambda _rect=None: 240.0,
        window_probe=lambda _: {"monitor_index": 1, "monitor_bounds": MONITOR, "title": "Escritorio"},
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    return rt, bridge, overlay


def test_v155_classify_screen_note_eligibility_voice_mode_gate() -> None:
    # Voice mode active -> suppress normal questions, info requests, tool errors, and clarifications
    for u_txt, reply, extra in (
        ("¿Qué hora es?", "Son las dos y media.", {}),
        ("¿Qué ves en la pantalla?", "Veo tu escritorio.", {}),
        ("Explícame esto", "Es un gráfico de barras.", {}),
        ("Abre Chrome", "No pude abrir Chrome.", {"had_tool_call": True, "all_tools_ok": False}),
        ("Cierra la pestaña", "¿Cuál pestaña quieres cerrar?", {"utterance_kind": "command"}),
    ):
        res = classify_screen_note_eligibility(u_txt, reply, voice_mode_active=True, **extra)
        assert res == {"show": False, "reason": "voice_mode_no_overlay"}, (u_txt, res)

    # Voice mode active -> explicit on-screen writing requests STILL show
    for u_txt in (
        "escribe eso en pantalla",
        "pon una nota en pantalla",
        "write that on screen",
    ):
        res = classify_screen_note_eligibility(u_txt, "Aquí tienes la nota.", voice_mode_active=True)
        assert res == {"show": True, "reason": "explicit_screen_note"}, (u_txt, res)

    assert classify_screen_note_eligibility("Hola", "Texto", explicit_screen_note=True, voice_mode_active=True) == {
        "show": True,
        "reason": "explicit_screen_note",
    }

    # Silent text mode (voice_mode_active=False) -> questions & necessary notices still show
    assert classify_screen_note_eligibility("¿Qué hora es?", "Son las dos.", voice_mode_active=False)["show"] is True
    assert (
        classify_screen_note_eligibility(
            "Abre Chrome",
            "No pude abrir Chrome.",
            had_tool_call=True,
            all_tools_ok=False,
            voice_mode_active=False,
        )["show"]
        is True
    )


@pytest.mark.asyncio
async def test_v155_voice_mode_never_writes_spoken_replies_unless_explicit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay = _build_env(tmp_path, monkeypatch, "v155_voice_no_overlay", silent_mode=False)
    guidance_shows: list[dict[str, Any]] = []
    rt.event_bus.subscribe(
        "agent.guidance",
        lambda _t, p: guidance_shows.append(dict(p)) if (p or {}).get("action") == "show" else None,
    )
    try:
        for idx, (q, a) in enumerate(
            [
                ("¿Qué ves en la pantalla?", "Veo tu escritorio de Windows."),
                ("¿Qué hora es?", "Son las tres de la tarde."),
            ],
            1,
        ):
            bridge.running = True

            class _QSession:
                async def receive(self):
                    yield _mk_server_msg(in_text=q)
                    yield _mk_server_msg(model_audio=_tone_pcm16(), out_text=a)
                    yield _mk_server_msg(out_text="", turn_complete=True)
                    bridge.running = False

            await bridge._receive_loop(_QSession(), asyncio.Lock())
            overlay.process_pending_events(now=10.0 * idx)
            assert overlay.has_active_annotations is False, q

        assert guidance_shows == []

        # Explicit on-screen writing request still writes onto the overlay
        bridge.running = True

        class _ExplicitSession:
            async def receive(self):
                yield _mk_server_msg(in_text="escribe eso en pantalla")
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Recordatorio: reunión a las 4.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_ExplicitSession(), asyncio.Lock())
        overlay.process_pending_events(now=40.0)
        assert overlay.has_active_annotations is True
        assert "reunión" in str(overlay._annotations[0].get("text") or "").lower()
    finally:
        bridge.stop()
        overlay.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v155_switching_to_voice_mode_clears_existing_overlay_and_silent_restores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay = _build_env(tmp_path, monkeypatch, "v155_switch_clear", silent_mode=True)
    try:
        # 1) Silent mode writes a floating reply note onto the overlay
        bridge.running = True

        class _SilentSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Qué hora es?")
                yield _mk_server_msg(out_text="Son las cuatro en punto.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_SilentSession(), asyncio.Lock())
        overlay.process_pending_events(now=10.0)
        assert overlay.has_active_annotations is True

        # 2) Activating voice mode immediately clears the floating silent-mode reply note
        res_voice = bridge.set_skydive_silent_mode(False, source="voice_instant")
        assert res_voice["skydive_silent_mode"] is False
        overlay.process_pending_events(now=11.0)
        assert overlay.has_active_annotations is False

        # 3) Subsequent spoken replies in voice mode do NOT write on the overlay
        bridge.running = True

        class _VoiceSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Cómo está el clima?")
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Está soleado y templado.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_VoiceSession(), asyncio.Lock())
        overlay.process_pending_events(now=15.0)
        assert overlay.has_active_annotations is False

        # 4) Switching back to silent mode restores overlay text notes for questions
        res_silent = bridge.set_skydive_silent_mode(True, source="voice_instant")
        assert res_silent["skydive_silent_mode"] is True
        bridge.running = True

        class _SilentAgainSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Qué día es hoy?")
                yield _mk_server_msg(out_text="Hoy es jueves.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_SilentAgainSession(), asyncio.Lock())
        overlay.process_pending_events(now=20.0)
        assert overlay.has_active_annotations is True
        assert "jueves" in str(overlay._annotations[0].get("text") or "").lower()
    finally:
        bridge.stop()
        overlay.close()
        rt.shutdown()
