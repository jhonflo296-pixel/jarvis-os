"""Normal Live structured text editing, no actual provider or desktop."""
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_v94_live_continuous_vision import _make_stub_runtime

from jarvis.tools import visual_agent as visual
from jarvis.tools.local_text_edit import spoken_literal_edit_authorized, structured_local_text_goal
from jarvis.voice import live_session as live

TITLE = "Documento de prueba"
PARAMS = {"window_title": TITLE, "field_label": "Resultado 3", "value": "LISTO"}


def test_normal_schema_and_bound_literal():
    tool = next(t for t in live.LIVE_FAST_TOOLS if t.name == "execute_jarvis_mission")
    assert set(tool.parameters.properties) == {"instruction", "window_title", "field_label", "value"}
    assert len(live.LIVE_FAST_TOOLS) <= 8
    assert len(json.dumps([t.model_dump(exclude_none=True) for t in live.LIVE_FAST_TOOLS], ensure_ascii=False)) < 3940
    assert len(live.VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert structured_local_text_goal(PARAMS) == (TITLE, "Escribe en el campo «Resultado 3»: LISTO")
    assert spoken_literal_edit_authorized("Escribe listo al lado de MAPA LUNA", "LISTO")
    assert not spoken_literal_edit_authorized("No escribas listo", "LISTO")
    assert not spoken_literal_edit_authorized("Solo mira el campo LISTO", "LISTO")
    assert not spoken_literal_edit_authorized("Escribe otra cosa", "LISTO")


@pytest.mark.parametrize("params", [
    {**PARAMS, "instruction": "abre un sitio"},
    {**PARAMS, "field_label": "Contraseña"},
    {**PARAMS, "window_title": "Banca"},
    {**PARAMS, "value": "https://example.com"},
    {**PARAMS, "value": "LISTO; pulsa Enter"},
    {**PARAMS, "field_label": "Resultado 3\n"},
    {**PARAMS, "value": " LISTO "},
    {"field_label": "Resultado 3", "value": "LISTO"},
])
def test_structured_params_fail_closed(params):
    assert structured_local_text_goal(params) is None


def make_bridge(tmp_path, monkeypatch):
    runtime = _make_stub_runtime(tmp_path)
    runtime.session = SimpleNamespace(mode="operator")
    runtime.orchestrator = SimpleNamespace(run_mission=Mock(return_value=SimpleNamespace(
        status=SimpleNamespace(value="succeeded"), task_id="synthetic",
        response_text="ok", evidence=[{"tool_name":"local_edit_text","verified":True}], pending_approval=None,
    )))
    bridge = live.LiveVoiceBridge(runtime, model="synthetic")
    bridge.running = True
    bridge._session = object()
    bridge._user_turn_seq = 1
    bridge._last_user_utterance = "Escribe listo al lado de MAPA LUNA"
    bridge._last_user_utterance_ts = time.monotonic()
    bridge._last_structured_utterance_session = bridge._session
    bridge._remember_sent_visual_frame(bridge._session, {"_live_window_hwnd":42,"window_title":TITLE}, 5)
    monkeypatch.setattr(visual, "get_foreground_hwnd", lambda: 42)
    monkeypatch.setattr(live, "get_foreground_window_title", lambda: TITLE)
    monkeypatch.setattr(bridge, "_screen_generation_valid", lambda g: g == 5)
    monkeypatch.setattr(visual, "is_visual_safety_stop_set", lambda: False)
    monkeypatch.setattr(visual, "is_visual_pause_set", lambda: False)
    return bridge, runtime.orchestrator.run_mission


@pytest.mark.asyncio
async def test_normal_dispatch_binds_local_mission_and_deduplicates(tmp_path, monkeypatch):
    bridge, runner = make_bridge(tmp_path, monkeypatch)
    result = await bridge._dispatch_mission(PARAMS)
    assert result["ok"]
    request = runner.call_args.args[0]
    assert request.source == "skydive_live_structured"
    assert request.text == "Escribe en el campo «Resultado 3»: LISTO"
    assert request.mode.value == "operator"
    binding = runner.call_args.kwargs["local_visual_binding"]
    assert binding["expected_hwnd"] == 42 and binding["expected_title"] == TITLE and binding["screen_generation"] == 5
    assert 0 < binding["deadline_monotonic"] - time.monotonic() <= 10
    assert not (await bridge._dispatch_mission(PARAMS))["ok"]
    assert runner.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stale","other_handle","revoked","stopped","no_image","other_session","no_speech","mixed","stale_speech"])
async def test_normal_dispatch_never_falls_back(tmp_path, monkeypatch, reason):
    bridge, runner = make_bridge(tmp_path, monkeypatch)
    args = PARAMS
    if reason == "stale":
        bridge._last_sent_visual_frame = (bridge._session,42,TITLE,5,time.monotonic()-9)
    elif reason == "other_handle":
        monkeypatch.setattr(visual, "get_foreground_hwnd", lambda: 43)
    elif reason == "revoked":
        monkeypatch.setattr(bridge, "_screen_generation_valid", lambda _:False)
    elif reason == "stopped":
        monkeypatch.setattr(visual, "is_visual_safety_stop_set", lambda:True)
    elif reason == "no_image":
        bridge._last_sent_visual_frame = None
    elif reason == "other_session":
        bridge._session = object()
    elif reason == "no_speech":
        bridge._last_user_utterance = "Mira la pantalla"
    elif reason == "stale_speech":
        bridge._last_user_utterance_ts = time.monotonic()-31
    elif reason == "mixed":
        args = {**PARAMS,"instruction":"cambia de aplicación"}
    result = await bridge._dispatch_mission(args)
    assert not result["ok"] and not runner.called


def test_frame_binding_requires_real_matching_monitor(tmp_path, monkeypatch):
    bridge,_ = make_bridge(tmp_path, monkeypatch)
    monkeypatch.setattr(visual, "_local_uia_geometry", lambda hwnd: {"ok":True,"monitor_left":0,"monitor_top":0,"width":800,"height":600})
    def cap(*_):
        return {"ok":True,"window_title":TITLE,"monitor_left":0,"monitor_top":0,"monitor_width":800,"monitor_height":600}
    result=bridge._capture_screen_for_generation(cap,800,600,60,5)
    assert result["_live_window_hwnd"]==42
    def different(*_):
        return {**cap(),"monitor_left":800}
    assert "_live_window_hwnd" not in bridge._capture_screen_for_generation(different,800,600,60,5)
