from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.core.contracts import TaskStatus, ToolResult
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider, is_explicit_resume_mission_request
from jarvis.tools import visual_agent as vis_mod
from jarvis.tools import windows_control as wc_mod
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(REPO_ROOT / "configs" / fname, root / "configs" / fname)
    return root


class _StubEventBus:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> None:
        self.events.append({"topic": topic, **(payload or {})})

    def subscribe(self, _topic: str, _cb: Any) -> str:
        return "sub_1"

    def unsubscribe(self, _sub_id: Any) -> None:
        return None


class _StubOrchestrator:
    def __init__(self) -> None:
        self.active_ops: dict[str, tuple[str, Any]] = {}
        self.registered_history: list[tuple[str, str]] = []
        self.unregistered_history: list[str] = []
        self.stop_calls: list[str] = []
        self.missions: list[Any] = []
        self.planner = CognitivePlanner(ModelRouter([], priority=[]), InMemoryToolRegistry())

    def register_active_operation(
        self,
        op_id: str,
        label: str = "",
        cancel_cb: Any = None,
    ) -> str:
        self.active_ops[op_id] = (label, cancel_cb)
        self.registered_history.append((op_id, label))
        return op_id

    def unregister_active_operation(self, op_id: str) -> None:
        self.active_ops.pop(op_id, None)
        self.unregistered_history.append(op_id)

    def stop_all(self, reason: str = "") -> dict[str, Any]:
        self.stop_calls.append(reason)
        cancelled_ops: list[str] = []
        for op_id, (_lbl, cb) in list(self.active_ops.items()):
            cancelled_ops.append(op_id)
            if callable(cb):
                cb()
        self.active_ops.clear()
        return {
            "stopped": True,
            "cancelled_tasks": list(cancelled_ops),
            "cancelled_operations": list(cancelled_ops),
            "killed_pids": [],
        }

    def run_mission(self, req: Any) -> Any:
        self.missions.append(req)
        return SimpleNamespace(
            task_id="task_stub_1",
            status=TaskStatus.SUCCEEDED,
            response_text="Operación completada y verificada.",
            evidence=[],
            pending_approval=None,
        )


def test_v102_operate_desktop_app_declared_and_within_live_budgets() -> None:
    voice_names = {t.name for t in VOICE_TOOLS}
    assert "operate_desktop_app" in voice_names

    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    run_tool = next(t for t in LIVE_FAST_TOOLS if t.name == "run_jarvis_tool")
    assert "operate_desktop_app" in (run_tool.description or "")
    assert "operate_desktop_app" in VOICE_SYSTEM_INSTRUCTION
    assert "operate_desktop_app" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "verified=True" in VOICE_SYSTEM_INSTRUCTION
    assert "verified=True" in VOICE_LIVE_COMPACT_INSTRUCTION

    extracted = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "operate_desktop_app",
        {
            "tool_name": "operate_desktop_app",
            "app_name": "Calculadora",
            "action": "calculate",
            "expression": "17*23",
            "query": "Calcular 17 por 23",
        },
    )
    assert extracted["app"].lower() == "calculadora"
    assert extracted["action"] == "calculate"
    assert extracted["expression"] == "17*23"
    assert extracted["goal"] == "Calcular 17 por 23"
    assert extracted["launch_if_missing"] is True


@pytest.mark.asyncio
async def test_v102_voice_reroutes_calculator_screen_op_to_operate_desktop_app(
    tmp_path: Path,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "reroute_calc"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    dispatched: list[tuple[str, dict[str, Any]]] = []

    def _fake_exec_step(**kwargs: Any) -> tuple[ToolResult, Any, Any]:
        tname = str(kwargs["tool_name"])
        targs = dict(kwargs["arguments"])
        dispatched.append((tname, targs))
        return (
            ToolResult(
                request_id="req_1",
                tool_name=tname,
                ok=True,
                verified=True,
                output={
                    "ok": True,
                    "verified": True,
                    "status": "completed",
                    "display_value": "42",
                    "expected_value": "42",
                    "summary_es": "Resultado verificado en Calculadora: 42.",
                },
            ),
            None,
            None,
        )

    rt.executor.execute_step = _fake_exec_step  # type: ignore[assignment]
    try:
        res = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "mode": "act",
                "target_app": "Calculadora",
                "goal": "Calcular 6 por 7 en la Calculadora",
            },
        )
        assert len(dispatched) == 1
        assert dispatched[0][0] == "operate_desktop_app"
        assert dispatched[0][1]["app"] == "calculadora"
        assert dispatched[0][1]["action"] == "calculate"
        assert dispatched[0][1]["expression"].replace(" ", "") == "6*7"
        assert res["ok"] is True
        assert res["verified"] is True
        assert res["observed_visible_value"] == "42"
        assert "verification_directive" not in res
    finally:
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v102_truthful_verification_gate_blocks_false_success_on_171_or_unverified(
    tmp_path: Path,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "truthful_gate"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    fake_outputs: list[dict[str, Any]] = [
        {
            "ok": False,
            "verified": False,
            "status": "verification_failed",
            "display_value": "171",
            "expected_value": "391",
            "error": "La pantalla muestra 171.",
        },
        {
            "ok": False,
            "status": "unverified",
            "observed_text": "171",
            "summary_es": "No verificado.",
        },
        {
            "ok": True,
            "status": "completed",
            "display_value": "171",
            "expected_value": "391",
        },
    ]

    def _fake_exec_step(**kwargs: Any) -> tuple[ToolResult, Any, Any]:
        out = fake_outputs.pop(0)
        return (
            ToolResult(request_id="req_gate", tool_name=str(kwargs["tool_name"]), ok=bool(out.get("ok")), output=out),
            None,
            None,
        )

    rt.executor.execute_step = _fake_exec_step  # type: ignore[assignment]
    try:
        call1 = SimpleNamespace(
            id="c1",
            name="operate_desktop_app",
            args={"app": "calculadora", "action": "calculate", "expression": "17*23"},
        )
        fr1 = await bridge._execute_single_voice_call(call1)
        r1 = fr1.response["result"]
        assert r1["ok"] is False
        assert r1["verified"] is False
        assert r1["observed_visible_value"] == "171"
        assert r1["must_report_failure_honestly"] is True
        assert r1["already_done_do_not_repeat"] is False
        assert "PROHIBIDO afirmar que el cálculo o acción terminó correctamente" in r1["verification_directive"]
        assert "171" in r1["verification_directive"]

        call2 = SimpleNamespace(
            id="c2",
            name="operate_screen_and_web",
            args={"action": "run", "goal": "Verificar pantalla genérica"},
        )
        fr2 = await bridge._execute_single_voice_call(call2)
        r2 = fr2.response["result"]
        assert r2["ok"] is False
        assert r2["verified"] is False
        assert r2["observed_visible_value"] == "171"
        assert "PROHIBIDO afirmar que el cálculo o acción terminó correctamente" in r2["verification_directive"]

        # Even if a tool mistakenly sets ok=True despite a display/expected mismatch, gate catches it!
        call3 = SimpleNamespace(
            id="c3",
            name="run_jarvis_tool",
            args={"tool_name": "operate_desktop_app", "app": "calculadora", "action": "calculate", "expression": "17*23"},
        )
        fr3 = await bridge._execute_single_voice_call(call3)
        r3 = fr3.response["result"]
        assert r3["ok"] is False
        assert r3["verified"] is False
        assert r3["observed_visible_value"] == "171"
        assert "PROHIBIDO afirmar que el cálculo o acción terminó correctamente" in r3["verification_directive"]
    finally:
        bridge.stop()
        rt.shutdown()


def test_v102_submit_text_command_routes_calculator_to_operate_desktop_app_and_redirects_mid_flight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "skydive_calc_redirect"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    sent_to_live: list[dict[str, Any]] = []
    calc_calls: list[dict[str, Any]] = []
    local_calls: list[dict[str, Any]] = []
    done_calc = threading.Event()
    done_local = threading.Event()

    calc_tool = rt.registry.get("operate_desktop_app")
    assert calc_tool is not None

    def _fake_calc(args: dict[str, Any]) -> dict[str, Any]:
        calc_calls.append(dict(args))
        done_calc.set()
        return {
            "ok": False,
            "verified": False,
            "status": "verification_failed",
            "display_value": "171",
            "expected_value": "391",
            "error": "La Calculadora mostró 171 en lugar del resultado esperado.",
        }

    local_tool = rt.registry.get("local_edit_text")
    assert local_tool is not None

    def _fake_local(args: dict[str, Any]) -> dict[str, Any]:
        local_calls.append(dict(args))
        done_local.set()
        return {
            "ok": True,
            "status": "completed",
            "visual_decision_verified": True,
            "summary_es": "Texto actualizado.",
        }

    monkeypatch.setattr(calc_tool, "handler", _fake_calc)
    monkeypatch.setattr(local_tool, "handler", _fake_local)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)

    events: list[tuple[str, dict[str, Any]]] = []
    sub = rt.event_bus.subscribe("*", lambda topic, payload: events.append((topic, dict(payload or {}))))

    class _FakeLive:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            sent_to_live.append(kwargs)

    async def _run() -> None:
        bridge._loop = asyncio.get_running_loop()
        bridge._send_lock = asyncio.Lock()
        bridge._session = _FakeLive()

        # 1) Calculator command bypasses gemini-live-1 and runs deterministic operate_desktop_app
        res_calc = bridge.submit_text_command("Usa la Calculadora de Windows para calcular 17 por 23.")
        assert res_calc["ok"] is True
        assert res_calc["route"] == "operate_desktop_app"
        assert done_calc.wait(timeout=4.0)
        assert len(calc_calls) == 1
        assert calc_calls[0]["app"] == "calculadora"
        assert calc_calls[0]["expression"].replace(" ", "") == "17*23"
        assert sent_to_live == []

        # 2) While _visual_op_inflight=True, a mid-execution local-visual correction redirects instead of visual_operation_busy
        bridge._visual_op_inflight = True
        res_redir = bridge.submit_text_command("Escribe: NOVA 456")
        assert res_redir["ok"] is True
        assert res_redir.get("redirected") is True
        assert res_redir["route"] == "local_deterministic"
        assert done_local.wait(timeout=4.0)
        assert local_calls == [{"goal": "Escribe: NOVA 456"}]
        assert any(t == "agent.redirecting" for t, _ in events)
        assert not any(t == "agent.safety_stop" for t, _ in events)

        # 3) Concurrent local text edit while _local_text_inflight=True still returns busy
        bridge._visual_op_inflight = False
        bridge._local_text_inflight = True
        res_busy = bridge.submit_text_command("Escribe: NOVA 789")
        assert res_busy["ok"] is False
        assert res_busy["error"] == "visual_operation_busy"
        bridge._local_text_inflight = False

    try:
        asyncio.run(_run())
    finally:
        rt.event_bus.unsubscribe(sub)
        bridge._session = None
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v102_active_voice_visual_op_registers_with_orchestrator_and_stop_cancels_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_orch = _StubOrchestrator()
    bus = _StubEventBus()
    started = threading.Event()
    release = threading.Event()
    cancelled_inside = threading.Event()

    def _blocking_exec_step(**kwargs: Any) -> tuple[ToolResult, Any, Any]:
        started.set()
        release.wait(timeout=3.0)
        return (
            ToolResult(
                request_id="req_stop",
                tool_name=str(kwargs["tool_name"]),
                ok=False,
                output={"ok": False, "status": "stopped_by_user", "summary_es": "Detenido."},
            ),
            None,
            None,
        )

    rt = SimpleNamespace(
        config=SimpleNamespace(root_dir=tmp_path),
        event_bus=bus,
        orchestrator=stub_orch,
        executor=SimpleNamespace(execute_step=_blocking_exec_step),
        registry=SimpleNamespace(get_spec=lambda _n: None),
        voice=SimpleNamespace(
            voice_name="Kore",
            skydive_silent_mode=True,
            skydive_speed="turbo",
            skydive_action_mode="act",
            cognitive_state=SimpleNamespace(paused=False, update=lambda **_kw: None),
            gate=SimpleNamespace(muted=False, speaker_muted=False, is_speaking=False),
            latency_telemetry=None,
            command_ledger=None,
        ),
        session=SimpleNamespace(mode=None),
        capture=SimpleNamespace(screen_enabled=False),
        realtime_adapter=None,
        logger=None,
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]

    def _on_stop_flag(**_kw: Any) -> None:
        cancelled_inside.set()
        release.set()

    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", _on_stop_flag)
    monkeypatch.setattr(LiveVoiceBridge, "_release_held_inputs_safe", staticmethod(lambda: None))
    try:
        task = asyncio.create_task(
            bridge._run_visual_operator_serialized("operate_screen_and_web", {"action": "run", "goal": "Navegar en prueba"})
        )
        for _ in range(100):
            if started.is_set() and stub_orch.active_ops:
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        assert len(stub_orch.active_ops) == 1

        stop_res = stub_orch.stop_all("STOP test")
        assert len(stop_res["cancelled_operations"]) == 1
        assert len(stop_res["cancelled_tasks"]) == 1
        assert cancelled_inside.is_set()

        out = await task
        assert out["ok"] is False
        assert out["verified"] is False
        assert len(stub_orch.active_ops) == 0
        assert len(stub_orch.unregistered_history) == 1
    finally:
        bridge.stop()


def test_v102_skydive_bar_pause_calls_trigger_and_clear_visual_pause_and_desktop_stop_reports_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "ui_pause_stop"), offline=True)
    pause_calls: list[str] = []
    fake_live = SimpleNamespace(_visual_paused=False, _visual_op_inflight=True, interrupt_audio=lambda: pause_calls.append("interrupt"))
    rt.live_voice = fake_live

    orig_trigger_pause = vis_mod.trigger_visual_pause
    orig_clear_pause = vis_mod.clear_visual_pause

    def _spy_trigger_pause(event_bus: Any = None) -> None:
        pause_calls.append("trigger_visual_pause")
        orig_trigger_pause(event_bus=event_bus)

    def _spy_clear_pause() -> None:
        pause_calls.append("clear_visual_pause")
        orig_clear_pause()

    monkeypatch.setattr(vis_mod, "trigger_visual_pause", _spy_trigger_pause)
    monkeypatch.setattr(vis_mod, "clear_visual_pause", _spy_clear_pause)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: pause_calls.append("release_inputs") or {"ok": True}, raising=False)

    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    win = JarvisMainWindow(rt)
    try:
        # Pause -> triggers trigger_visual_pause and syncs live_voice._visual_paused
        assert bar._toggle_pause_task_action() is True
        assert "trigger_visual_pause" in pause_calls
        assert fake_live._visual_paused is True
        assert bar.is_paused is True

        # Resume -> triggers clear_visual_pause and syncs live_voice._visual_paused
        assert bar._toggle_pause_task_action() is False
        assert "clear_visual_pause" in pause_calls
        assert fake_live._visual_paused is False
        assert bar.is_paused is False

        # Desktop STOP reports both cancelled_tasks and cancelled_operations cleanly
        monkeypatch.setattr(
            rt.orchestrator,
            "stop_all",
            lambda _reason="": {
                "stopped": True,
                "cancelled_tasks": ["task_1", "voice_visual_1"],
                "cancelled_operations": ["voice_visual_1"],
                "killed_pids": [],
            },
        )
        win._trigger_stop()
        log_html = win.chat_log.toPlainText()
        assert "voice_visual_1" in log_html
        assert "Operaciones voz/visual canceladas" in log_html

        # Fresh non-stop GUI prompt clears stale prior STOP/pause
        vis_mod.trigger_visual_safety_stop(event_bus=None)
        vis_mod.trigger_visual_pause(event_bus=None)
        assert vis_mod.is_visual_safety_stop_set() is True
        assert vis_mod.is_visual_pause_set() is True
        JarvisMainWindow._clear_stale_visual_stop_for_fresh_prompt("Usa la Calculadora de Windows para calcular 17 por 23.")
        assert vis_mod.is_visual_safety_stop_set() is False
        assert vis_mod.is_visual_pause_set() is False
    finally:
        bar.close()
        win.close()
        rt.shutdown()


@pytest.mark.parametrize(
    "prompt",
    [
        "Reanuda la operación.",
        "Reanuda",
        "Reanudar",
        "Continúa la tarea",
        "Continúa con la tarea",
        "Retoma la operación",
        "Retoma la tarea",
        "Sigue con la tarea",
        "Por favor, reanuda la operación.",
        "NOVA, retoma la operación ahora.",
    ],
)
def test_v102_explicit_resume_requests_classify_as_resume_mission(prompt: str) -> None:
    planner = CognitivePlanner(ModelRouter([], priority=[]), InMemoryToolRegistry())
    assert is_explicit_resume_mission_request(prompt) is True
    intent = planner.classify_intent(prompt)
    assert intent.name == "resume_mission"
    assert intent.requires_tools is True


@pytest.mark.parametrize(
    "prompt,expected_intent,expected_tools",
    [
        ("Reanuda el video", "task_execution", True),
        ("Reanuda la música", "task_execution", True),
        ("Reanuda la percepción", "task_execution", True),
        ("Reanuda el proyecto", "task_execution", True),
        ("Ya inicié sesión, continúa con la tarea", "task_execution", True),
        ("¿Cómo funciona reanudar una operación sin ejecutar nada?", "conversation", False),
        ("No reanudes la operación", "conversation", False),
        ("Abre Bloc de notas, sin escribir ni guardar nada.", "task_execution", True),
        ("Abre la Calculadora, sin pulsar nada ni calcular nada.", "task_execution", True),
        ("No mires la pantalla, solo explica cómo trabajas.", "conversation", False),
    ],
)
def test_v102_resume_classifier_preserves_media_perception_handoffs_consultations_and_negations(
    prompt: str,
    expected_intent: str,
    expected_tools: bool,
) -> None:
    planner = CognitivePlanner(ModelRouter([], priority=[]), InMemoryToolRegistry())
    assert is_explicit_resume_mission_request(prompt) is False
    intent = planner.classify_intent(prompt)
    assert intent.name == expected_intent
    assert intent.requires_tools is expected_tools


def test_v102_negations_and_plan_single_clause_line_limit_preserved() -> None:
    heuristic = LocalHeuristicPlannerProvider()
    s_note, _ = heuristic._plan_clauses("Abre Bloc de notas, sin escribir ni guardar nada.")
    assert len(s_note) == 1 and s_note[0]["tool_name"] == "open_application"

    s_calc, _ = heuristic._plan_clauses("Abre la Calculadora, sin pulsar nada ni calcular nada.")
    assert len(s_calc) == 1 and s_calc[0]["tool_name"] == "open_application"

    s_handoff, _ = heuristic._plan_clauses("Ya inicié sesión, continúa con la tarea")
    assert len(s_handoff) == 1 and s_handoff[0]["tool_name"] == "operate_screen_and_web"
    assert s_handoff[0]["arguments"]["action"] == "resume"

    src = inspect.getsource(LocalHeuristicPlannerProvider._plan_single_clause)
    tree = ast.parse(src.lstrip())
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    line_span = (fn.end_lineno or 0) - fn.lineno + 1
    assert line_span <= 40, f"_plan_single_clause grew to {line_span} lines (>40)"


def test_v102_skydive_submit_text_command_routes_resume_mission_to_orchestrator(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "skydive_resume"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    seen_reqs: list[str] = []
    done_evt = threading.Event()

    def _fake_run_mission(req: Any) -> Any:
        seen_reqs.append(str(req.text))
        done_evt.set()
        return SimpleNamespace(status=TaskStatus.SUCCEEDED, response_text="Operación reanudada.")

    rt.orchestrator.run_mission = _fake_run_mission  # type: ignore[assignment]
    try:
        out = bridge.submit_text_command("Reanuda la operación.")
        assert out["ok"] is True
        assert out["route"] == "resume_mission"
        assert done_evt.wait(timeout=3.0)
        assert seen_reqs == ["Reanuda la operación."]
        time.sleep(0.05)
    finally:
        bridge.stop()
        rt.shutdown()
