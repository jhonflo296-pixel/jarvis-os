from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.tools import visual_agent as vis_mod
from jarvis.tools import windows_control as wc_mod
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
    classify_media_voice_command,
    classify_passive_utterance,
    classify_screen_widget_voice_command,
    classify_skydive_speed_voice_command,
)


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    dst = tmp_path / name
    (dst / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(repo_root / "configs" / fname, dst / "configs" / fname)
    return dst


def _fake_live_server_msg(
    *,
    in_text: str = "",
    out_text: str = "",
    turn_complete: bool = False,
) -> SimpleNamespace:
    in_tr = SimpleNamespace(text=in_text) if in_text else None
    out_tr = SimpleNamespace(text=out_text) if out_text else None
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=None,
        input_transcription=in_tr,
        output_transcription=out_tr,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        server_content=sc,
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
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


# ---------------------------------------------------------------------------
# 1. Checklist Cards via Voice, Tool Dispatch, Streamed Live Loop & Guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v114_checklist_voice_classifier_dispatch_and_guards(
    tmp_path: Path,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    # Classifier checks
    cl_swiss = classify_screen_widget_voice_command(
        "crea un checklist de Reloj Suizo: barras gruesas, agujas negras, segundero rojo"
    )
    assert cl_swiss == {
        "action": "checklist_upsert",
        "card_id": "default",
        "title": "Reloj Suizo",
        "items": ["barras gruesas", "agujas negras", "segundero rojo"],
    }

    cl_sprint = classify_screen_widget_voice_command(
        "pon una lista de verificación de Sprint 7 días: diseño, código y pruebas"
    )
    assert cl_sprint == {
        "action": "checklist_upsert",
        "card_id": "default",
        "title": "Sprint 7 días",
        "items": ["diseño", "código", "pruebas"],
    }

    assert classify_screen_widget_voice_command("marca el punto 2") == {
        "action": "checklist_check",
        "card_id": "default",
        "item_ref": 2,
        "one_based": True,
        "checked": True,
    }
    assert classify_screen_widget_voice_command("tacha el paso 1") == {
        "action": "checklist_check",
        "card_id": "default",
        "item_ref": 1,
        "one_based": True,
        "checked": True,
    }
    assert classify_screen_widget_voice_command("marca barras gruesas como listo") == {
        "action": "checklist_check",
        "card_id": "default",
        "item_ref": "barras gruesas",
        "checked": True,
    }
    assert classify_screen_widget_voice_command("desmarca el punto 2") == {
        "action": "checklist_check",
        "card_id": "default",
        "item_ref": 2,
        "one_based": True,
        "checked": False,
    }
    assert classify_screen_widget_voice_command("cierra el checklist") == {"action": "checklist_clear"}
    assert classify_screen_widget_voice_command("quita la lista") == {"action": "checklist_clear"}
    # Must NOT false-trigger on CAPTCHA checkbox phrasing
    assert classify_screen_widget_voice_command("marca la casilla I am human") is None

    rt = build_runtime(_isolated_repo(tmp_path, "v114_checklist"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        widget_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.floating_widget", lambda _t, p: widget_events.append(dict(p)))

        # Voice/text create -> check -> clear
        res_up = bridge.submit_text_command(
            "crea un checklist de Reloj Suizo: barras gruesas, agujas negras, segundero rojo"
        )
        assert res_up["ok"] is True and res_up["action"] == "checklist_upsert"
        assert widget_events[-1]["action"] == "checklist_upsert"
        assert widget_events[-1]["card_id"] == "default"
        assert widget_events[-1]["title"] == "Reloj Suizo"
        assert widget_events[-1]["items"] == ["barras gruesas", "agujas negras", "segundero rojo"]

        res_chk = bridge.submit_text_command("marca el punto 2")
        assert res_chk["ok"] is True and res_chk["action"] == "checklist_check"
        assert widget_events[-1]["action"] == "checklist_check"
        assert widget_events[-1]["item_ref"] == 2
        assert widget_events[-1]["one_based"] is True
        assert widget_events[-1]["checked"] is True

        # Tool dispatch via run_jarvis_tool (0-based int caller without one_based)
        res_tool = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "manage_screen_widget",
                "action": "checklist_check",
                "card_id": "default",
                "item_ref": 0,
                "checked": True,
            }
        )
        assert res_tool["ok"] is True
        assert widget_events[-1]["item_ref"] == 0
        assert "one_based" not in widget_events[-1]

        # Multi-chunk _receive_loop delivery waits for turn_complete before emitting checklist
        widget_events.clear()
        bridge.running = True
        sess = _ScriptedLiveSession(
            [
                _fake_live_server_msg(in_text="crea un checklist de Compras: leche"),
                _fake_live_server_msg(in_text=", pan, huevos", turn_complete=True),
                _fake_live_server_msg(in_text="tacha el paso 1", turn_complete=True),
                _fake_live_server_msg(in_text="cierra el checklist", turn_complete=True),
            ]
        )
        await bridge._receive_loop(sess, asyncio.Lock())
        assert [e["action"] for e in widget_events] == [
            "checklist_upsert",
            "checklist_check",
            "checklist_clear",
        ]
        assert widget_events[0]["items"] == ["leche", "pan", "huevos"]
        assert widget_events[1]["item_ref"] == 1 and widget_events[1]["one_based"] is True

        # Paused & stopped block checklist commands; STOP emits checklist_clear
        widget_events.clear()
        bridge.pause_session(source="ui")
        res_p = bridge.handle_screen_widget_command(
            {"action": "checklist_upsert", "title": "No", "items": ["x"]}
        )
        assert res_p["ok"] is False and res_p["blocked"] is True
        assert widget_events == []

        bridge.resume_session(source="ui")
        bridge.stop_session(reason="test_stop", source="ui")
        assert any(e["action"] == "checklist_clear" for e in widget_events)
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. Scoreboards, Ephemeral Text Restyling & Numbered UI Walkthroughs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v114_scoreboard_ephemeral_restyle_and_walkthrough_with_guards(
    tmp_path: Path,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    # Scoreboard classifier
    assert classify_screen_widget_voice_command("pon un marcador para Ryan y Luke") == {
        "action": "scoreboard_upsert",
        "board_id": "default",
        "scores": {"Ryan": 0, "Luke": 0},
    }
    assert classify_screen_widget_voice_command("lleva el marcador de Ana y Luis") == {
        "action": "scoreboard_upsert",
        "board_id": "default",
        "scores": {"Ana": 0, "Luis": 0},
    }
    assert classify_screen_widget_voice_command("punto para Ryan") == {
        "action": "scoreboard_increment",
        "board_id": "default",
        "player": "Ryan",
        "delta": 1,
    }
    assert classify_screen_widget_voice_command("suma uno a Luke") == {
        "action": "scoreboard_increment",
        "board_id": "default",
        "player": "Luke",
        "delta": 1,
    }
    assert classify_screen_widget_voice_command("resta uno a Luke") == {
        "action": "scoreboard_increment",
        "board_id": "default",
        "player": "Luke",
        "delta": -1,
    }
    assert classify_screen_widget_voice_command("quita el marcador") == {"action": "scoreboard_clear"}

    # Ephemeral restylable text classifier
    assert classify_screen_widget_voice_command("escribe eso en rojo") == {
        "action": "panel_style",
        "text_color": "rojo",
    }
    assert classify_screen_widget_voice_command("pon eso en rojo") == {
        "action": "panel_style",
        "text_color": "rojo",
    }
    assert classify_screen_widget_voice_command("hazlo mucho más grande") == {
        "action": "panel_style",
        "size_delta": "larger",
    }
    assert classify_screen_widget_voice_command("más pequeño") == {
        "action": "panel_style",
        "size_delta": "smaller",
    }
    assert classify_screen_widget_voice_command("quita eso") == {
        "action": "panel_clear",
        "clear_translation": True,
    }
    assert classify_screen_widget_voice_command("borra eso de la pantalla") == {
        "action": "panel_clear",
        "clear_translation": True,
    }
    # Non-widget sentences must NOT false-trigger
    assert classify_screen_widget_voice_command("Escribe en la pantalla Hola") is None
    assert classify_screen_widget_voice_command("quiero comprar un monitor más grande") is None

    rt = build_runtime(_isolated_repo(tmp_path, "v114_sb_wt"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        widget_events: list[dict[str, Any]] = []
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.floating_widget", lambda _t, p: widget_events.append(dict(p)))
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

        # Scoreboard flow (including case-insensitive player canonicalization)
        res_sb = bridge.submit_text_command("pon un marcador para Ryan y Luke")
        assert res_sb["ok"] is True and res_sb["scores"] == {"Ryan": 0, "Luke": 0}
        assert widget_events[-1]["action"] == "scoreboard_upsert"
        assert widget_events[-1]["scores"] == {"Ryan": 0, "Luke": 0}

        res_inc1 = bridge.submit_text_command("punto para ryan")
        assert res_inc1["ok"] is True and res_inc1["player"] == "Ryan" and res_inc1["delta"] == 1
        assert widget_events[-1]["action"] == "scoreboard_increment"
        assert widget_events[-1]["player"] == "Ryan" and widget_events[-1]["delta"] == 1

        res_inc2 = bridge.submit_text_command("suma uno a Luke")
        assert res_inc2["ok"] is True and res_inc2["player"] == "Luke" and res_inc2["delta"] == 1

        res_sb_clr = bridge.submit_text_command("quita el marcador")
        assert res_sb_clr["ok"] is True and widget_events[-1]["action"] == "scoreboard_clear"

        # Ephemeral restyling flow
        widget_events.clear()
        res_red = bridge.submit_text_command("escribe eso en rojo")
        assert res_red["ok"] is True and widget_events[-1]["action"] == "panel_style"
        assert widget_events[-1]["text_color"] == "rojo"

        res_big = bridge.submit_text_command("hazlo mucho más grande")
        assert res_big["ok"] is True and res_big["font_size"] == 18
        assert widget_events[-1]["action"] == "panel_style" and widget_events[-1]["font_size"] == 18

        res_small = bridge.submit_text_command("más pequeño")
        assert res_small["ok"] is True and res_small["font_size"] == 15
        assert widget_events[-1]["font_size"] == 15

        res_clr = bridge.submit_text_command("quita eso")
        assert res_clr["ok"] is True and widget_events[-1]["action"] == "panel_clear"

        # Numbered UI Walkthrough via manage_screen_widget tool dispatch
        widget_events.clear()
        bridge.on_bar_dismissed(stopped=False)
        bar_events.clear()
        steps = [
            {"step_number": 1, "label": "Nuevo chat", "x": 160, "y": 120, "target_x": 100, "target_y": 90},
            {"step_number": 2, "label": "Elegir proyecto", "x": 240, "y": 200, "target_x": 180, "target_y": 170},
            {"step_number": 3, "label": "Reabrir hilo", "x": 320, "y": 280, "target_x": 260, "target_y": 250},
            {"step_number": 4, "label": "Describir tarea", "x": 400, "y": 360, "target_x": 340, "target_y": 330},
        ]
        res_wt = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "manage_screen_widget", "action": "walkthrough", "steps": steps}
        )
        assert res_wt["ok"] is True and res_wt["action"] == "walkthrough" and res_wt["count"] == 4
        assert widget_events[-1]["action"] == "walkthrough"
        assert len(widget_events[-1]["steps"]) == 4
        assert widget_events[-1]["steps"][0]["color"] == "cyan"
        # Dismissed bar MUST NOT wake up on walkthrough emission
        assert bar_events == []

        # Walkthrough strictly blocked while paused/stopped; STOP emits walkthrough_clear + scoreboard_clear
        widget_events.clear()
        bridge.pause_session(source="ui")
        res_wt_p = bridge.handle_screen_widget_command({"action": "walkthrough", "steps": steps})
        assert res_wt_p["ok"] is False and res_wt_p["blocked"] is True
        assert widget_events == []

        bridge.resume_session(source="ui")
        bridge.stop_session(reason="test_stop", source="ui")
        stop_actions = {e["action"] for e in widget_events}
        assert {"timer_close", "panel_clear", "checklist_clear", "scoreboard_clear", "walkthrough_clear"} <= stop_actions
        assert bar_events == []

        widget_events.clear()
        res_wt_s = bridge.handle_screen_widget_command({"action": "walkthrough", "steps": steps})
        assert res_wt_s["ok"] is False and res_wt_s["blocked"] is True
        assert widget_events == []
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Hands-Free Video Pace, Seek & Volume Without False Global STOP/PAUSE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v114_video_pace_seek_volume_keeps_listening_while_standalone_stop_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    expected_media_matrix = {
        "sube el volumen": "volume_up",
        "subir volumen": "volume_up",
        "más volumen": "volume_up",
        "baja el volumen": "volume_down",
        "bajar volumen": "volume_down",
        "menos volumen": "volume_down",
        "silencia el volumen": "volume_mute",
        "mutea el sonido": "volume_mute",
        "quita el sonido": "volume_mute",
        "retrocede 5 segundos": "seek_back_5s",
        "regresa 5 segundos": "seek_back_5s",
        "adelanta 5 segundos": "seek_forward_5s",
        "avanza 5 segundos": "seek_forward_5s",
        "retrocede 10 segundos": "seek_back_10s",
        "retrocede el video": "seek_back_10s",
        "atrás 10 segundos": "seek_back_10s",
        "adelanta 10 segundos": "seek_forward_10s",
        "avanza 10 segundos": "seek_forward_10s",
        "salta 10 segundos": "seek_forward_10s",
        "reproduce a velocidad por dos": "speed_up",
        "acelera el video": "speed_up",
        "sube la velocidad del video": "speed_up",
        "baja la velocidad del video": "speed_down",
        "pon el video más lento": "speed_down",
        "pausa el video": "toggle_video_pause",
        "reanuda el video": "toggle_video_pause",
        # Existing v111 music transport preserved 100%
        "Para la canción": "play_pause",
        "Pausa la música": "play_pause",
        "Siguiente canción": "next",
        "Canción anterior": "prev",
    }
    for phrase, expected in expected_media_matrix.items():
        assert classify_media_voice_command(phrase) == expected, phrase

    for standalone in ("Para", "Detente", "Stop", "Pausa", "Pausa la tarea", "Silencio"):
        assert classify_media_voice_command(standalone) is None, standalone

    media_vks: list[int] = []
    playback_keys: list[list[tuple[int, bool]]] = []
    monkeypatch.setattr(wc_mod, "_dispatch_media_vk", lambda vk: media_vks.append(int(vk)) or True)
    monkeypatch.setattr(
        wc_mod,
        "_dispatch_playback_keys",
        lambda keys: playback_keys.append(list(keys)) or True,
    )
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)

    rt = build_runtime(_isolated_repo(tmp_path, "v114_media_pace"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    bridge.running = True
    try:
        all_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("*", lambda topic, p: all_events.append({"topic": topic, **dict(p)}))

        # 1) Submit voice/text commands for seek, volume, pause video, speed up/down
        r_seek = bridge.submit_text_command("retrocede 10 segundos")
        assert r_seek["ok"] is True and r_seek["media_action"] == "seek_back_10s"
        assert bridge.voice_control_state == "listening"

        r_vol = bridge.submit_text_command("sube el volumen")
        assert r_vol["ok"] is True and r_vol["media_action"] == "volume_up"
        assert bridge.voice_control_state == "listening"

        r_vp = bridge.handle_local_fallback_transcript("pausa el video", silence_ms=600.0, now=10.0)
        assert r_vp["ok"] is True and r_vp["media_action"] == "toggle_video_pause"
        assert bridge.voice_control_state == "listening"

        r_sp = bridge.handle_local_fallback_transcript("acelera el video", silence_ms=600.0, now=12.0)
        assert r_sp["ok"] is True and r_sp["media_action"] == "speed_up"
        assert bridge.voice_control_state == "listening"

        # Verify mocked VK codes (0 real OS input)
        assert 0xAF in media_vks  # VK_VOLUME_UP
        assert [(0x4A, False)] in playback_keys  # J -> seek_back_10s
        assert [(0x4B, False)] in playback_keys  # K -> toggle_video_pause
        assert [(0xBE, True)] in playback_keys  # Shift + . -> speed_up
        assert not any(e["topic"] == "agent.safety_stop" for e in all_events)
        assert not any(e["topic"] == "agent.paused" for e in all_events)

        # 2) Streamed STT chunks ("Pausa" + " el video", "Para" + " el video") NEVER trip STOP/PAUSE
        playback_keys.clear()
        sess = _ScriptedLiveSession(
            [
                _fake_live_server_msg(in_text="Pausa"),
                _fake_live_server_msg(in_text=" el video", turn_complete=True),
                _fake_live_server_msg(in_text="Para"),
                _fake_live_server_msg(in_text=" el video", turn_complete=True),
                _fake_live_server_msg(in_text="adelanta 5 segundos", turn_complete=True),
                _fake_live_server_msg(in_text="pon el video más lento", turn_complete=True),
            ]
        )
        await bridge._receive_loop(sess, asyncio.Lock())
        assert bridge.voice_control_state == "listening"
        assert playback_keys == [
            [(0x4B, False)],
            [(0x4B, False)],
            [(0x27, False)],
            [(0xBC, True)],
        ]
        assert not any(e["topic"] == "agent.safety_stop" for e in all_events)
        assert not any(e["topic"] == "agent.paused" for e in all_events)

        # 3) Standalone "Pausa" STILL pauses; standalone "Para" / "Stop" STILL stops NOVA!
        await bridge._receive_loop(
            _ScriptedLiveSession([_fake_live_server_msg(in_text="Pausa", turn_complete=True)]),
            asyncio.Lock(),
        )
        assert bridge.voice_control_state == "paused"

        # Blocked while paused
        media_vks.clear()
        playback_keys.clear()
        assert bridge.submit_text_command("sube el volumen")["blocked"] is True
        assert bridge.submit_text_command("retrocede 10 segundos")["blocked"] is True
        assert media_vks == [] and playback_keys == []

        for stop_word in ("Para", "Stop"):
            bridge.resume_session(reactivate_screen=False, source="ui")
            assert bridge.voice_control_state == "listening"
            all_events.clear()
            await bridge._receive_loop(
                _ScriptedLiveSession([_fake_live_server_msg(in_text=stop_word, turn_complete=True)]),
                asyncio.Lock(),
            )
            assert bridge.voice_control_state == "stopped", stop_word
            assert any(e["topic"] == "agent.safety_stop" for e in all_events), stop_word

        # Blocked while stopped
        assert bridge.submit_text_command("pausa el video")["blocked"] is True
        assert playback_keys == []
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Skydive Action Speed Voice Presets (Deliberate / Balanced / Turbo)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v114_skydive_speed_presets_voice_dispatch_and_guards(
    tmp_path: Path,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    for phrase in ("modo lento", "velocidad lenta", "velocidad cuidadosa", "ve más despacio", "despacio para ver"):
        assert classify_skydive_speed_voice_command(phrase) == "normal", phrase
    for phrase in ("velocidad equilibrada", "velocidad balanceada", "velocidad normal"):
        assert classify_skydive_speed_voice_command(phrase) == "fast", phrase
    for phrase in ("velocidad máxima", "velocidad turbo", "modo turbo", "ve al máximo", "más rápido"):
        assert classify_skydive_speed_voice_command(phrase) == "turbo", phrase

    # Video speed & unrelated queries MUST NOT match Skydive cursor speed
    for non_speed in (
        "acelera el video",
        "sube la velocidad del video",
        "baja la velocidad del video",
        "pon el video más lento",
        "reproduce a velocidad por dos",
        "¿Cuál es la velocidad de la luz?",
        "busca un café más rápido en Google Maps",
    ):
        assert classify_skydive_speed_voice_command(non_speed) is None, non_speed

    rt = build_runtime(_isolated_repo(tmp_path, "v114_speed"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    bridge.running = True
    try:
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

        # Local fallback dispatch -> normal
        r_slow = bridge.handle_local_fallback_transcript("velocidad cuidadosa", silence_ms=600.0, now=10.0)
        assert r_slow["ok"] is True and r_slow["speed"] == "normal"
        assert rt.voice.skydive_speed == "normal"
        assert bar_events[-1] == {"action": "speed", "speed": "normal"}

        # Live _receive_loop -> fast -> turbo
        sess = _ScriptedLiveSession(
            [
                _fake_live_server_msg(in_text="velocidad equilibrada", turn_complete=True),
                _fake_live_server_msg(in_text="modo turbo", turn_complete=True),
            ]
        )
        await bridge._receive_loop(sess, asyncio.Lock())
        assert rt.voice.skydive_speed == "turbo"
        speed_evts = [e["speed"] for e in bar_events if e.get("action") == "speed"]
        assert speed_evts == ["normal", "fast", "turbo"]

        # Respects _bar_dismissed (updates speed silently without waking bar)
        bridge.on_bar_dismissed(stopped=False)
        bar_events.clear()
        r_dim = bridge.submit_text_command("modo lento")
        assert r_dim["ok"] is True and rt.voice.skydive_speed == "normal"
        assert bar_events == []

        # Respects paused and stopped (never changes speed while paused/stopped)
        bridge.pause_session(source="ui")
        assert bridge.set_skydive_speed("turbo")["blocked"] is True
        assert rt.voice.skydive_speed == "normal"

        bridge.stop_session(reason="test_stop", source="ui")
        assert bridge.set_skydive_speed("turbo")["blocked"] is True
        assert rt.voice.skydive_speed == "normal"
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 5. Pending Handoff Safety Blocker Labels & Confirmation Rules
# ---------------------------------------------------------------------------


def test_v114_pending_handoff_safety_blockers_and_truthful_pill_labels(
    tmp_path: Path,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v114_handoff"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        pills: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.task_pill", lambda _t, p: pills.append(dict(p)))

        cases = [
            ("sensitive_window_blocked", "Ventana protegida", False),
            ("user_checkpoint_reached", "Punto de revisión", True),
            ("prompt_injection_blocked", "Bloqueo seguridad", True),
            ("confirmation_required", "Confirmar acción", True),
            ("captcha_required", "Esperando verificación", False),
        ]
        for blocker_type, expected_label, requires_explicit_confirm in cases:
            pills.clear()
            res = {
                "ok": False,
                "verified": False,
                "status": "awaiting_user_input",
                "blocker_type": blocker_type,
                "goal": "Tarea de prueba",
                "session_id": f"sess_{blocker_type}",
            }
            p_st, p_ver, p_ok, p_lbl = LiveVoiceBridge._classify_tool_result_for_pill("operate_screen_and_web", res)
            assert (p_st, p_ver, p_ok, p_lbl) == ("paused", False, False, expected_label), blocker_type

            handled = bridge.handle_pending_handoff(res, goal="Tarea de prueba", task_id=f"tid_{blocker_type}")
            assert handled is not None
            assert handled["blocker_type"] == blocker_type
            assert handled["pill_label"] == expected_label
            assert pills[-1]["phase"] == "done"
            assert pills[-1]["status"] == "paused"
            assert pills[-1]["verified"] is False
            assert pills[-1]["label"] == expected_label

            # Ambient chatter ignored
            assert bridge._classify_pending_handoff_response("qué curioso eso") is None
            assert bridge._pending_user_handoff is not None

            if requires_explicit_confirm:
                # Casual "listo" MUST NOT approve checkpoints / prompt-injection / destructive confirmations
                assert bridge._classify_pending_handoff_response("listo") is None
                assert bridge._pending_user_handoff is not None
                trig = bridge._classify_pending_handoff_response("sí, confirmo")
                assert trig is not None and trig["decision"] == "resume" and trig["confirmed_by_user"] is True
            else:
                trig = bridge._classify_pending_handoff_response("listo")
                assert trig is not None and trig["decision"] == "resume"
            assert bridge._pending_user_handoff is None

            # Cancellation works cleanly for every blocker
            bridge.handle_pending_handoff(res, goal="Tarea de prueba", task_id=f"tid_{blocker_type}_c")
            c_trig = bridge._classify_pending_handoff_response("cancelar")
            assert c_trig is not None and c_trig["decision"] == "cancel" and c_trig["cancelled"] is True
            assert bridge._pending_user_handoff is None
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 6. v112 Passive Listening Coexistence & Strict Live Budgets
# ---------------------------------------------------------------------------


def test_v114_passive_listening_coexistence_and_strict_live_budgets() -> None:
    actionable_v114 = (
        "crea un checklist de Reloj Suizo: barras gruesas, agujas negras, segundero rojo",
        "marca el punto 2",
        "tacha el paso 1",
        "cierra el checklist",
        "pon un marcador para Ryan y Luke",
        "punto para Ryan",
        "suma uno a Luke",
        "quita el marcador",
        "escribe eso en rojo",
        "hazlo mucho más grande",
        "más pequeño",
        "quita eso",
        "borra eso de la pantalla",
        "sube el volumen",
        "baja el volumen",
        "silencia el volumen",
        "retrocede 5 segundos",
        "adelanta 5 segundos",
        "retrocede 10 segundos",
        "adelanta 10 segundos",
        "reproduce a velocidad por dos",
        "acelera el video",
        "pon el video más lento",
        "pausa el video",
        "modo lento",
        "velocidad cuidadosa",
        "velocidad equilibrada",
        "velocidad turbo",
        "más rápido",
    )
    for phrase in actionable_v114:
        cls = classify_passive_utterance(phrase, passive_mode=True)
        assert cls["should_respond"] is True, f"{phrase!r} -> {cls}"

    for silent_ack in (
        "si está todo correcto ahí nomás ya",
        "ok perfecto gracias",
        "todo bien por ahora",
        "qué bien va esto",
        "vamos a ir explorando",
    ):
        cls = classify_passive_utterance(silent_ack, passive_mode=True)
        assert cls["should_respond"] is False, f"{silent_ack!r} -> {cls}"

    # Strict Live prompt & tool budgets (must NEVER exceed by even 1 byte!)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
