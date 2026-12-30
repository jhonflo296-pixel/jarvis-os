"""Real runtime/mission/executor and fake UIA state. No OS input, capture or network."""
import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import UserRequest
from jarvis.perception.uia_worker import WORKER
from jarvis.tools import visual_agent as vis
from jarvis.tools import windows_control as wc
from jarvis.voice import live_session as live

ROOT = Path(__file__).resolve().parents[2]
TITLE = "Documento de prueba"
FIELD = "Resultado 3"
PARAMS = {"window_title": TITLE, "field_label": FIELD, "value": "LISTO"}


class Session:
    def __init__(self):
        self.used = False
        self.done = asyncio.Event()
        self.responses = []

    async def send_tool_response(self, *, function_responses):
        self.responses.extend(r.response["result"] for r in function_responses)
        self.done.set()

    async def receive(self):
        if self.used:
            return
        self.used = True
        yield SimpleNamespace(server_content=SimpleNamespace(
            interrupted=False, model_turn=None, input_transcription=SimpleNamespace(text="Escribe listo al lado de MAPA LUNA"),
            output_transcription=None, turn_complete=False), interaction_status=None,
            session_resumption_update=None, go_away=None, tool_call=None)
        yield SimpleNamespace(server_content=None, interaction_status=None, session_resumption_update=None, go_away=None,
            tool_call=SimpleNamespace(function_calls=[SimpleNamespace(name="execute_jarvis_mission",
                id="local-structured-test", args=PARAMS)]))
        await asyncio.wait_for(self.done.wait(), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["normal", "revoke_during_inspect", "focus_during_inspect", "new_turn_during_inspect", "missing_binding"])
async def test_normal_live_real_orchestration_with_synthetic_uia(tmp_path, monkeypatch, case):
    shutil.copytree(ROOT/"configs", tmp_path/"configs")
    runtime = build_runtime(tmp_path, offline=True)
    runtime.capture.screen_enabled = True
    runtime.router.offline_only = False
    token = runtime.screen_consent.grant()
    calls, fact_calls = [], []
    field = {"value": "", "handle": 42}
    bridge = live.LiveVoiceBridge(runtime, model="synthetic-normal")
    bridge.running = True

    def forbidden(*_a, **_kw):
        raise AssertionError("No external, personal capture or physical input operation")

    def no_release(*_a, **_kw):
        return {"ok":True,"sent_events":0}

    def worker(hwnd, *_a, **kw):
        assert hwnd==42 and kw["edit"]["label"]==FIELD
        edit = kw["edit"]
        action = edit["action"]
        calls.append(action)
        if action=="inspect":
            if case=="revoke_during_inspect":
                runtime.screen_consent.revoke()
            elif case=="focus_during_inspect":
                field["handle"]=43
            elif case=="new_turn_during_inspect":
                vis._claim_visual_op_generation()
            return {"ok":True,"identity":"fixture-edit","revision":"empty","state":"empty"},
        if action=="commit":
            assert edit["identity"]=="fixture-edit" and edit["revision"]=="empty"
            field["value"]=edit["value"]
            return ({"ok":True,"attempted":True},)
        if action=="verify":
            return ({"ok":True,"identity":"fixture-edit","revision":"done","state":"equal" if field["value"]=="LISTO" else "empty"},)

    def query(*a, **kw):
        return list(worker(*a,**kw))

    runtime.orchestrator.fact_provider = lambda: fact_calls.append(1) or []
    monkeypatch.setattr(runtime.router,"route_and_generate",forbidden)
    monkeypatch.setattr(runtime.capture,"capture_stream_jpeg",forbidden)
    monkeypatch.setattr("httpx.Client.request",forbidden)
    monkeypatch.setattr("httpx.AsyncClient.request",forbidden)
    monkeypatch.setattr(vis,"get_foreground_hwnd",lambda:field["handle"])
    monkeypatch.setattr(vis,"get_foreground_window_title",lambda:TITLE)
    monkeypatch.setattr(live,"get_foreground_window_title",lambda:TITLE)
    monkeypatch.setattr(vis,"verify_foreground_hwnd",lambda hwnd: hwnd==field["handle"])
    monkeypatch.setattr(vis,"_local_uia_geometry",lambda hwnd: {"ok":True,"width":800,"height":600,"monitor_left":0,"monitor_top":0})
    monkeypatch.setattr(vis,"_get_physical_cursor_pos",lambda:None)
    monkeypatch.setattr(vis,"_detect_physical_mouse_takeover",lambda _origin:False)
    monkeypatch.setattr(vis,"_detect_physical_keyboard_takeover",lambda **_kw:False)
    monkeypatch.setattr(vis,"perform_click_at",forbidden)
    monkeypatch.setattr(vis,"send_unicode_text",forbidden)
    monkeypatch.setattr(vis,"release_all_held_inputs",no_release)
    monkeypatch.setattr(wc,"release_all_held_inputs",no_release)
    monkeypatch.setattr(WORKER,"query",query)
    vis.clear_visual_safety_stop()
    vis.clear_visual_pause()
    try:
        if case=="missing_binding":
            task=runtime.orchestrator.run_mission(UserRequest(
                text="Escribe en el campo «Resultado 3»: LISTO",
                source="skydive_live_structured",mode=runtime.session.mode))
            assert task.status.value=="failed" and not calls
        else:
            sess=Session()
            bridge._session=sess
            bridge._remember_sent_visual_frame(sess,{"_live_window_hwnd":42,"window_title":TITLE},token)
            await asyncio.wait_for(bridge._receive_loop(sess,asyncio.Lock()),timeout=15)
            assert len(sess.responses)==1
            if case=="normal":
                assert sess.responses[0]["ok"],sess.responses[0]
                assert field["value"]=="LISTO" and calls==["inspect","commit","verify"]
                assert not (await bridge._dispatch_mission(PARAMS))["ok"]
                assert calls==["inspect","commit","verify"]
            else:
                assert not sess.responses[0]["ok"] and field["value"]=="" and "commit" not in calls
                assert calls==["inspect"],(case,calls,sess.responses)
        assert not fact_calls, "Bound local route must skip generic fact collection"
    finally:
        bridge.running=False
        bridge._session=None
        runtime.screen_consent.revoke()
        runtime.router.offline_only=True
        bridge.stop()
        runtime.shutdown()
        vis.clear_visual_safety_stop()
        vis.clear_visual_pause()
