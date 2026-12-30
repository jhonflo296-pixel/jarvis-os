from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

import jarvis.core.orchestrator as orch_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    DataSensitivity,
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolSpec,
    UserRequest,
    VerificationResult,
)
from jarvis.core.orchestrator import MissionOrchestrator
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, CancellationToken, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


class _TimedCloudProvider:
    name = "timed_cloud"
    kind = "cloud"
    supports_web_search = True

    def __init__(self, delay_s: float = 0.08) -> None:
        self.delay_s = delay_s
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        enable_web_search: bool = False,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        self.calls.append(
            {
                "prompt": prompt,
                "system": system,
                "json_schema": json_schema,
                "enable_web_search": enable_web_search,
            }
        )
        if json_schema is not None:
            return {
                "ok": True,
                "provider": self.name,
                "model": "mock-cloud",
                "json": {"goal": "chat", "steps": []},
                "text": '{"steps": []}',
            }
        return {
            "ok": True,
            "provider": self.name,
            "model": "mock-cloud",
            "text": "Respuesta directa y verificada de NOVA.",
        }


def test_pure_consultation_skips_planner_llm_and_blocking_web_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v100_consult"), offline=True)
    try:
        cloud = _TimedCloudProvider(delay_s=0.10)
        web_calls: list[str] = []

        def _fake_web(query: str, max_results: int = 5, timeout_s: float = 4.0) -> dict[str, Any]:  # noqa: ARG001
            time.sleep(0.08)
            web_calls.append(query)
            return {
                "ok": True,
                "query": query,
                "count": 1,
                "results": [{"title": "Ref", "url": "https://example.org", "snippet": "Dato verificado."}],
            }

        monkeypatch.setattr(orch_mod, "_web_search_fast_http", _fake_web)
        rt.router = ModelRouter({"timed_cloud": cloud}, priority=["timed_cloud"], offline_only=False)
        rt.orchestrator.router = rt.router
        rt.planner.router = rt.router

        consultation_prompts = [
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y tu control del escritorio?",
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y tu control del escritorio? No ejecutes acciones ni cambies nada.",
            "¿Qué capacidades y configuración tienes actualmente?",
            "¿Qué capacidades y configuración tienes actualmente para ver la pantalla, conversar por voz y controlar aplicaciones? ¿Qué falta o se puede mejorar para acercarte a un asistente como Skydive? Responde sin cambiar nada.",
            "Hola, ¿cómo estás?",
            "¿Cómo funcionas?",
            "¿Qué voz utilizas?",
        ]

        for prompt in consultation_prompts:
            cloud.calls.clear()
            web_calls.clear()
            t0 = time.perf_counter()
            task = rt.orchestrator.run_mission(
                UserRequest(
                    text=prompt,
                    source="cli",
                    mode=OperatingMode.OPERATOR,
                    sensitivity=DataSensitivity.WORKSPACE,
                )
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert task.status == TaskStatus.SUCCEEDED
            assert len(cloud.calls) == 1, f"Expected 1 LLM call for {prompt!r}, got {len(cloud.calls)}"
            assert cloud.calls[0]["json_schema"] is None
            assert cloud.calls[0]["enable_web_search"] is False
            assert len(web_calls) == 0, f"Unexpected web search for {prompt!r}"
            # Single 100ms simulated RTT instead of 2x LLM + 1x web (~280ms+)
            assert elapsed_ms < 220.0

        # Verify granular latency buckets are recorded
        timings = rt.metrics.snapshot().get("timings", {})
        assert "orchestrator.context" in timings
        assert "orchestrator.plan" in timings
        assert "orchestrator.conversation" in timings
        assert "orchestrator.mission" in timings
    finally:
        rt.shutdown()


def test_external_factual_query_still_verifies_online_with_single_llm_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert orch_mod._should_verify_question_online("¿Existe Gemini 4 Flash hoy?") is True
    assert orch_mod._should_verify_question_online("Qué es Google Flow Veo 3.1") is True
    assert orch_mod._should_verify_question_online("Investiga las últimas novedades de Python 3.13") is True
    assert orch_mod._should_verify_question_online("¿Cómo funciona el algoritmo Raft?") is True
    assert orch_mod._should_verify_question_online("Solo responde: ¿cuál es el precio actual de Bitcoin?") is True

    assert orch_mod._should_verify_question_online("Hola, ¿cómo estás?") is False
    assert orch_mod._should_verify_question_online("¿Cómo funcionas?") is False
    assert orch_mod._should_verify_question_online("¿Qué voz utilizas?") is False
    assert orch_mod._should_verify_question_online("¿Qué capacidades y configuración tienes actualmente?") is False
    assert (
        orch_mod._should_verify_question_online(
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y tu control del escritorio?"
        )
        is False
    )

    rt = build_runtime(_isolated_repo(tmp_path, "v100_factual"), offline=True)
    try:
        cloud = _TimedCloudProvider(delay_s=0.02)
        web_calls: list[str] = []

        monkeypatch.setattr(
            orch_mod,
            "_web_search_fast_http",
            lambda q, max_results=5, timeout_s=4.0: (
                web_calls.append(q)
                or {
                    "ok": True,
                    "query": q,
                    "count": 1,
                    "results": [{"title": "Official", "url": "https://example.org", "snippet": "Confirmado."}],
                }
            ),
        )
        rt.router = ModelRouter({"timed_cloud": cloud}, priority=["timed_cloud"], offline_only=False)
        rt.orchestrator.router = rt.router
        rt.planner.router = rt.router

        task = rt.orchestrator.run_mission(
            UserRequest(
                text="¿Existe la tecnología Quantum FooBar 2026?",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert len(web_calls) == 1
        # Planner LLM skipped (requires_tools=False); only 1 grounded conversational LLM call runs
        assert len(cloud.calls) == 1
        assert cloud.calls[0]["enable_web_search"] is True
        assert "EVIDENCIA WEB VERIFICADA EN TIEMPO REAL" in cloud.calls[0]["prompt"]
    finally:
        rt.shutdown()


def test_load_unfinished_tasks_filters_and_outperforms_load_tasks(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "perf_missions.db")
    try:
        # Insert 150 multi-KB succeeded missions + 3 unfinished missions
        for idx in range(150):
            t_ok = TaskState(
                task_id=f"task_done_{idx:03d}",
                correlation_id=f"c_done_{idx}",
                source="cli",
                scope="workspace",
                goal=f"Misión completada #{idx}",
                status=TaskStatus.SUCCEEDED,
                plan=Plan(
                    task_id=f"task_done_{idx:03d}",
                    goal=f"Misión completada #{idx}",
                    steps=[
                        PlanStep(
                            step_id=f"s{j}",
                            title=f"Paso {j}",
                            tool_name="web_search",
                            arguments={"query": "payload_" + ("a" * 300)},
                        )
                        for j in range(4)
                    ],
                ),
                completed_steps=["s0", "s1", "s2", "s3"],
                step_results={f"s{j}": {"ok": True, "output": {"blob": "b" * 800}} for j in range(4)},
                response_text="ok " * 150,
            )
            store.save_task(t_ok)

        expected_ids = {"task_unfin_0", "task_unfin_1", "task_unfin_2"}
        for idx in range(3):
            st = TaskStatus.AWAITING_APPROVAL if idx == 2 else TaskStatus.INTERRUPTED
            store.save_task(
                TaskState(
                    task_id=f"task_unfin_{idx}",
                    correlation_id=f"c_u_{idx}",
                    source="cli",
                    scope="workspace",
                    goal=f"Pendiente #{idx}",
                    status=st,
                    plan=Plan(
                        task_id=f"task_unfin_{idx}",
                        goal=f"Pendiente #{idx}",
                        steps=[PlanStep(step_id="s1", title="Paso pendiente")],
                    ),
                )
            )

        unfinished = store.load_unfinished_tasks(limit=10)
        assert {t.task_id for t in unfinished} == expected_ids
        assert all(t.status in (TaskStatus.INTERRUPTED, TaskStatus.AWAITING_APPROVAL) for t in unfinished)

        # Warm up SQLite page cache, then benchmark both paths cleanly
        _ = store.load_tasks(limit=40)
        _ = store.load_unfinished_tasks(limit=10)

        t0 = time.perf_counter()
        for _ in range(25):
            store.load_tasks(limit=40)
        load_all_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        for _ in range(25):
            store.load_unfinished_tasks(limit=10)
        load_unfin_ms = (time.perf_counter() - t1) * 1000.0

        assert load_unfin_ms < load_all_ms
    finally:
        store.close()


def test_conversational_context_skips_heavy_skills_and_caches_visual_session_by_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v100_ctx_cache"), offline=True)
    try:
        # Prepare paused visual session + unfinished mission + dialogue turn
        rt.store.append_conversation_turn(role="user", speaker="Tú", content="Antes hablamos de latencia", channel="cli")
        rt.store.save_task(
            TaskState(
                task_id="task_pending_ctx",
                correlation_id="c_p",
                source="cli",
                scope="workspace",
                goal="Trámite pausado",
                status=TaskStatus.INTERRUPTED,
            )
        )
        vs_dir = rt.orchestrator._resolve_visual_sessions_dirs()[0]
        vs_dir.mkdir(parents=True, exist_ok=True)
        latest_file = vs_dir / "latest_session.json"
        latest_file.write_text(
            json.dumps(
                {
                    "session_id": "vs_cache_1",
                    "goal": "Completar formulario web",
                    "status": "awaiting_user_input",
                    "steps_completed": 2,
                    "can_resume": True,
                }
            ),
            encoding="utf-8",
        )

        skills_calls = {"n": 0}
        orig_skills = rt.hermes.progressive_disclosure_index

        def _spy_skills(*args: Any, **kwargs: Any) -> Any:
            skills_calls["n"] += 1
            return orig_skills(*args, **kwargs)

        monkeypatch.setattr(rt.hermes, "progressive_disclosure_index", _spy_skills)

        # Pure conversational prompt skips heavy hermes_skills_index while keeping essential context
        req = UserRequest(text="Hola, ¿cómo estás?")
        cur_task = TaskState(correlation_id=req.correlation_id, source="cli", scope="workspace", goal=req.text)
        _intent, ctx = rt.orchestrator._collect_planning_context(req, cur_task)
        assert skills_calls["n"] == 0
        assert ctx["hermes_skills_index"] == []
        assert "latencia" in ctx["recent_conversation"]
        assert any(m["task_id"] == "task_pending_ctx" for m in ctx["unfinished_missions"])
        assert ctx["paused_visual_session"] is not None
        assert ctx["paused_visual_session"]["session_id"] == "vs_cache_1"

        # Count json.loads calls across repeated _collect_paused_visual_session_summary calls
        loads_count = {"n": 0}
        orig_loads = json.loads

        def _spy_loads(*args: Any, **kwargs: Any) -> Any:
            loads_count["n"] += 1
            return orig_loads(*args, **kwargs)

        monkeypatch.setattr(orch_mod.json, "loads", _spy_loads)

        # Already cached from _collect_planning_context -> 0 JSON parses
        s1 = rt.orchestrator._collect_paused_visual_session_summary()
        s2 = rt.orchestrator._collect_paused_visual_session_summary()
        assert s1 is not None and s2 is not None
        assert loads_count["n"] == 0

        # Mutate file (size + mtime change) -> cache invalidates cleanly and reflects updated goal
        latest_file.write_text(
            json.dumps(
                {
                    "session_id": "vs_cache_2",
                    "goal": "Nuevo objetivo actualizado en disco",
                    "status": "paused",
                    "steps_completed": 4,
                    "can_resume": True,
                }
            ),
            encoding="utf-8",
        )
        s3 = rt.orchestrator._collect_paused_visual_session_summary()
        assert s3 is not None
        assert s3["session_id"] == "vs_cache_2"
        assert s3["steps_completed"] == 4
        assert loads_count["n"] >= 1
    finally:
        rt.shutdown()


def test_stop_approvals_checkpoints_and_research_handoff_preserved(tmp_path: Path) -> None:
    sb = PathSandbox(allowed_roots=[tmp_path])
    approvals = ApprovalManager(ttl_seconds=60)
    policy = DeterministicPolicyEngine(sandbox=sb, approvals=approvals)
    registry = InMemoryToolRegistry()
    locks = ResourceLockManager()
    audit = AuditLog()
    bus = BoundedEventBus()
    metrics = MetricsRegistry()
    executor = SafeToolExecutor(
        registry=registry,
        policy=policy,
        locks=locks,
        audit=audit,
        event_bus=bus,
        metrics=metrics,
    )
    store = SQLiteMemoryStore(tmp_path / "guard.db")
    persisted: list[tuple[str, list[str]]] = []

    def _persist(t: TaskState) -> None:
        persisted.append((t.status.value, list(t.completed_steps)))
        store.save_task(t)

    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, registry)
    orch = MissionOrchestrator(
        session=SessionState(mode=OperatingMode.OPERATOR),
        router=router,
        planner=planner,
        executor=executor,
        event_bus=bus,
        store=store,
        task_persister=_persist,
    )
    try:
        # 1) STOP ("detente") cancels running task immediately
        t_run = TaskState(
            correlation_id="c_stop",
            source="cli",
            scope="workspace",
            goal="tarea larga",
            status=TaskStatus.RUNNING,
        )
        orch.session.tasks[t_run.task_id] = t_run
        orch._tokens[t_run.task_id] = CancellationToken()
        t_stop = orch.run_mission(UserRequest(text="detente"))
        assert t_stop.status == TaskStatus.CANCELLED
        assert orch.session.tasks[t_run.task_id].status == TaskStatus.CANCELLED

        # 2) Approvals remain enforced for R2 delete_file
        target = tmp_path / "protected.txt"
        target.write_text("keep", encoding="utf-8")
        registry.register(
            ToolSpec(name="delete_file", description="delete", risk_level=RiskLevel.R2),
            lambda a: (Path(a["path"]).unlink() or {"deleted": a["path"]}),
            lambda a, _o: VerificationResult(verified=not Path(a["path"]).exists(), strategy="absent"),
        )
        t_del = orch.run_mission(UserRequest(text=f"elimina '{target}'"))
        assert t_del.status == TaskStatus.AWAITING_APPROVAL
        assert target.exists()
        grant = approvals.decide(t_del.pending_approval.approval_id, approve=True)  # type: ignore[union-attr]
        assert grant is not None
        t_del_done = orch.resume_with_approval(t_del.task_id, grant.approval_id)
        assert t_del_done is not None and t_del_done.status == TaskStatus.SUCCEEDED
        assert not target.exists()

        # 3) Wave checkpoints & research_context DAG handoff remain intact
        seen_ctx: list[str] = []
        registry.register(
            ToolSpec(name="research_and_prepare_solution", description="research", risk_level=RiskLevel.R0),
            lambda _a: {
                "ok": True,
                "summary_es": "Investigado",
                "action_steps": ["Paso 1"],
                "sources": [],
                "research_context": "CTX_HANDOFF_V100",
            },
        )
        registry.register(
            ToolSpec(name="operate_screen_and_web", description="visual", risk_level=RiskLevel.R1),
            lambda a: (seen_ctx.append(str(a.get("research_context") or "")) or {"ok": True, "steps_completed": 1}),
        )
        persisted.clear()
        dag_task = TaskState(
            task_id="task_dag_v100",
            correlation_id="c_dag",
            source="cli",
            scope="workspace",
            goal="investiga y opera",
            plan=Plan(
                task_id="task_dag_v100",
                goal="investiga y opera",
                steps=[
                    PlanStep(step_id="s1", title="Investigar", tool_name="research_and_prepare_solution"),
                    PlanStep(
                        step_id="s2",
                        title="Operar",
                        tool_name="operate_screen_and_web",
                        arguments={"goal": "hacer"},
                        depends_on=["s1"],
                    ),
                ],
            ),
        )
        dag_done = orch.run_mission(UserRequest(text="investiga y opera"), existing_task=dag_task)
        assert dag_done.status == TaskStatus.SUCCEEDED
        assert seen_ctx == ["CTX_HANDOFF_V100"]
        assert any(st == "running" and comp == ["s1"] for st, comp in persisted)
    finally:
        orch.shutdown()
        store.close()
