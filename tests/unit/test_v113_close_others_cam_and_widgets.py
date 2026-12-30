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
from jarvis.core.contracts import OperatingMode
from jarvis.tools import visual_agent as vis_mod
from jarvis.tools import windows_control as wc_mod
from jarvis.voice import live_session as live_mod
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
    classify_passive_utterance,
    classify_screen_widget_voice_command,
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
# 1. control_chrome_tabs(action="close_others") & _resolve_fast_direct_url
# ---------------------------------------------------------------------------


def test_v113_control_chrome_tabs_close_others_keep_first_keep_hint_refusals_and_nova_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    rt = build_runtime(_isolated_repo(tmp_path, "v113_close_others"), offline=True)
    try:
        combos: list[str] = []
        focus_calls: list[str] = []

        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda title_hint="": focus_calls.append(title_hint) or True)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Skool - Google Chrome")
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Skool - Google Chrome",
            },
        )

        # 1) Default keep_index=1 (keep first tab, close tabs 4, 3, 2 in reverse order)
        monkeypatch.setattr(
            vis_mod,
            "list_chrome_tab_strip",
            lambda: ["Skool - Community", "YouTube", "Amazon", "Gmail"],
        )
        res_first, _, _ = rt.executor.execute_step(
            task_id="t_co_first",
            step_id="s1",
            correlation_id="c1",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_first.ok is True and res_first.verified is True
        assert res_first.output["action"] == "close_others"
        assert res_first.output["kept_tab"] == "Skool - Community"
        assert res_first.output["closed_count"] == 3
        assert combos == ["ctrl+4", "ctrl+w", "ctrl+3", "ctrl+w", "ctrl+2", "ctrl+w"]

        # 2) Keep specific tab by keep_hint="Skool" when it is tab #2
        combos.clear()
        monkeypatch.setattr(
            vis_mod,
            "list_chrome_tab_strip",
            lambda: ["YouTube", "Skool - AI Club", "Amazon", "Google Maps"],
        )
        res_skool, _, _ = rt.executor.execute_step(
            task_id="t_co_skool",
            step_id="s1",
            correlation_id="c2",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "Skool", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_skool.ok is True and res_skool.verified is True
        assert res_skool.output["kept_tab"] == "Skool - AI Club"
        assert res_skool.output["closed_count"] == 3
        # Must close indices 4, 3, 1 (NEVER index 2!)
        assert combos == ["ctrl+4", "ctrl+w", "ctrl+3", "ctrl+w", "ctrl+1", "ctrl+w"]

        # 3) Missing keep_hint -> refuses to blindly close ANY tab (ok=False, verified=False, closed_count=0)
        combos.clear()
        res_miss, _, _ = rt.executor.execute_step(
            task_id="t_co_miss",
            step_id="s1",
            correlation_id="c3",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "TabInexistente", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_miss.ok is False and res_miss.verified is False
        assert res_miss.output["closed_count"] == 0
        assert combos == []

        # 4) NOVA/JARVIS/Skydive own window protection -> strictly blocked, ZERO ctrl+w!
        combos.clear()
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "NOVA Agent — Skydive")
        res_nova_fg, _, _ = rt.executor.execute_step(
            task_id="t_co_nova_fg",
            step_id="s1",
            correlation_id="c4",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "Skool", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_nova_fg.ok is False and res_nova_fg.verified is False
        assert res_nova_fg.output.get("blocked") is True
        assert res_nova_fg.output["closed_count"] == 0
        assert combos == []

        # Also refuse NOVA as keep_hint directly
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Google Chrome")
        res_nova_hint, _, _ = rt.executor.execute_step(
            task_id="t_co_nova_hint",
            step_id="s1",
            correlation_id="c5",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "NOVA Agent — Skydive", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_nova_hint.ok is False and res_nova_hint.output.get("blocked") is True
        assert res_nova_hint.output["closed_count"] == 0
        assert combos == []

        # 5) Respects STOP/Pause cleanly
        vis_mod.trigger_visual_pause()
        try:
            res_paused, _, _ = rt.executor.execute_step(
                task_id="t_co_paused",
                step_id="s1",
                correlation_id="c6",
                tool_name="control_chrome_tabs",
                arguments={"action": "close_others", "keep_hint": "Skool", "dry_run": False},
                mode=OperatingMode.OPERATOR,
            )
            assert res_paused.ok is False and res_paused.output.get("blocked") is True
            assert res_paused.output["closed_count"] == 0
            assert combos == []
        finally:
            vis_mod.clear_visual_pause()

        # 6) run_jarvis_tool argument extraction forwards close_others + keep_hint + keep_index
        extracted = LiveVoiceBridge._extract_run_jarvis_tool_args(
            "control_chrome_tabs",
            {"tool_name": "control_chrome_tabs", "action": "cerrar_otras", "keep_hint": "Skool"},
        )
        assert extracted["action"] == "close_others"
        assert extracted["keep_hint"] == "Skool"
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        rt.shutdown()


def test_v113_resolve_fast_direct_url_for_demo_destinations() -> None:
    assert vis_mod._resolve_fast_direct_url("Abre Google Drive para ver mis archivos") == "https://drive.google.com"
    assert vis_mod._resolve_fast_direct_url("Vamos a jugar ajedrez en Lichess") == "https://lichess.org"
    assert vis_mod._resolve_fast_direct_url("Quiero jugar ajedrez ahora") == "https://lichess.org"
    assert vis_mod._resolve_fast_direct_url("Busca un micrófono en Amazon") == "https://www.amazon.com"
    assert vis_mod._resolve_fast_direct_url("Abre Google Maps y busca un café") == "https://maps.google.com"
    assert vis_mod._resolve_fast_direct_url("Pon un video en YouTube") == "https://www.youtube.com"
    assert vis_mod._resolve_fast_direct_url("Abre Gmail para leer mi correo") == "https://mail.google.com"
    assert vis_mod._resolve_fast_direct_url("Abre ChatGPT por favor") == "https://chatgpt.com"
    # Must NOT falsely hijack SkyDrive / OneDrive to Google Drive
    assert vis_mod._resolve_fast_direct_url("Activa el modo SkyDrive") == ""
    assert vis_mod._resolve_fast_direct_url("Abre OneDrive") == ""


# ---------------------------------------------------------------------------
# 2. Instant Windows Camera App Launch (microsoft.windows.camera:)
# ---------------------------------------------------------------------------


def test_v113_windows_camera_protocol_alias_launch_and_stop_pause_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    rt = build_runtime(_isolated_repo(tmp_path, "v113_camera"), offline=True)
    bridge = LiveVoiceBridge(rt)
    try:
        launched_uris: list[str] = []
        monkeypatch.setattr(wc_mod, "_launch_protocol_uri", lambda uri: launched_uris.append(uri) or True)
        monkeypatch.setattr(vis_mod, "_launch_protocol_uri", lambda uri: launched_uris.append(uri) or True)
        monkeypatch.setattr(wc_mod, "_enum_visible_windows", lambda: [])

        # All Spanish/English camera aliases resolve deterministically to microsoft.windows.camera:
        for alias in (
            "cámara",
            "camara",
            "webcam",
            "camera",
            "cámara web",
            "camara web",
            "abre la cámara",
            "activa la cámara de mi ordenador porque quiero que veas un producto",
            "activa la webcam",
        ):
            assert wc_mod.resolve_protocol_app_uri(alias) == "microsoft.windows.camera:", alias
            assert wc_mod._resolve_installed_app_launch_target(alias) == ("protocol", "microsoft.windows.camera:"), alias

        # 1) open_application seam launches protocol cleanly
        res_open = wc_mod.open_application("abre la cámara")
        assert res_open["ok"] is True and res_open["verified"] is True
        assert res_open["protocol_uri"] == "microsoft.windows.camera:"
        assert launched_uris == ["microsoft.windows.camera:"]

        # 2) open_or_focus_app tool via executor launches protocol in 1 step
        launched_uris.clear()
        exec_res, _, _ = rt.executor.execute_step(
            task_id="t_cam_tool",
            step_id="s1",
            correlation_id="c_cam",
            tool_name="open_or_focus_app",
            arguments={"app_name": "activa la webcam", "windows_override": []},
            mode=OperatingMode.OPERATOR,
        )
        assert exec_res.ok is True and exec_res.verified is True
        assert exec_res.output["protocol_uri"] == "microsoft.windows.camera:"
        assert launched_uris == ["microsoft.windows.camera:"]

        # 3) LiveVoiceBridge instant voice/text handling for "abre la cámara" / "activa la webcam"
        launched_uris.clear()
        res_voice = bridge.handle_local_fallback_transcript("Activa la cámara de mi ordenador", silence_ms=600.0)
        assert res_voice["ok"] is True and res_voice["verified"] is True
        assert res_voice["protocol_uri"] == "microsoft.windows.camera:"
        assert launched_uris == ["microsoft.windows.camera:"]

        # 4) Strictly respects Pause & STOP -> NEVER launches camera while paused or stopped!
        launched_uris.clear()
        bridge.pause_session(source="ui")
        res_cam_paused = bridge.submit_text_command("abre la cámara")
        assert res_cam_paused["ok"] is False and res_cam_paused.get("blocked") is True
        assert launched_uris == []

        bridge.stop_session(reason="test_stop", source="ui")
        res_cam_stopped = bridge.submit_text_command("activa la webcam")
        assert res_cam_stopped["ok"] is False and res_cam_stopped.get("blocked") is True
        assert launched_uris == []

        # Also blocked directly in windows_control when visual safety stop is set
        vis_mod.trigger_visual_safety_stop()
        res_direct_stop = wc_mod.open_application("cámara")
        assert res_direct_stop["ok"] is False and res_direct_stop.get("blocked") is True
        assert launched_uris == []
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Cursor Timer, Pin Zone, Panel Restyling & Dual-Language Live Translation
# ---------------------------------------------------------------------------


def test_v113_widget_voice_classifier_and_passive_listening_coexistence() -> None:
    assert classify_screen_widget_voice_command("pon donde tengo el ratón un cronómetro") == {
        "action": "timer_start",
        "at_cursor": True,
    }
    assert classify_screen_widget_voice_command("crea un cronómetro flotante") == {
        "action": "timer_start",
        "at_cursor": True,
    }
    assert classify_screen_widget_voice_command("para el cronómetro") == {"action": "timer_pause"}
    assert classify_screen_widget_voice_command("reanuda el cronómetro") == {"action": "timer_resume"}
    assert classify_screen_widget_voice_command("cierra el cronómetro") == {"action": "timer_close"}

    assert classify_screen_widget_voice_command("ponme todos los mensajes donde tengo el ratón") == {
        "action": "pin_zone",
        "at_cursor": True,
    }
    assert classify_screen_widget_voice_command("pon los mensajes aquí donde tengo el ratón") == {
        "action": "pin_zone",
        "at_cursor": True,
    }

    style_cmd = classify_screen_widget_voice_command("pon el panel con fondo azul y letra amarilla")
    assert style_cmd is not None and style_cmd["action"] == "panel_style"
    assert style_cmd["bg_color"] == "azul"
    assert style_cmd["text_color"] == "amarillo"

    bigger_cmd = classify_screen_widget_voice_command("haz el panel más grande")
    assert bigger_cmd == {"action": "panel_style", "size_delta": "larger"}

    move_cmd = classify_screen_widget_voice_command("muévelo donde tengo el ratón")
    assert move_cmd == {"action": "panel_style", "move_to_cursor": True}

    trans_cmd = classify_screen_widget_voice_command("pon dos paneles de texto, uno en inglés y otro en chino")
    assert trans_cmd is not None and trans_cmd["action"] == "translation_panels_start"
    assert trans_cmd["languages"] == ["en", "zh"]

    assert classify_screen_widget_voice_command("cierra los paneles") == {
        "action": "panel_clear",
        "clear_translation": True,
    }
    assert classify_screen_widget_voice_command("desactiva traducción") == {
        "action": "panel_clear",
        "clear_translation": True,
    }

    # v112 passive listening coexistence: widget/timer/camera/translation MUST respond, pure acks stay silent!
    for actionable in (
        "pon donde tengo el ratón un cronómetro",
        "para el cronómetro",
        "ponme todos los mensajes donde tengo el ratón",
        "pon el panel con fondo azul y letra amarilla",
        "pon dos paneles de texto, uno en inglés y otro en chino",
        "activa la cámara",
    ):
        cls = classify_passive_utterance(actionable, passive_mode=True)
        assert cls["should_respond"] is True, actionable

    for silent_ack in (
        "si está todo correcto ahí nomás ya",
        "ok perfecto gracias",
        "todo bien por ahora",
    ):
        cls = classify_passive_utterance(silent_ack, passive_mode=True)
        assert cls["should_respond"] is False, silent_ack


@pytest.mark.asyncio
async def test_v113_cursor_timer_pin_style_and_dual_live_translation_panels_with_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v113_widgets"), offline=True)
    bridge = LiveVoiceBridge(rt)
    try:
        widget_events: list[dict[str, Any]] = []
        bar_events: list[dict[str, Any]] = []
        rt.event_bus.subscribe("agent.floating_widget", lambda _t, payload: widget_events.append(dict(payload)))
        rt.event_bus.subscribe("agent.skydive_bar", lambda _t, payload: bar_events.append(dict(payload)))

        cursor_pos = [320, 180]
        monkeypatch.setattr(live_mod, "_get_cursor_pos", lambda: (cursor_pos[0], cursor_pos[1]))

        # 1) Cursor timer start / pause / resume / close via voice (pause MUST NOT trip global NOVA pause/STOP!)
        res_start = bridge.submit_text_command("pon donde tengo el ratón un cronómetro")
        assert res_start["ok"] is True and res_start["action"] == "timer_start"
        assert widget_events[-1]["action"] == "timer_start"
        assert (widget_events[-1]["x"], widget_events[-1]["y"]) == (320, 180)

        res_pause = bridge.submit_text_command("para el cronómetro")
        assert res_pause["ok"] is True and res_pause["action"] == "timer_pause"
        assert bridge.voice_control_state == "listening"  # NEVER tripped global STOP/PAUSE!
        assert widget_events[-1]["action"] == "timer_pause"

        res_resume = bridge.submit_text_command("reanuda el cronómetro")
        assert res_resume["ok"] is True and res_resume["action"] == "timer_resume"
        assert widget_events[-1]["action"] == "timer_resume"

        res_close = bridge.submit_text_command("cierra el cronómetro")
        assert res_close["ok"] is True and res_close["action"] == "timer_close"
        assert widget_events[-1]["action"] == "timer_close"

        # 2) Pin preferred overlay zone at cursor
        cursor_pos[:] = [410, 260]
        res_pin = bridge.submit_text_command("ponme todos los mensajes donde tengo el ratón")
        assert res_pin["ok"] is True and res_pin["action"] == "pin_zone"
        assert widget_events[-1]["action"] == "pin_zone"
        assert (widget_events[-1]["x"], widget_events[-1]["y"]) == (410, 260)

        # 3) Dual-language live translation panels (EN + ZH) + streaming=True -> streaming=False via router.route_text
        widget_events.clear()
        res_dual = bridge.submit_text_command("pon dos paneles de texto, uno en inglés y otro en chino")
        assert res_dual["ok"] is True
        assert bridge._live_translation_panels == ["en", "zh"]
        upserts_init = [e for e in widget_events if e["action"] == "panel_upsert"]
        assert [(e["panel_id"], e["stack_order"], e["x"], e["y"]) for e in upserts_init] == [
            ("en", 0, 410, 260),
            ("zh", 1, 410, 260),
        ]

        # Wire mock router.route_text and speak through _receive_loop
        def _fake_route_text(prompt: str, target_lang: str = "en") -> dict[str, Any]:
            if target_lang == "en":
                return {"ok": True, "text": "Hello everyone, welcome to the demo."}
            if target_lang == "zh":
                return {"ok": True, "text": "大家好，欢迎来到演示。"}
            return {"ok": True, "text": prompt}

        monkeypatch.setattr(rt.router, "route_text", _fake_route_text, raising=False)
        widget_events.clear()

        bridge.running = True
        session = _ScriptedLiveSession(
            [
                _fake_live_server_msg(in_text="Hola a todos, bienvenidos a la demo.", turn_complete=True),
            ]
        )
        await bridge._receive_loop(session, asyncio.Lock())

        en_events = [e for e in widget_events if e["action"] == "panel_upsert" and e["panel_id"] == "en"]
        zh_events = [e for e in widget_events if e["action"] == "panel_upsert" and e["panel_id"] == "zh"]
        assert [e["streaming"] for e in en_events] == [True, False]
        assert [e["streaming"] for e in zh_events] == [True, False]
        assert en_events[-1]["text"] == "Hello everyone, welcome to the demo."
        assert zh_events[-1]["text"] == "大家好，欢迎来到演示。"

        # 4) Dynamic panel restyling ("fondo azul y letra amarilla" + larger + move to cursor)
        widget_events.clear()
        res_style = bridge.submit_text_command("pon el panel con fondo azul y letra amarilla")
        assert res_style["ok"] is True and res_style["action"] == "panel_style"
        style_evts = [e for e in widget_events if e["action"] == "panel_style"]
        assert [e["panel_id"] for e in style_evts] == ["en", "zh"]
        assert all(e["bg_color"] == "azul" and e["text_color"] == "amarillo" for e in style_evts)

        cursor_pos[:] = [520, 310]
        res_move = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "manage_screen_widget", "action": "panel_style", "size_delta": "larger", "move_to_cursor": True}
        )
        assert res_move["ok"] is True
        assert res_move["font_size"] == 18
        assert (res_move["x"], res_move["y"]) == (520, 310)

        # 5) Respects paused / stopped / _bar_dismissed (never wakes dismissed bar or publishes while paused/stopped)
        bridge.on_bar_dismissed(stopped=False)
        bar_events.clear()
        widget_events.clear()
        bridge.pause_session(source="ui")
        res_tr_paused = bridge.push_live_translation_utterance("Texto mientras está pausado")
        assert res_tr_paused["ok"] is False and res_tr_paused.get("blocked") is True
        res_w_paused = bridge.handle_screen_widget_command({"action": "timer_start"})
        assert res_w_paused["ok"] is False and res_w_paused.get("blocked") is True
        assert widget_events == []
        assert bar_events == []

        # 6) STOP clears _live_translation_panels and publishes timer_close + panel_clear
        bridge.resume_session(source="ui")
        assert bridge._live_translation_panels == ["en", "zh"]
        widget_events.clear()
        bridge.stop_session(reason="test_stop", source="ui")
        assert bridge._live_translation_panels == []
        stop_actions = [e["action"] for e in widget_events]
        assert "timer_close" in stop_actions and "panel_clear" in stop_actions
        assert bar_events == []  # Bar stayed dismissed after STOP!

        # 7) While stopped, widget commands and translation remain strictly blocked
        widget_events.clear()
        assert bridge.handle_screen_widget_command({"action": "pin_zone"})["blocked"] is True
        assert bridge.push_live_translation_utterance("No debe traducirse")["blocked"] is True
        assert widget_events == []
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Strict Live Instruction & Tool Budgets
# ---------------------------------------------------------------------------


def test_v113_strict_live_prompt_and_tool_budgets() -> None:
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
