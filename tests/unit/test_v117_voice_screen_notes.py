from __future__ import annotations

import asyncio
import json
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
    classify_passive_utterance,
    classify_screen_widget_voice_command,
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


def test_v117_free_zone_screen_reply_streams_stable_note_id_without_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v117_stream_reply"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

        # 1) Pre-stream hollow ring `○` start (empty text + streaming=True + allow_empty=True)
        assert (
            bridge._publish_free_zone_screen_reply(
                "",
                streaming=True,
                allow_empty=True,
                keep_visible=True,
                live_stream=True,
            )
            is True
        )
        assert len(guidance_events) == 1
        ev0 = guidance_events[-1]
        assert ev0["action"] == "show"
        assert ev0["localization_source"] == "skydive_live_reply"
        assert ev0["keep_visible"] is True
        assert ev0["streaming"] is True
        stable_id = ev0["note_id"]
        assert stable_id.startswith("skydive_reply_")
        assert ev0["annotations"][0]["shape"] == "note"
        assert ev0["annotations"][0]["note_id"] == stable_id
        assert ev0["annotations"][0]["text"] == ""
        assert ev0["annotations"][0]["streaming"] is True
        assert ev0["annotations"][0]["keep_visible"] is True

        # Empty without allow_empty is ignored
        assert bridge._publish_free_zone_screen_reply("", streaming=True, allow_empty=False) is False
        assert len(guidance_events) == 1

        # 2) Mirror via `_publish_skydive_bar_text` keeps `agent.skydive_bar` intact AND reuses stable note_id
        assert bridge._publish_skydive_bar_text("Sí, puedo", streaming=True, live_stream=True) is True
        assert bridge._publish_skydive_bar_text("Sí, puedo oírte.", streaming=False, live_stream=True) is True

        assert len(bar_events) == 2
        assert bar_events[0]["action"] == "text"
        assert bar_events[0]["text"] == "Sí, puedo"
        assert bar_events[0]["streaming"] is True
        assert bar_events[0]["live_stream"] is True
        assert bar_events[1]["text"] == "Sí, puedo oírte."
        assert bar_events[1]["streaming"] is False

        assert len(guidance_events) == 3
        ev1, ev2 = guidance_events[1], guidance_events[2]
        assert ev1["note_id"] == stable_id
        assert ev1["streaming"] is True
        assert ev1["annotations"][0]["text"] == "Sí, puedo"
        assert ev1["annotations"][0]["streaming"] is True
        assert ev1["annotations"][0]["keep_visible"] is False

        assert ev2["note_id"] == stable_id
        assert ev2["streaming"] is False
        assert ev2["annotations"][0]["text"] == "Sí, puedo oírte."
        assert ev2["annotations"][0]["streaming"] is False
        assert ev2["annotations"][0]["keep_visible"] is False

        # 3) Explicit non-live_stream bar text (e.g. guide_on_screen summary) does NOT clobber guidance note
        g_count_before = len(guidance_events)
        assert bridge._publish_skydive_bar_text("Listo, señalé el botón.", streaming=False, live_stream=False) is True
        assert len(guidance_events) == g_count_before
        assert bar_events[-1]["text"] == "Listo, señalé el botón."

        # 4) Explicit clear emits `agent.guidance` clear with matching note_id
        assert bridge._publish_free_zone_screen_reply(clear=True) is True
        assert guidance_events[-1]["action"] == "clear"
        assert guidance_events[-1]["note_id"] == stable_id
    finally:
        bridge.stop()
        rt.shutdown()


def test_v117_free_zone_screen_reply_respects_pause_stop_dismiss_and_passive_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v117_guards"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

        # 1) Dismissed bar MUST NOT emit or wake
        bridge.on_bar_dismissed(stopped=False)
        guidance_events.clear()
        bar_events.clear()
        assert bridge._publish_free_zone_screen_reply("No despertar", streaming=True) is False
        assert bridge._publish_skydive_bar_text("No despertar", streaming=False, live_stream=True) is False
        assert guidance_events == []
        assert bar_events == []

        # Restore bar, then verify PAUSED guard
        bridge.on_bar_shown()
        guidance_events.clear()
        bar_events.clear()
        bridge.pause_session(source="ui")
        guidance_events.clear()
        bar_events.clear()
        assert bridge._publish_free_zone_screen_reply("En pausa", streaming=True) is False
        assert bridge._publish_skydive_bar_text("En pausa", streaming=False, live_stream=True) is False
        assert guidance_events == []
        assert bar_events == []

        # Resume, then verify STOPPED guard
        bridge.resume_session(source="ui")
        bridge.stop_session(reason="test_stop", source="ui")
        guidance_events.clear()
        bar_events.clear()
        assert bridge._publish_free_zone_screen_reply("Detenido", streaming=True) is False
        assert bridge._publish_skydive_bar_text("Detenido", streaming=False, live_stream=True) is False
        assert guidance_events == []
        assert bar_events == []
    finally:
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v117_passive_mode_ambient_speech_emits_no_free_zone_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v117_passive"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    rt.voice.passive_listening = True
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

        amb = classify_passive_utterance("ah qué buen café", passive_mode=True)
        assert amb["should_respond"] is False

        bridge.running = True
        session = _ScriptedLiveSession(
            [
                _mk_server_msg(in_text="ah qué buen café", out_text="Qué bien suena eso.", turn_complete=True),
            ]
        )
        await bridge._receive_loop(session, asyncio.Lock())
        assert [e for e in guidance_events if e.get("action") == "show"] == []
        assert [e for e in bar_events if e.get("action") == "text"] == []
    finally:
        bridge.stop()
        rt.shutdown()


def test_v117_restyle_resize_64pt_and_clear_classifiers_es_and_en() -> None:
    # Colors (ES + EN)
    for phrase in ("ponlo en rojo", "escríbelo en rojo", "write that in red", "make it red"):
        cmd = classify_screen_widget_voice_command(phrase)
        assert cmd is not None and cmd["action"] == "panel_style", f"Failed for: {phrase}"
        assert cmd["text_color"] in ("rojo", "red"), f"Unexpected color for: {phrase} -> {cmd}"

    cmd_by = classify_screen_widget_voice_command("fondo azul texto amarillo")
    assert cmd_by == {"action": "panel_style", "bg_color": "azul", "text_color": "amarillo"}

    cmd_by_en = classify_screen_widget_voice_command("blue background yellow text")
    assert cmd_by_en == {"action": "panel_style", "bg_color": "blue", "text_color": "yellow"}

    # Size (preserve v114 compatibility for "hazlo mucho más grande" + big jump for way_larger + 64pt cap)
    assert classify_screen_widget_voice_command("hazlo más grande") == {
        "action": "panel_style",
        "size_delta": "larger",
    }
    assert classify_screen_widget_voice_command("hazlo mucho más grande") == {
        "action": "panel_style",
        "size_delta": "larger",
    }
    for huge_phrase in ("enorme", "hazlo enorme", "make it way bigger", "way bigger", "much bigger", "gigante"):
        cmd_h = classify_screen_widget_voice_command(huge_phrase)
        assert cmd_h == {"action": "panel_style", "size_delta": "way_larger"}, f"Failed for: {huge_phrase}"

    assert classify_screen_widget_voice_command("tamaño 48") == {"action": "panel_style", "font_size": 48}
    assert classify_screen_widget_voice_command("letra 64") == {"action": "panel_style", "font_size": 64}
    assert classify_screen_widget_voice_command("tamaño 99") == {"action": "panel_style", "font_size": 64}

    # Clear (ES + EN)
    for clear_phrase in (
        "quítalo",
        "quita eso",
        "borra eso",
        "borra la anotación",
        "borra las anotaciones",
        "get rid of that",
        "remove that",
        "clear annotations",
    ):
        assert classify_screen_widget_voice_command(clear_phrase) == {
            "action": "panel_clear",
            "clear_translation": True,
        }, f"Failed for: {clear_phrase}"

    # Must NOT false-trigger on app-editing phrasing
    assert classify_screen_widget_voice_command("Borra el texto de Word") is None
    assert classify_screen_widget_voice_command("quiero comprar un monitor más grande") is None


def test_v117_unified_restyle_resize_clear_targets_panels_and_auto_notes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v117_unified"), offline=True)
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        widget_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
        rt.event_bus.subscribe("agent.floating_widget", lambda _t, p: widget_events.append(dict(p)))

        # Start a live free-zone screen reply note so active note_id is tracked
        assert bridge._publish_free_zone_screen_reply("Hola mundo", streaming=True, live_stream=True) is True
        active_note_id = guidance_events[-1]["note_id"]

        # 1) Restyle "escríbelo en rojo" -> targets BOTH agent.floating_widget AND agent.guidance
        guidance_events.clear()
        widget_events.clear()
        res_red = bridge.submit_text_command("escríbelo en rojo")
        assert res_red["ok"] is True
        assert res_red["text_color"] == "rojo"
        assert widget_events[-1]["action"] == "panel_style"
        assert widget_events[-1]["text_color"] == "rojo"
        assert widget_events[-1]["target"] == "all"
        assert guidance_events[-1]["action"] == "note_restyle"
        assert guidance_events[-1]["note_id"] == active_note_id
        assert guidance_events[-1]["text_color"] == "rojo"

        # 2) Subsequent streaming chunk preserves the red restyle on the same note_id!
        guidance_events.clear()
        assert bridge._publish_free_zone_screen_reply("Hola mundo en rojo", streaming=False, live_stream=True) is True
        assert guidance_events[-1]["note_id"] == active_note_id
        assert guidance_events[-1]["annotations"][0]["text_color"] == "rojo"

        # 3) Restyle "fondo azul texto amarillo"
        guidance_events.clear()
        widget_events.clear()
        res_by = bridge.submit_text_command("fondo azul texto amarillo")
        assert res_by["ok"] is True
        assert widget_events[-1]["bg_color"] == "azul"
        assert widget_events[-1]["text_color"] == "amarillo"
        assert guidance_events[-1]["action"] == "note_restyle"
        assert guidance_events[-1]["bg_color"] == "azul"
        assert guidance_events[-1]["text_color"] == "amarillo"

        # 4) Big resize "make it way bigger" jumps +14 (14 -> 28 -> 42 -> 56 -> 64 cap)
        sizes: list[int] = []
        for _ in range(5):
            guidance_events.clear()
            widget_events.clear()
            res_big = bridge.submit_text_command("make it way bigger")
            assert res_big["ok"] is True
            sizes.append(int(res_big["font_size"]))
            assert widget_events[-1]["font_size"] == res_big["font_size"]
            assert guidance_events[-1]["action"] == "note_restyle"
            assert guidance_events[-1]["font_size"] == res_big["font_size"]
        assert sizes == [28, 42, 56, 64, 64]

        # 5) Explicit `note_restyle` tool action with `surface="bare"` and `note_id`
        guidance_events.clear()
        widget_events.clear()
        res_nr = bridge.handle_screen_widget_command(
            {"action": "note_restyle", "note_id": active_note_id, "surface": "bare", "font_size": 48}
        )
        assert res_nr["ok"] is True
        assert res_nr["font_size"] == 48
        assert res_nr["surface"] == "bare"
        assert widget_events == []
        assert guidance_events[-1]["action"] == "note_restyle"
        assert guidance_events[-1]["note_id"] == active_note_id
        assert guidance_events[-1]["surface"] == "bare"
        assert guidance_events[-1]["font_size"] == 48

        # 6) Clear "borra las anotaciones" clears BOTH panels and guidance notes and resets style
        guidance_events.clear()
        widget_events.clear()
        res_clr = bridge.submit_text_command("borra las anotaciones")
        assert res_clr["ok"] is True
        assert widget_events[-1]["action"] == "panel_clear"
        assert guidance_events[-1]["action"] == "clear"
        assert bridge._active_screen_reply_note_id is None
        assert bridge._active_screen_reply_style == {}

        # 7) "get rid of that" and "quítalo" also clear both
        for phrase in ("get rid of that", "quítalo"):
            guidance_events.clear()
            widget_events.clear()
            res_c = bridge.submit_text_command(phrase)
            assert res_c["ok"] is True
            assert widget_events[-1]["action"] == "panel_clear"
            assert guidance_events[-1]["action"] == "clear"
    finally:
        bridge.stop()
        rt.shutdown()


def test_v117_strict_prompt_tool_budgets_and_no_drag_drop_in_prompts() -> None:
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    utf8_bytes = len(raw_tools.encode("utf-8"))
    assert utf8_bytes < 3940
    assert "drag_drop" not in VOICE_LIVE_COMPACT_INSTRUCTION


def test_v117_handoff_not_overwritten_and_cached_monitor_index_propagated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    rt = build_runtime(_isolated_repo(tmp_path, "v117_handoff_mon"), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    monkeypatch.setattr(rt.perception, "context_store", SimpleNamespace(paused=False))
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (b"cached", {"ok": True, "blocked": False, "is_stale": False, "monitor_index": 2}),
    )
    _attach_capture_tripwire(rt, monkeypatch)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        guidance_events: list[dict[str, Any]] = []
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

        # Bug #2: cached monitor_index=2 propagates onto agent.guidance payload without capturing
        assert bridge._publish_free_zone_screen_reply("Nota en monitor 2", streaming=False, live_stream=True) is True
        assert guidance_events[-1]["monitor_index"] == 2

        # Bug #1: active handoff MUST NOT be overwritten by mirrored free-zone reply
        guidance_events.clear()
        bar_events.clear()
        entry = bridge._record_pending_user_handoff(
            {
                "status": "awaiting_user_input",
                "blocker_type": "captcha_required",
                "goal": "Resolver captcha",
                "avoid_rect": {"x": 100, "y": 200, "w": 300, "h": 80},
            }
        )
        assert entry is not None
        assert len(bar_events) == 1
        assert guidance_events == []
        assert bridge._publish_free_zone_screen_reply("No sobreescribir", streaming=True) is False
        assert guidance_events == []
    finally:
        bridge.stop()
        rt.shutdown()

