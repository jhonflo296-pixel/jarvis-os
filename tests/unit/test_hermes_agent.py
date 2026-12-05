from __future__ import annotations

import os
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis.agents.hermes import HermesCoreEngine
from jarvis.agents.supervisor import SupervisorAgent
from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, Plan, PlanStep, TaskState, TaskStatus, UserRequest
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


def _make_hermes_engine(tmp_path: Path) -> tuple[SQLiteMemoryStore, HermesCoreEngine]:
    store = SQLiteMemoryStore(tmp_path / "jarvis.db")
    sandbox = PathSandbox(allowed_roots=[tmp_path], excluded_roots=[])
    ingestion = RagIngestionPipeline(store, sandbox)
    retriever = HybridRagRetriever(store)
    bus = BoundedEventBus()
    reg = InMemoryToolRegistry()
    exe = SafeToolExecutor(
        registry=reg,
        policy=DeterministicPolicyEngine(sandbox=sandbox, approvals=ApprovalManager()),
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=bus,
        metrics=MetricsRegistry(),
    )
    sup = SupervisorAgent(executor=exe, locks=ResourceLockManager(), event_bus=bus)
    eng = HermesCoreEngine(
        store=store,
        ingestion=ingestion,
        retriever=retriever,
        supervisor=sup,
        profile_path=tmp_path / "user_profile.json",
        skills_dir=tmp_path / "skills",
    )
    return store, eng


def test_hermes_skills_create_patch_progressive_disclosure_view_delete(tmp_path: Path) -> None:
    store, eng = _make_hermes_engine(tmp_path)
    try:
        c = eng.manage_skill(
            "create",
            name="Analisis BTC Diario",
            description="Revisar EMA 21 y RSI 14 antes de operar",
            instructions="1. Consultar velas 1d.\n2. API_TOKEN=sk-secret999999999 no debe filtrarse.",
            category="trading",
            triggers=["btc", "analisis diario"],
        )
        assert c["ok"] is True and c["version"] == 1 and c["rag_status"] == "indexed"
        md_content = Path(c["path"]).read_text(encoding="utf-8")
        assert "sk-secret" not in md_content

        # Progressive Disclosure loads only lightweight summaries
        idx = eng.progressive_disclosure_index(limit=10)
        assert len(idx) == 1 and "analisis-btc-diario" in idx[0]
        assert "API_TOKEN" not in idx[0]

        # On-demand view increments usage_count
        viewed = eng.view_skill("analisis-btc-diario")
        assert viewed["ok"] is True and viewed["usage_count"] == 1
        assert "Consultar velas 1d" in viewed["instructions"]

        # Self-patching bumps version and appends refinement section without duplicating
        patched = eng.manage_skill(
            "patch",
            name="analisis-btc-diario",
            instructions="3. Verificar Stop Loss ATR >= 1.5x.",
        )
        assert patched["ok"] is True and patched["version"] == 2
        viewed2 = eng.view_skill("analisis-btc-diario")
        assert viewed2["version"] == 2 and "Refinamiento v2" in viewed2["instructions"]
        assert viewed2["usage_count"] == 2

        d = eng.manage_skill("delete", name="analisis-btc-diario")
        assert d["ok"] is True and d["deleted"] is True
        assert eng.list_skills() == []
    finally:
        store.close()


def test_hermes_user_profile_session_search_and_auto_crystallization(tmp_path: Path) -> None:
    store, eng = _make_hermes_engine(tmp_path)
    try:
        u1 = eng.profile.update_trait("trading_style", "riesgo_max", "1.5% por operación")
        assert u1["ok"] is True
        u2 = eng.profile.update_trait("trading_style", "riesgo_max", "1.0% conservador")
        assert len(u2["contradictions"]) == 1

        summary = eng.profile.compact_summary()
        assert any("1.0% conservador" in item for item in summary)

        # Two succeeded multi-step missions crystallize and self-patch a SKILL.md
        t1 = TaskState(
            task_id="task_h1",
            correlation_id="c1",
            source="cli",
            scope="workspace",
            goal="Analizar NVDA y simular futuro",
            status=TaskStatus.SUCCEEDED,
            plan=Plan(
                task_id="task_h1",
                goal="Analizar NVDA y simular futuro",
                steps=[
                    PlanStep(step_id="s1", title="Indicadores NVDA", tool_name="analyze_market_ticker"),
                    PlanStep(step_id="s2", title="Monte Carlo NVDA", tool_name="simulate_future_scenarios"),
                ],
            ),
            completed_steps=["s1", "s2"],
            response_text="Escenarios NVDA generados con probabilidad 62%.",
        )
        store.save_task(t1)
        sk1 = eng.review_and_crystallize_mission(t1)
        assert sk1 is not None and sk1["action"] == "create" and sk1["version"] == 1

        t2 = TaskState(
            task_id="task_h2",
            correlation_id="c2",
            source="cli",
            scope="workspace",
            goal="Analizar BTC y simular futuro con riesgo ajustado",
            status=TaskStatus.SUCCEEDED,
            plan=Plan(
                task_id="task_h2",
                goal="Analizar BTC y simular futuro con riesgo ajustado",
                steps=[
                    PlanStep(step_id="s1", title="Indicadores BTC", tool_name="analyze_market_ticker"),
                    PlanStep(step_id="s2", title="Monte Carlo BTC", tool_name="simulate_future_scenarios"),
                ],
            ),
            completed_steps=["s1", "s2"],
            response_text="Escenarios BTC generados.",
        )
        store.save_task(t2)
        sk2 = eng.review_and_crystallize_mission(t2)
        assert sk2 is not None and sk2["action"] == "patch" and sk2["version"] == 2

        sess = eng.search_sessions("NVDA")
        assert sess["ok"] is True and len(sess["missions"]) >= 1
        assert len(sess["skills"]) >= 1
    finally:
        store.close()


def test_hermes_runtime_delegation_api_and_offline_missions(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_hermes_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=True)
    try:
        # 1. Bounded delegation: allowed vs forbidden privilege escalation
        ok_del, _, _ = rt.executor.execute_step(
            task_id="t_del_ok",
            step_id="s1",
            correlation_id="c_h",
            tool_name="delegate_subagent_task",
            arguments={"role": "memory", "tool_name": "session_search", "arguments": {"query": "test"}},
            mode=OperatingMode.OPERATOR,
        )
        assert ok_del.ok and ok_del.output["ok"] is True

        blocked_del, _, _ = rt.executor.execute_step(
            task_id="t_del_bad",
            step_id="s1",
            correlation_id="c_h",
            tool_name="delegate_subagent_task",
            arguments={"role": "coding", "tool_name": "terminate_process", "arguments": {"pid": 1}},
            mode=OperatingMode.OPERATOR,
        )
        assert blocked_del.output["ok"] is False and "no tiene autorizada" in blocked_del.output["error"]

        # 2. Loopback API /v1/hermes/*
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}
        r_sk = client.post(
            "/v1/hermes/skills",
            headers=headers,
            json={
                "action": "create",
                "name": "revision-matutina",
                "description": "Chequeo de hardware y mercado al iniciar el día",
                "instructions": "1. Ejecutar get_hardware_telemetry.\n2. Ejecutar scan_market_opportunities.",
                "category": "rutina",
            },
        )
        assert r_sk.status_code == 200 and r_sk.json()["name"] == "revision-matutina"
        assert client.get("/v1/hermes/skills", headers=headers).json()["skills"][0]["name"] == "revision-matutina"

        r_pr = client.post(
            "/v1/hermes/profile",
            headers=headers,
            json={"action": "update", "section": "preferences", "key": "saludo", "value": "natural según hora"},
        )
        assert r_pr.status_code == 200 and client.get("/v1/hermes/profile", headers=headers).json()["preferences"]["saludo"] == "natural según hora"

        # 3. Offline planner routes + orchestrator summaries
        t_create = rt.orchestrator.run_mission(
            UserRequest(text="Crea una skill de análisis BTC: revisar EMA 21 y RSI 14")
        )
        assert t_create.status == TaskStatus.SUCCEEDED and "Skill Hermes" in t_create.response_text

        t_list = rt.orchestrator.run_mission(UserRequest(text="Lista mis habilidades aprendidas"))
        assert t_list.status == TaskStatus.SUCCEEDED and "Skills Hermes" in t_list.response_text

        t_sess = rt.orchestrator.run_mission(UserRequest(text="¿Qué hicimos en sesiones pasadas sobre BTC?"))
        assert t_sess.status == TaskStatus.SUCCEEDED and "Búsqueda cross-session" in t_sess.response_text
        assert client.get("/v1/hermes/sessions?q=BTC", headers=headers).status_code == 200
    finally:
        rt.shutdown()
