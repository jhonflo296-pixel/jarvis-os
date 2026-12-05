from __future__ import annotations

import os
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    JarvisError,
    Plan,
    PlanStep,
    TaskState,
    TaskStatus,
    UserRequest,
)
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.learning import (
    ContinuousLearningEngine,
    infer_learning_category,
    parse_learning_instruction,
)
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.security.sandbox import PathSandbox


def test_continuous_learning_capture_recall_contradictions_and_redaction(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "jarvis.db")
    sandbox = PathSandbox(allowed_roots=[tmp_path], excluded_roots=[])
    ingestion = RagIngestionPipeline(store, sandbox)
    retriever = HybridRagRetriever(store)
    engine = ContinuousLearningEngine(
        store=store,
        ingestion=ingestion,
        retriever=retriever,
        knowledge_dir=tmp_path / "knowledge",
    )

    try:
        topic, knowledge = parse_learning_instruction(
            "Aprende esto: Regla RSI en cripto: Comprar solo cuando RSI 14 baje de 35 con tendencia alcista."
        )
        assert topic == "Regla RSI en cripto"
        assert "RSI 14" in knowledge
        assert infer_learning_category(knowledge) == "trading"

        out1 = engine.learn(
            topic,
            f"{knowledge} No filtrar clave OPENAI_API_KEY=sk-secret999999999999",
            tags=["rsi", "cripto"],
        )
        assert out1["ok"] is True
        assert out1["category"] == "trading"
        assert out1["rag_status"] == "indexed"
        assert "sk-secret" not in out1["learned_preview"]

        # Same exact rule repeated should not duplicate notebook lines
        out_dup = engine.learn(topic, f"{knowledge} No filtrar clave OPENAI_API_KEY=sk-secret999999999999")
        assert out_dup["rag_status"] == "unchanged"

        # Updating same topic tracks preference/knowledge evolution in preference_history
        out2 = engine.learn(topic, "Comprar cuando RSI 14 baje de 30 en marco diario.")
        assert len(out2["contradictions"]) == 1

        recalled = engine.recall("¿Qué sabes de RSI 14 en cripto?", top_k=5)
        assert recalled["ok"] is True and recalled["count"] >= 1
        assert "RSI 14" in recalled["summary"]

        hints = engine.recall_for_prompt("RSI cripto", limit=4)
        assert len(hints) >= 1 and "[trading]" in hints[0]
    finally:
        store.close()


def test_continuous_learning_auto_captures_mission_lessons(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "jarvis.db")
    sandbox = PathSandbox(allowed_roots=[tmp_path], excluded_roots=[])
    ingestion = RagIngestionPipeline(store, sandbox)
    retriever = HybridRagRetriever(store)
    engine = ContinuousLearningEngine(store=store, ingestion=ingestion, retriever=retriever)

    try:
        ok_task = TaskState(
            correlation_id="c1",
            source="cli",
            scope="workspace",
            goal="Analizar NVDA y simular escenario",
            status=TaskStatus.SUCCEEDED,
            plan=Plan(
                task_id="t1",
                goal="Analizar NVDA y simular escenario",
                steps=[
                    PlanStep(step_id="s1", title="Analizar", tool_name="analyze_market_ticker"),
                    PlanStep(step_id="s2", title="Simular", tool_name="simulate_future_scenarios"),
                ],
            ),
            completed_steps=["s1", "s2"],
            response_text="Escenario base favorable para NVDA.",
        )
        cap_ok = engine.capture_mission_lesson(ok_task)
        assert cap_ok is not None and cap_ok["ok"] is True
        assert cap_ok["category"] == "procedimiento"

        fail_task = TaskState(
            correlation_id="c2",
            source="cli",
            scope="workspace",
            goal="Abrir aplicación bloqueada",
            status=TaskStatus.FAILED,
            plan=Plan(
                task_id="t2",
                goal="Abrir aplicación bloqueada",
                steps=[PlanStep(step_id="s1", title="Abrir", tool_name="open_application")],
            ),
            error=JarvisError(code="R3_BLOCK", message="App fuera de lista blanca", recoverable=False),
        )
        cap_fail = engine.capture_mission_lesson(fail_task)
        assert cap_fail is not None and cap_fail["ok"] is True
        assert "Evitar fallo" in cap_fail["topic"]

        # Teaching tool itself must not self-recursively trigger automatic duplicate capture
        learn_task = TaskState(
            correlation_id="c3",
            source="cli",
            scope="workspace",
            goal="Aprende esto",
            status=TaskStatus.SUCCEEDED,
            plan=Plan(
                task_id="t3",
                goal="Aprende esto",
                steps=[PlanStep(step_id="s1", title="Aprender", tool_name="learn_knowledge")],
            ),
            completed_steps=["s1"],
        )
        assert engine.capture_mission_lesson(learn_task) is None
    finally:
        store.close()


def test_continuous_learning_runtime_api_ui_and_offline_missions(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    rt = build_runtime(tmp_repo, offline=True)
    _app = QApplication.instance() or QApplication([])
    try:
        # 1. Mission offline: learn & recall
        t_learn = rt.orchestrator.run_mission(
            UserRequest(text="Aprende esto: Regla de pausa: Descansar cinco minutos cada sesenta minutos.")
        )
        assert t_learn.status == TaskStatus.SUCCEEDED
        assert "Aprendido [procedimiento]" in t_learn.response_text or "Aprendido [" in t_learn.response_text

        t_recall = rt.orchestrator.run_mission(
            UserRequest(text="¿Qué has aprendido sobre pausa?")
        )
        assert t_recall.status == TaskStatus.SUCCEEDED
        assert "Conocimiento recuperado" in t_recall.response_text
        assert "cinco minutos" in t_recall.response_text.lower()

        # 2. Loopback API GET/POST /v1/learning
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}
        r_post = client.post(
            "/v1/learning",
            headers=headers,
            json={"topic": "Atajo Python", "knowledge": "Usar ruff check antes de cada commit.", "category": "codigo"},
        )
        assert r_post.status_code == 200 and r_post.json()["category"] == "codigo"

        r_get = client.get("/v1/learning?q=ruff", headers=headers)
        assert r_get.status_code == 200 and r_get.json()["count"] >= 1

        # 3. Offscreen Desktop UI quick learning bar
        win = JarvisMainWindow(rt)
        try:
            win.learn_topic_in.setText("Foco visual")
            win.learn_text_in.setText("Mover cursor holográfico al botón antes de pulsar.")
            win._learn_from_ui()
            recalled = rt.learning.recall("cursor holográfico")
            assert recalled["count"] >= 1
        finally:
            win._voice_timer.stop()
            rt.event_bus.unsubscribe(win._voice_sub_id)
            if win.indicator is not None:
                win.indicator.close()
            win.agent_cursor.close()
            win.compact_orb.close()
            win.tray.hide()
    finally:
        rt.shutdown()
