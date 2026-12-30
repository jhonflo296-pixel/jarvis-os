from __future__ import annotations

import asyncio
import json
import math
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
    compute_live_reply_ttl_seconds,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    turn_complete: bool = False,
) -> Any:
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        server_content=sc,
        tool_call=None,
    )


class _ScriptedLiveSession:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = list(messages)
        self._served = False

    async def receive(self):
        if self._served:
            return
        self._served = True
        for msg in self._messages:
            yield msg


def _attach_capture_tripwire(rt: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cap = getattr(rt, "capture", None)
    if cap is None:
        return

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("_publish_free_zone_screen_reply must NEVER capture frames")

    for name in ("capture_screen", "capture_stream_jpeg", "capture_full_screen"):
        if hasattr(cap, name):
            monkeypatch.setattr(cap, name, _forbid)


def test_v118_compute_live_reply_ttl_seconds_bounds_and_scaling() -> None:
    assert compute_live_reply_ttl_seconds("") == 5.5
    assert compute_live_reply_ttl_seconds("   ") == 5.5
    assert compute_live_reply_ttl_seconds("Hola") == 5.5
    assert compute_live_reply_ttl_seconds("x" * 25) == 5.5

    mid = compute_live_reply_ttl_seconds("x" * 100)
    assert math.isclose(mid, 8.5, rel_tol=0.0, abs_tol=1e-9)
    assert compute_live_reply_ttl_seconds(" " + ("x" * 100) + " ") == mid

    assert compute_live_reply_ttl_seconds("x" * 188) == 12.0
    assert compute_live_reply_ttl_seconds("x" * 500) == 12.0


def test_v118_free_zone_screen_reply_ephemeral_defaults_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v118_defaults"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))

        text = "x" * 100
        assert bridge._publish_free_zone_screen_reply(text, streaming=False, live_stream=True) is True
        ev = guidance_events[-1]
        ann = ev["annotations"][0]
        expected_ttl = compute_live_reply_ttl_seconds(text)
        assert math.isfinite(expected_ttl)

        for target in (ev, ann):
            assert target["keep_visible"] is False
            assert target["replace_live_replies"] is True
            assert target["is_live_reply"] is True
            assert target["ttl_seconds"] == expected_ttl

        # Explicit ttl_seconds override
        assert bridge._publish_free_zone_screen_reply("Hola", ttl_seconds=7.25) is True
        ev_override = guidance_events[-1]
        assert ev_override["ttl_seconds"] == 7.25
        assert ev_override["annotations"][0]["ttl_seconds"] == 7.25

        # Explicit keep_visible=True omits ttl_seconds while preserving live-reply metadata
        assert bridge._publish_free_zone_screen_reply("Persistente", keep_visible=True, replace_live_replies=False) is True
        ev_keep = guidance_events[-1]
        for target in (ev_keep, ev_keep["annotations"][0]):
            assert target["keep_visible"] is True
            assert target["replace_live_replies"] is False
            assert target["is_live_reply"] is True
            assert "ttl_seconds" not in target
    finally:
        bridge.stop()
        rt.shutdown()


def test_v118_skydive_bar_text_suppresses_duplicate_card_only_when_overlay_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v118_suppress_card"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        bar_events: list[dict[str, Any]] = []
        guidance_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))

        # Overlay inactive -> do NOT set mirrored_to_overlay / suppress_card
        rt._guidance_overlay_active = False
        assert bridge._publish_skydive_bar_text("Hola sin overlay", streaming=False, live_stream=True) is True
        assert "mirrored_to_overlay" not in bar_events[-1]
        assert "suppress_card" not in bar_events[-1]
        assert guidance_events[-1]["keep_visible"] is False
        assert guidance_events[-1]["replace_live_replies"] is True
        assert guidance_events[-1]["is_live_reply"] is True

        # Overlay active + mirroring -> MUST set mirrored_to_overlay=True and suppress_card=True
        rt._guidance_overlay_active = True
        assert bridge._publish_skydive_bar_text("Hola con overlay", streaming=True, live_stream=True) is True
        assert bar_events[-1]["mirrored_to_overlay"] is True
        assert bar_events[-1]["suppress_card"] is True
        ev_g = guidance_events[-1]
        assert ev_g["keep_visible"] is False
        assert ev_g["replace_live_replies"] is True
        assert ev_g["is_live_reply"] is True
        assert ev_g["ttl_seconds"] == compute_live_reply_ttl_seconds("Hola con overlay")

        # Overlay active + mirror_screen_note=False -> do NOT suppress card
        g_before = len(guidance_events)
        assert (
            bridge._publish_skydive_bar_text(
                "Solo barra",
                streaming=False,
                live_stream=True,
                mirror_screen_note=False,
            )
            is True
        )
        assert "mirrored_to_overlay" not in bar_events[-1]
        assert "suppress_card" not in bar_events[-1]
        assert len(guidance_events) == g_before
    finally:
        bridge.stop()
        rt.shutdown()


def test_v118_new_accepted_text_turn_clears_previous_completed_live_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v118_clear_prev_text"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))

        # Completed live reply from turn 0
        assert bridge._publish_free_zone_screen_reply("Respuesta anterior", streaming=False, live_stream=True) is True
        old_id = guidance_events[-1]["note_id"]
        assert bridge._active_screen_reply_note_id == old_id

        # Currently streaming reply from same turn MUST NOT be cleared mid-stream
        assert bridge._publish_free_zone_screen_reply("Escribiendo...", streaming=True, live_stream=True) is True
        guidance_events.clear()
        bridge.submit_text_command("otra pregunta mientras transmite")
        assert [e for e in guidance_events if e.get("action") == "clear"] == []

        # Finalize reply at current turn, then submit a new real query -> clears old note
        assert bridge._publish_free_zone_screen_reply("Respuesta finalizada", streaming=False, live_stream=True) is True
        final_id = guidance_events[-1]["note_id"]
        guidance_events.clear()
        bridge.submit_text_command("¿qué hora es en Lima?")
        clears = [e for e in guidance_events if e.get("action") == "clear"]
        assert len(clears) == 1
        assert clears[0]["note_id"] == final_id
        assert bridge._active_screen_reply_note_id is None
    finally:
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v118_voice_turn_clearing_respects_passive_mode_and_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v118_clear_voice_guards"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    rt.voice.passive_listening = True
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))

        assert bridge._publish_free_zone_screen_reply("Nota vigente", streaming=False, live_stream=True) is True
        old_id = guidance_events[-1]["note_id"]
        guidance_events.clear()

        # 1) Passive-listening ambient speech MUST NOT clear existing live reply
        bridge.running = True
        ambient_session = _ScriptedLiveSession(
            [_mk_server_msg(in_text="ah qué buen café", out_text="Sí, rico.", turn_complete=True)]
        )
        await bridge._receive_loop(ambient_session, asyncio.Lock())
        assert [e for e in guidance_events if e.get("action") == "clear"] == []
        assert bridge._active_screen_reply_note_id == old_id

        # 2) Active handoff MUST NOT be cleared by incoming user speech
        bridge._pending_user_handoff = {"blocker_type": "captcha_required", "goal": "Resolver"}
        handoff_session = _ScriptedLiveSession(
            [_mk_server_msg(in_text="hola nova qué hora es", turn_complete=True)]
        )
        await bridge._receive_loop(handoff_session, asyncio.Lock())
        assert [e for e in guidance_events if e.get("action") == "clear"] == []
        assert bridge._active_screen_reply_note_id == old_id
        bridge._pending_user_handoff = None

        # 3) Accepted real user query clears previous live reply note
        query_session = _ScriptedLiveSession(
            [_mk_server_msg(in_text="Nova qué hora es", turn_complete=True)]
        )
        await bridge._receive_loop(query_session, asyncio.Lock())
        clears = [e for e in guidance_events if e.get("action") == "clear"]
        assert len(clears) == 1
        assert clears[0]["note_id"] == old_id
        assert bridge._active_screen_reply_note_id is None
    finally:
        bridge.stop()
        rt.shutdown()


def test_v118_strict_prompt_tool_budgets_and_no_drag_drop() -> None:
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
    assert "drag_drop" not in VOICE_LIVE_COMPACT_INSTRUCTION
