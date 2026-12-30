from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import RiskLevel, ToolResult, ToolSpec
from jarvis.tools import visual_agent as vis_mod
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
    classify_canvas_drawing_request,
    classify_passive_utterance,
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


def _ensure_draw_tool_registered(rt: Any, handler: Any) -> None:
    if rt.registry.get_spec("draw_on_canvas") is None:
        rt.registry.register(
            ToolSpec(
                name="draw_on_canvas",
                description="Draw inside bounded app canvas",
                risk_level=RiskLevel.R1,
                parameters_schema={"goal": "string", "subject": "string", "shape": "string", "target_app": "string"},
            ),
            handler,
        )
    else:
        tool = rt.registry.get("draw_on_canvas")
        tool.handler = handler


# ---------------------------------------------------------------------------
# 1. Canvas Drawing vs Screen Guidance Separation + Streamed _receive_loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_canvas_drawing_vs_screen_guidance_separation_and_receive_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    # Real canvas drawing phrases MUST match classify_canvas_drawing_request
    draw_cases = [
        ("Dibuja un reloj en Paint", "", "clock", "Paint"),
        ("haz un círculo en Paint", "", "circle", "Paint"),
        ("dibuja una casa en Excalidraw", "", "house", "Excalidraw"),
        ("pinta un sol en Canva", "", "sun", "Canva"),
        ("dibuja un círculo en Whiteboard", "", "circle", "Whiteboard"),
        ("dibuja una estrella en Figma", "", "star", "Figma"),
        ("dibuja un corazón en Illustrator", "", "heart", "Illustrator"),
        ("dibuja un triángulo en Photoshop", "", "triangle", "Photoshop"),
        ("dibuja un reloj en PowerPoint", "", "clock", "PowerPoint"),
        ("dibuja un reloj a las 3:15 en Paint", "", "clock", "Paint"),
        ("Dibujar las manecillas del reloj dentro del círculo", "", "clock", ""),
        ("dibuja un círculo", "Sin título - Paint", "circle", "Paint"),
    ]
    for phrase, active_win, expected_shape, expected_app in draw_cases:
        parsed = classify_canvas_drawing_request(phrase, active_window_title=active_win)
        assert parsed is not None, phrase
        assert parsed["shape"] == expected_shape, (phrase, parsed)
        assert parsed["target_app"] == expected_app, (phrase, parsed)

    clock_time = classify_canvas_drawing_request("dibuja un reloj a las 3:15 en Paint")
    assert clock_time is not None and clock_time.get("time_hint") == "3:15"

    # Overlay annotations & non-drawing app goals MUST NOT match classify_canvas_drawing_request
    non_draw_cases = [
        "Encierra el botón Guardar en pantalla",
        "Señala el botón de enviar",
        "Muéstrame dónde está el menú Archivo",
        "Dibuja un círculo en la pantalla",
        "Dibuja una flecha apuntando al botón Guardar",
        "Señala el botón Guardar en Paint",
        "Muéstrame dónde está el pincel en Paint",
        "crea una presentación en PowerPoint",
        "abre Paint",
        "quita las marcas de la pantalla",
        "si está todo correcto ahí nomás ya",
    ]
    for phrase in non_draw_cases:
        assert classify_canvas_drawing_request(phrase) is None, phrase

    rt = build_runtime(_isolated_repo(tmp_path, "v115_sep"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: "")
    try:
        # Streamed _receive_loop: canvas drawing phrases NEVER force heard.guide = True
        for chunks in (
            ["Dibuja un reloj en Paint"],
            ["haz un círculo en Paint"],
            ["dibuja un círculo en", " Paint"],
            ["dibuja un círculo en", " Excalidraw"],
            ["pinta un sol en Canva"],
            ["dibuja un círculo en Whiteboard"],
        ):
            bridge.running = True
            msgs = [
                _fake_live_server_msg(in_text=c, turn_complete=(i == len(chunks) - 1))
                for i, c in enumerate(chunks)
            ]
            await bridge._receive_loop(_ScriptedLiveSession(msgs), asyncio.Lock())
            cur_turn = bridge._turns.current()
            assert cur_turn is not None
            assert cur_turn.guide is False, f"heard.guide wrongly forced True for {chunks!r}"

        # Screen guidance phrases STILL set heard.guide = True
        for guide_phrase in (
            "Encierra el botón Guardar en pantalla",
            "Señala el botón Guardar",
            "Muéstrame dónde está el botón Enviar",
        ):
            bridge.running = True
            await bridge._receive_loop(
                _ScriptedLiveSession([_fake_live_server_msg(in_text=guide_phrase, turn_complete=True)]),
                asyncio.Lock(),
            )
            cur_turn = bridge._turns.current()
            assert cur_turn is not None
            assert cur_turn.guide is True, f"heard.guide expected True for {guide_phrase!r}"
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. submit_text_command Routing, Crisp Pill Labels & Truthful Verification Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_submit_text_command_and_run_jarvis_tool_draw_on_canvas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    # Crisp task pill labels
    assert LiveVoiceBridge._infer_tool_pill_label("draw_on_canvas", {"subject": "reloj", "target_app": "Paint"}) == "Dibujando reloj en Paint"
    assert LiveVoiceBridge._infer_tool_pill_label("draw_on_canvas", {"shape": "clock", "target_app": "Paint"}) == "Dibujando reloj en Paint"
    assert LiveVoiceBridge._infer_tool_pill_label("draw_on_canvas", {"target_app": "Paint"}) == "Dibujando en Paint"
    assert LiveVoiceBridge._infer_tool_pill_label("draw_on_canvas", {}) == "Dibujando en pantalla"
    assert LiveVoiceBridge._infer_tool_pill_label("draw_on_canvas", {"goal": "dibuja una casa en Excalidraw"}) == "Dibujando casa en Excalidraw"

    # _extract_run_jarvis_tool_args normalizes query/subject/shape/target_app/time_hint
    ext = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "draw_on_canvas",
        {"tool_name": "draw_on_canvas", "query": "Dibuja un reloj a las 10:10 en Paint"},
    )
    assert ext["goal"] == "Dibuja un reloj a las 10:10 en Paint"
    assert ext["subject"] == "reloj"
    assert ext["shape"] == "clock"
    assert ext["target_app"] == "Paint"
    assert ext["time_hint"] == "10:10"

    rt = build_runtime(_isolated_repo(tmp_path, "v115_draw_exec"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: "")

    draw_calls: list[dict[str, Any]] = []
    draw_done = threading.Event()
    pills: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.task_pill", lambda _t, p: pills.append(dict(p)))

    def _fake_draw_handler(args: dict[str, Any]) -> dict[str, Any]:
        draw_calls.append(dict(args))
        draw_done.set()
        return {
            "ok": True,
            "verified": True,
            "visual_decision_verified": True,
            "strokes_drawn": 16,
            "strokes_total": 16,
            "subject": "reloj",
            "window_title": "Sin título - Paint",
            "summary_es": "Dibujé el reloj en Paint.",
        }

    _ensure_draw_tool_registered(rt, _fake_draw_handler)

    def _fake_exec_step(**kwargs: Any) -> tuple[ToolResult, Any, Any]:
        tname = str(kwargs["tool_name"])
        targs = dict(kwargs["arguments"])
        if tname == "draw_on_canvas":
            out = _fake_draw_handler(targs)
            return ToolResult(request_id="r_draw", tool_name=tname, ok=bool(out.get("ok")), verified=bool(out.get("verified")), output=out), None, None
        return ToolResult(request_id="r_other", tool_name=tname, ok=True, verified=True, output={"ok": True, "verified": True}), None, None

    rt.executor.execute_step = _fake_exec_step  # type: ignore[assignment]
    try:
        # 1) submit_text_command("Dibuja un reloj en Paint") routes to draw_on_canvas, NOT guide_on_screen
        res_submit = bridge.submit_text_command("Dibuja un reloj en Paint")
        assert res_submit["ok"] is True
        assert res_submit["route"] == "draw_on_canvas"
        assert res_submit["target_app"] == "Paint"
        assert res_submit["shape"] == "clock"
        assert draw_done.wait(timeout=4.0)
        assert len(draw_calls) == 1
        assert draw_calls[0]["target_app"] == "Paint"
        assert any(p["phase"] == "running" and p["label"] == "Dibujando reloj en Paint" for p in pills)

        # 2) submit_text_command("Encierra el botón Guardar en pantalla") STILL routes to guide_on_screen
        res_guide = bridge.submit_text_command("Encierra el botón Guardar en pantalla")
        assert res_guide["ok"] is True
        assert res_guide["route"] == "guide_on_screen"

        # 3) run_jarvis_tool(tool_name="draw_on_canvas", ...) registers active op for STOP & enforces verification gate
        reg_ops: list[str] = []
        unreg_ops: list[str] = []
        monkeypatch.setattr(
            bridge,
            "_register_orchestrator_active_op",
            lambda op_id, label, _cb=None: reg_ops.append(label) or op_id,
        )
        monkeypatch.setattr(
            bridge,
            "_unregister_orchestrator_active_op",
            lambda op_id: unreg_ops.append(op_id),
        )
        pills.clear()
        res_ok = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "draw_on_canvas", "query": "Dibuja un reloj en Paint"}
        )
        assert res_ok["ok"] is True and res_ok["verified"] is True
        assert any("voice:draw_on_canvas:Paint" in lbl for lbl in reg_ops)
        assert len(unreg_ops) == 1
        assert any(p["phase"] == "running" and p["label"] == "Dibujando reloj en Paint" for p in pills)
        assert any(p["phase"] == "done" and p["status"] == "succeeded" and p["verified"] is True for p in pills)

        # Unverified canvas draw (e.g., frame unchanged) MUST be flagged honestly by verification gate
        pills.clear()
        rt.executor.execute_step = lambda **kw: (  # type: ignore[assignment]
            ToolResult(
                request_id="r_unver",
                tool_name=str(kw["tool_name"]),
                ok=True,
                verified=False,
                output={"ok": True, "verified": False, "visual_decision_verified": False, "strokes_drawn": 16},
            ),
            None,
            None,
        )
        res_unver = await bridge._dispatch_run_jarvis_tool(
            {"tool_name": "draw_on_canvas", "subject": "reloj", "target_app": "Paint"}
        )
        assert res_unver["ok"] is False
        assert res_unver["verified"] is False
        assert res_unver["must_report_failure_honestly"] is True
        assert any(p["phase"] == "done" and p["status"] == "unverified" and p["label"] == "Sin verificar" for p in pills)
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Smart Reroute in operate_desktop_app (Paint -> draw_on_canvas,
#    PowerPoint/Excel/etc. -> operate_screen_and_web, Calc/Notepad -> UIA)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_operate_desktop_app_smart_reroutes_and_preserves_calc_notepad(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v115_reroute"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    monkeypatch.setattr(bridge, "_get_effective_active_window_title", lambda: "Sin título - Paint")

    dispatched: list[tuple[str, dict[str, Any]]] = []

    def _fake_exec_step(**kwargs: Any) -> tuple[ToolResult, Any, Any]:
        tname = str(kwargs["tool_name"])
        targs = dict(kwargs["arguments"])
        dispatched.append((tname, targs))
        return (
            ToolResult(
                request_id=f"req_{len(dispatched)}",
                tool_name=tname,
                ok=True,
                verified=True,
                output={
                    "ok": True,
                    "verified": True,
                    "visual_decision_verified": True,
                    "status": "completed",
                    "display_value": "391" if tname == "operate_desktop_app" else "",
                    "summary_es": f"OK {tname}",
                },
            ),
            None,
            None,
        )

    rt.executor.execute_step = _fake_exec_step  # type: ignore[assignment]
    try:
        # 1) Exact live failure at 00:56:19 -> reroutes cleanly to draw_on_canvas!
        r_hands = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "operate_desktop_app",
                "query": "Dibujar las manecillas del reloj dentro del círculo",
            }
        )
        assert r_hands["ok"] is True and r_hands["verified"] is True
        assert dispatched[-1][0] == "draw_on_canvas"
        assert dispatched[-1][1]["shape"] == "clock"
        assert dispatched[-1][1]["target_app"] == "Paint"

        # 2) Paint drawing via operate_desktop_app -> draw_on_canvas
        r_paint = await bridge._run_voice_tool_body(
            "operate_desktop_app",
            {"app": "Paint", "goal": "Dibuja un reloj"},
        )
        assert r_paint["ok"] is True
        assert dispatched[-1][0] == "draw_on_canvas"
        assert dispatched[-1][1]["target_app"] == "Paint"

        # 3) Universal desktop apps (PowerPoint, Excel, Word, CapCut, Blender, VS Code) -> operate_screen_and_web
        for app_name, goal_txt in (
            ("PowerPoint", "Crea una presentación de 3 diapositivas"),
            ("Excel", "Escribe Ventas en la celda A1"),
            ("Word", "Redacta un título centrado"),
            ("CapCut", "Importa el clip de video"),
            ("Blender", "Agrega un cubo al centro"),
            ("VS Code", "Abre la terminal integrada"),
        ):
            r_app = await bridge._dispatch_run_jarvis_tool(
                {
                    "tool_name": "operate_desktop_app",
                    "app": app_name,
                    "goal": goal_txt,
                }
            )
            assert r_app["ok"] is True and r_app["verified"] is True, app_name
            assert dispatched[-1][0] == "operate_screen_and_web", (app_name, dispatched[-1])
            assert dispatched[-1][1]["action"] == "run"
            assert dispatched[-1][1]["mode"] == "act"
            assert dispatched[-1][1]["target_app"] == app_name
            assert goal_txt in dispatched[-1][1]["goal"]

        # 4) Calculator & Notepad MUST stay on deterministic UIA operate_desktop_app fast-path!
        r_calc = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "operate_desktop_app",
                "app": "calculadora",
                "action": "calculate",
                "expression": "17*23",
            }
        )
        assert r_calc["ok"] is True and r_calc["verified"] is True
        assert dispatched[-1][0] == "operate_desktop_app"
        assert dispatched[-1][1]["app"].lower() == "calculadora"
        assert dispatched[-1][1]["expression"] == "17*23"

        r_note = await bridge._dispatch_run_jarvis_tool(
            {
                "tool_name": "operate_desktop_app",
                "app": "bloc de notas",
                "action": "type_text",
                "text": "Hola NOVA",
            }
        )
        assert r_note["ok"] is True and r_note["verified"] is True
        assert dispatched[-1][0] == "operate_desktop_app"
        assert "bloc" in dispatched[-1][1]["app"].lower()
        assert dispatched[-1][1]["text"] == "Hola NOVA"

        # 5) System instruction (built dynamically outside compact constant) covers draw_on_canvas & universal desktop apps
        sys_txt = bridge._build_live_system_instruction("Richie")
        assert "draw_on_canvas" in sys_txt
        assert "operate_screen_and_web" in sys_txt
        assert "PowerPoint" in sys_txt
        assert "Paint" in sys_txt
        assert "no puedo dibujar" in sys_txt.lower()
        assert "draw_on_canvas" in VOICE_SYSTEM_INSTRUCTION
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Strict Blocking in guide_only, paused, and stopped States
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v115_guide_only_paused_and_stopped_strictly_block_draw_on_canvas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v115_guards"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)

    exec_calls: list[str] = []
    _ensure_draw_tool_registered(rt, lambda a: exec_calls.append("handler") or {"ok": True, "verified": True})

    def _spy_exec(**kwargs: Any) -> tuple[ToolResult, Any, Any]:
        exec_calls.append(str(kwargs["tool_name"]))
        return ToolResult(request_id="r", tool_name=str(kwargs["tool_name"]), ok=True, verified=True, output={"ok": True, "verified": True}), None, None

    rt.executor.execute_step = _spy_exec  # type: ignore[assignment]
    try:
        # 1) guide_only mode strictly blocks draw_on_canvas (direct, run_jarvis_tool, operate_desktop_app reroute, submit_text_command)
        rt.voice.skydive_action_mode = "guide"
        r_g1 = await bridge._run_voice_tool_body("draw_on_canvas", {"subject": "reloj", "target_app": "Paint"})
        assert r_g1["ok"] is False and r_g1["blocked"] is True
        r_g2 = await bridge._dispatch_run_jarvis_tool({"tool_name": "draw_on_canvas", "query": "Dibuja un reloj en Paint"})
        assert r_g2["ok"] is False and r_g2["blocked"] is True
        r_g3 = await bridge._dispatch_run_jarvis_tool({"tool_name": "operate_desktop_app", "query": "Dibujar las manecillas del reloj dentro del círculo"})
        assert r_g3["ok"] is False and r_g3["blocked"] is True
        r_g4 = bridge.submit_text_command("Dibuja un reloj en Paint")
        assert r_g4.get("route") != "draw_on_canvas"
        assert "draw_on_canvas" not in exec_calls and "handler" not in exec_calls

        # 2) paused state strictly blocks draw_on_canvas
        rt.voice.skydive_action_mode = "act"
        exec_calls.clear()
        bridge.pause_session(source="ui")
        r_p1 = await bridge._run_voice_tool_body("draw_on_canvas", {"subject": "reloj", "target_app": "Paint"})
        assert r_p1["ok"] is False and r_p1["blocked"] is True and r_p1["state"] == "paused"
        r_p2 = await bridge._dispatch_run_jarvis_tool({"tool_name": "draw_on_canvas", "subject": "reloj", "target_app": "Paint"})
        assert r_p2["ok"] is False and r_p2["blocked"] is True
        r_p3 = await bridge._dispatch_run_jarvis_tool({"tool_name": "operate_desktop_app", "query": "Dibujar las manecillas del reloj dentro del círculo"})
        assert r_p3["ok"] is False and r_p3["blocked"] is True
        r_p4 = bridge.submit_text_command("Dibuja un reloj en Paint")
        assert r_p4["ok"] is False and r_p4["blocked"] is True
        assert exec_calls == []

        # 3) stopped state strictly blocks draw_on_canvas
        bridge.resume_session(source="ui")
        bridge.stop_session(reason="test_stop", source="ui")
        r_s1 = await bridge._run_voice_tool_body("draw_on_canvas", {"subject": "reloj", "target_app": "Paint"})
        assert r_s1["ok"] is False and r_s1["blocked"] is True and r_s1["state"] == "stopped"
        r_s2 = await bridge._dispatch_run_jarvis_tool({"tool_name": "draw_on_canvas", "subject": "reloj", "target_app": "Paint"})
        assert r_s2["ok"] is False and r_s2["blocked"] is True
        r_s3 = await bridge._dispatch_run_jarvis_tool({"tool_name": "operate_desktop_app", "query": "Dibujar las manecillas del reloj dentro del círculo"})
        assert r_s3["ok"] is False and r_s3["blocked"] is True
        r_s4 = bridge.submit_text_command("Dibuja un reloj en Paint")
        assert r_s4["ok"] is False and r_s4["blocked"] is True
        assert exec_calls == []
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 5. v112 Passive Listening Compatibility, Registry Sets & Strict Live Budgets
# ---------------------------------------------------------------------------


def test_v115_passive_listening_wiring_and_strict_live_budgets() -> None:
    # Tool registration sets
    assert "draw_on_canvas" in LiveVoiceBridge._DELEGATED_EXECUTOR_TOOLS
    assert "draw_on_canvas" in LiveVoiceBridge._VISUAL_BOOST_TOOLS
    assert "draw_on_canvas" in LiveVoiceBridge._VERIFICATION_GATED_TOOLS
    assert "draw_on_canvas" in {t.name for t in VOICE_TOOLS}
    draw_decl = next(t for t in VOICE_TOOLS if t.name == "draw_on_canvas")
    strokes_prop = draw_decl.parameters.properties["strokes"]
    assert strokes_prop.items is not None
    assert strokes_prop.items.items is not None
    assert strokes_prop.items.items.items is not None
    run_tool = next(t for t in LIVE_FAST_TOOLS if t.name == "run_jarvis_tool")
    assert "draw_on_canvas" in (run_tool.description or "")
    assert "operate_desktop_app" in (run_tool.description or "")
    assert "guide_on_screen" in (run_tool.description or "")
    assert "find_on_screen" in (run_tool.description or "")
    assert "research_and_prepare_solution" in (run_tool.description or "")

    # v112 passive listening: drawing & desktop commands MUST respond; pure acks stay silent
    for actionable in (
        "dibuja un reloj en Paint",
        "haz un círculo en Paint",
        "dibuja una casa en Excalidraw",
        "pinta un sol en Canva",
        "crea una presentación en PowerPoint",
    ):
        cls = classify_passive_utterance(actionable, passive_mode=True)
        assert cls["should_respond"] is True, (actionable, cls)

    for silent_ack in (
        "si está todo correcto ahí nomás ya",
        "ok perfecto gracias",
        "todo bien por ahora",
        "qué bien va esto",
    ):
        cls = classify_passive_utterance(silent_ack, passive_mode=True)
        assert cls["should_respond"] is False, (silent_ack, cls)

    # Strict Live prompt & tool budgets
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
