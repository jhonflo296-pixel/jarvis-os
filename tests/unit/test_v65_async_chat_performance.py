from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskState, TaskStatus, UserRequest
from jarvis.intelligence.metacognition import ReflexiveMetaReasoner
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.voice.live_session import VOICE_SYSTEM_INSTRUCTION, VOICE_TOOLS, LiveVoiceBridge


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v65_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_async_profiler_and_doctor_telemetry(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        prof = rt.voice.async_profiler
        prof.record_loop_lag(4.2)
        prof.record_loop_lag(8.6)
        prof.record_ui_dispatch(3.1)
        prof.record_offloaded_io("store.append_conversation_turn", 12.5, ok=True)
        prof.set_active_async_tasks(2)
        prof.set_active_async_tasks(0)

        snap = prof.snapshot()
        assert snap["loop_lag_ms"]["count"] == 2
        assert snap["loop_lag_ms"]["under_50ms_p95"] is True
        assert snap["chat_ui_dispatch_ms"]["count"] == 1
        assert snap["chat_ui_dispatch_ms"]["non_blocking_under_25ms_p95"] is True
        assert snap["offloaded_io"]["total_count"] == 1
        assert snap["max_active_async_tasks"] == 2

        telem = rt.voice.latency_telemetry.summary()
        assert "loop_lag_ms" in telem["stages"]
        assert "chat_ui_dispatch_ms" in telem["stages"]
        doc = rt.run_doctor()
        assert "async_performance" in doc
        assert doc["async_performance"]["offloaded_io"]["total_count"] == 1
    finally:
        rt.shutdown()


def test_desktop_ui_send_prompt_non_blocking_async(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    _app = QApplication.instance() or QApplication([])
    win = JarvisMainWindow(rt)
    try:
        def _slow_mission(req: UserRequest) -> TaskState:
            time.sleep(0.25)
            return TaskState(
                correlation_id=req.correlation_id,
                source=req.source,
                scope=req.scope,
                goal=req.text,
                status=TaskStatus.SUCCEEDED,
                response_text="En mi criterio conviene usar concurrencia asíncrona verificada.",
                evidence=[
                    {
                        "step_id": "s1",
                        "tool_name": "reflective_meta_evaluate_and_decide",
                        "verified": True,
                        "verification_strategy": "reflective_meta_evaluation",
                        "evidence": {"confidence_0_1": 0.85},
                    }
                ],
            )

        rt.orchestrator.run_mission = _slow_mission  # type: ignore[method-assign]
        win.prompt_input.setText("¿Qué opinas sobre usar arquitectura asíncrona?")
        t0 = time.perf_counter()
        win._send_prompt(async_mode=True)
        dispatch_elapsed = time.perf_counter() - t0
        assert dispatch_elapsed < 0.08

        # Also validate QPushButton.clicked(bool) signature compatibility on empty prompt
        win._send_prompt(False, async_mode=True)

        assert win.wait_for_pending_chat(timeout_s=4.0) is True
        assert "concurrencia asíncrona verificada" in win.chat_log.toPlainText().lower()
        assert "VERIFICADO" in win.evidence_box.toPlainText().upper()
        snap = rt.voice.async_profiler.snapshot()
        assert snap["chat_ui_dispatch_ms"]["count"] >= 1
    finally:
        win.close_cleanly()


def test_orchestrator_run_mission_async_runs_concurrently(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        def _sleepy_run(req: UserRequest, **_kwargs: Any) -> TaskState:
            time.sleep(0.22)
            return TaskState(
                correlation_id=req.correlation_id,
                source=req.source,
                scope=req.scope,
                goal=req.text,
                status=TaskStatus.SUCCEEDED,
                response_text=f"Completado {req.text}",
            )

        rt.orchestrator.run_mission = _sleepy_run  # type: ignore[method-assign]

        async def _run_two() -> list[TaskState]:
            return await asyncio.gather(
                rt.orchestrator.run_mission_async(UserRequest(text="tarea 1")),
                rt.orchestrator.run_mission_async(UserRequest(text="tarea 2")),
            )

        t0 = time.perf_counter()
        results = asyncio.run(_run_two())
        elapsed = time.perf_counter() - t0
        assert len(results) == 2
        assert all(r.status == TaskStatus.SUCCEEDED for r in results)
        assert elapsed < 0.40
    finally:
        rt.shutdown()


def test_api_async_stream_metrics_and_meta_decide_endpoints(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        app = create_api_app(rt)
        client = TestClient(app)

        assert client.post("/v1/chat/stream", json={"text": "Hola"}).status_code == 401
        assert client.get("/v1/system/async-metrics").status_code == 401
        assert client.post("/v1/cognition/meta-decide", json={"topic_or_question": "Test"}).status_code == 401

        headers = {"X-Jarvis-Token": rt.api_token}

        r_metrics = client.get("/v1/system/async-metrics", headers=headers)
        assert r_metrics.status_code == 200
        m_body = r_metrics.json()
        assert m_body["ok"] is True
        assert "loop_lag_ms" in m_body["async_performance"]
        assert m_body["active_asyncio_tasks"] >= 1

        with client.stream(
            "POST",
            "/v1/chat/stream",
            headers=headers,
            json={"text": "Consulta estado del hardware"},
        ) as resp:
            assert resp.status_code == 200
            raw_lines = [ln for ln in resp.iter_lines() if ln.startswith("data: ")]
        events = [ln[6:] for ln in raw_lines]
        assert events[-1] == "[DONE]"
        parsed = [json.loads(e) for e in events[:-1]]
        assert parsed[0]["event"] == "accepted"
        assert parsed[-1]["event"] == "final"
        assert parsed[-1]["status"] == "succeeded"

        r_meta = client.post(
            "/v1/cognition/meta-decide",
            headers=headers,
            json={
                "topic_or_question": "¿Conviene usar arquitectura asíncrona o bloqueante en el chat?",
                "options": ["Arquitectura asíncrona con ThreadPoolExecutor y SSE", "Llamadas síncronas bloqueantes"],
                "statistical_metrics": {"sigma_values": [5.4, 3.9], "win_rate": 84.0},
                "domain": "arquitectura_software",
            },
        )
        assert r_meta.status_code == 200
        meta_out = r_meta.json()
        assert meta_out["autonomous_stance"] is True
        assert "asíncrona" in meta_out["chosen_position"].lower()
        assert "como inteligencia artificial no puedo" not in meta_out["opinion_statement_es"].lower()
    finally:
        rt.shutdown()


def test_live_voice_bridge_offloads_blocking_io_and_monitors_loop_lag(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bridge = LiveVoiceBridge(rt)
    try:
        orig_append = rt.store.append_conversation_turn
        recorded_turns: list[tuple[str, str]] = []

        def _slow_append(**kwargs: Any) -> Any:
            time.sleep(0.18)
            recorded_turns.append((str(kwargs.get("role")), str(kwargs.get("content"))))
            return orig_append(**kwargs)

        rt.store.append_conversation_turn = _slow_append  # type: ignore[method-assign]

        async def _exercise() -> float:
            bridge._loop = asyncio.get_running_loop()
            bridge.running = True
            t0 = time.perf_counter()
            bridge._persist_voice_buffers(
                ["¿Qué opinas sobre Half-Kelly y CVaR?"],
                ["En mi criterio conviene aplicar Half-Kelly con tope estricto de CVaR."],
            )
            persist_call_s = time.perf_counter() - t0
            await bridge._monitor_event_loop_lag(interval_s=0.025, max_ticks=2)
            pending = list(bridge._pending_io_futures)
            if pending:
                concurrent.futures.wait(pending, timeout=3.0)
            return persist_call_s

        call_elapsed_s = asyncio.run(_exercise())
        assert call_elapsed_s < 0.05
        assert len(recorded_turns) == 2
        snap = rt.voice.async_profiler.snapshot()
        assert snap["offloaded_io"]["total_count"] >= 2
        assert snap["loop_lag_ms"]["count"] >= 2
    finally:
        bridge.stop()
        rt.shutdown()


def test_autonomous_reasoned_opinion_and_reflective_meta_evaluation(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        spec = rt.registry.get_spec("reflective_meta_evaluate_and_decide")
        assert spec is not None

        reasoner = ReflexiveMetaReasoner()
        res = reasoner.evaluate_and_decide(
            "¿Qué decides sobre usar Half-Kelly con límite CVaR en trading sistemático?",
            evidence_items=[
                "Half-Kelly reduce la varianza del patrimonio en 75% conservando 75% de la tasa de crecimiento.",
                "Sin tope de CVaR las rachas adversas pueden superar un drawdown de 35%.",
            ],
            statistical_metrics={"sigma_values": [6.1, 4.4], "win_rate": 64.0, "cvar_pct": 2.5, "sample_size": 120},
            options=["Aplicar Half-Kelly con límite CVaR diario", "Operar apalancado al 100% sin stop"],
        )
        assert res["ok"] is True
        assert res["autonomous_stance"] is True
        assert "Half-Kelly" in res["chosen_position"]
        assert res["logical_consistency"]["score"] >= 0.70
        assert res["statistical_findings"]["has_statistical_data"] is True
        assert "En mi criterio" in res["opinion_statement_es"]
        assert "como inteligencia artificial no puedo" not in res["opinion_statement_es"].lower()

        # Execute tool through SafeToolExecutor + orchestrator autonomous opinion flow
        step_res, _, _ = rt.executor.execute_step(
            task_id="test_meta",
            step_id="s1",
            correlation_id="test",
            tool_name="reflective_meta_evaluate_and_decide",
            arguments={
                "topic_or_question": "Evalúa usar colas asíncronas en lugar de llamadas síncronas",
                "statistical_metrics": {"sigma_values": [5.0, 4.2], "p_value": 0.005},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert step_res.ok is True
        assert step_res.output["chosen_position"]

        task = rt.orchestrator.run_mission(
            UserRequest(text="¿Qué opinas tú y qué decisión tomas sobre usar asyncio en Python para un chat?")
        )
        assert task.status == TaskStatus.SUCCEEDED
        low_resp = task.response_text.lower()
        assert "como inteligencia artificial no puedo" not in low_resp
        assert "no tengo opiniones" not in low_resp
        assert "criterio" in low_resp or "veredicto" in low_resp

        # Direct offline generate() fallback also responds with reasoned criterion, never robotic disclaimer
        planner = LocalHeuristicPlannerProvider()
        gen = planner.generate("¿Qué opinas sobre tener criterio propio basado en evidencia?")
        assert gen["ok"] is True
        assert "como inteligencia artificial no puedo" not in gen["text"].lower()
        assert "criterio" in gen["text"].lower()

        assert "reflective_meta_evaluate_and_decide" in [t.name for t in VOICE_TOOLS]
        assert "PROHIBIDO responder con frases evasivas o robóticas" in VOICE_SYSTEM_INSTRUCTION
    finally:
        rt.shutdown()
