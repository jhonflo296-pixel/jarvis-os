from __future__ import annotations

import inspect
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from jarvis.core.contracts import (
    DataSensitivity,
    MemoryRecord,
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolSpec,
    UserRequest,
    VerificationResult,
    utc_now,
)
from jarvis.core.orchestrator import MissionOrchestrator
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter, is_transient_provider_error
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.batch import register_batch_tools
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.graph_lifecycle import MemoryLifecycleEngine
from jarvis.memory.indexing import build_safe_fts5_query, sanitize_fts5_token
from jarvis.memory.ingestion import RagIngestionPipeline, segment_text_with_offsets
from jarvis.memory.learning import ContinuousLearningEngine, infer_learning_category
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import GeminiProvider, LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.security.secrets import DPAPISecretStore
from jarvis.tools.registry import InMemoryToolRegistry

# ---------------------------------------------------------------------------
# 1. Planner modularization, priority order & Spanish collision fixes
# ---------------------------------------------------------------------------


def test_planner_single_clause_is_modularized_into_domain_helpers() -> None:
    lines, _ = inspect.getsourcelines(LocalHeuristicPlannerProvider._plan_single_clause)
    assert len(lines) <= 40, f"_plan_single_clause should stay concise, got {len(lines)} lines"

    expected_helpers = (
        "_plan_social_and_active_tab",
        "_plan_hermes_and_subagents",
        "_plan_cognitive_and_self_improvement",
        "_plan_evolution_and_learning",
        "_plan_video_meetings",
        "_plan_google_flow_anime",
        "_plan_vision_files_and_documents",
        "_plan_system_and_laptop_control",
        "_plan_trading_and_finance",
        "_plan_browser_and_apps",
        "_plan_search_rag_and_metacognition",
    )
    for name in expected_helpers:
        assert callable(getattr(LocalHeuristicPlannerProvider, name, None)), f"Missing helper {name}"


@pytest.mark.parametrize(
    ("goal", "expected_tool", "expected_arg_subset"),
    [
        # Fixed collision: 'colosal' must NOT match 'sal ' and hang up the call
        ("Silencia la llamada porque hay ruido colosal", "control_video_meeting", {"action": "toggle_mic"}),
        ("Sal de la llamada ahora", "control_video_meeting", {"action": "leave"}),
        # Fixed collision: 'qué tengo en la pantalla' reaches get_digital_context instead of being shadowed
        ("¿Qué tengo en la pantalla?", "get_digital_context", {"refresh_vision": True}),
        ("¿Qué ves en mi pantalla?", "analyze_screen_and_uia", {"with_ocr": True}),
        # Fixed collision: 'aprende de la reunión' reaches meeting participants instead of learn_knowledge
        ("Aprende de la reunión y saluda", "interact_with_meeting_participants", {"learn_participants": True}),
        # Fixed collision: non-financial 'toma una decisión' (with or without accent) -> metacognition
        ("Toma una decisión sobre arquitectura de microservicios", "reflective_meta_evaluate_and_decide", {}),
        ("Toma una decision sobre arquitectura de microservicios", "reflective_meta_evaluate_and_decide", {}),
        ("Toma una decisión sobre invertir en NVDA", "evaluate_investment_decision", {"symbol": "NVDA"}),
        # Fixed collision: financial VAN/TIR works while Spanish verb 'van' does not hijack
        ("Calcula el VAN y TIR del proyecto", "evaluate_financial_scenario", {}),
        ("Evalúa el van de esta inversión", "evaluate_financial_scenario", {}),
        # Fixed collision: app word boundaries prevent 'Ledger'->'edge', 'OpenCode'->'code', 'Cometa'->'comet'
        ("Abre Ledger", "open_or_focus_app", {"app_name": "Ledger"}),
        ("Abre OpenCode", "open_or_focus_app", {"app_name": "OpenCode"}),
        ("Abre Cometa", "open_or_focus_app", {"app_name": "Cometa"}),
        ("Abre Calculadora", "open_application", {"app": "calc"}),
        ("Abre Microsoft Edge", "open_application", {"app": "edge"}),
        ("Abre VS Code", "open_application", {"app": "code"}),
        # Accent & punctuation resilience across domains
        ("¿En qué pestana estoy ahora?", "get_instant_active_tab", {}),
        ("Escríbele a Ana en WhatsApp diciendo llegué bien", "send_social_message", {"platform": "whatsapp", "send": False}),
        ("Mándale a Luis en Telegram diciendo listo", "send_social_message", {"platform": "telegram", "send": True}),
        ("Cierra, por favor, Spotify en segundo plano", "manage_background_apps", {"action": "close_app", "target": "Spotify"}),
        ("Apaga la camara ahora", "control_video_meeting", {"action": "toggle_cam"}),
        ("Siguiente pestana por favor", "control_chrome_tabs", {"action": "next"}),
        ("¿Qué necesitas aprender hoy?", "adapt_from_feedback_and_rl", {"action": "detect_knowledge_gaps"}),
        ("Consulta el espacio libre en disco", "get_hardware_telemetry", {}),
    ],
)
def test_planner_spanish_collisions_accents_and_punctuation(
    goal: str,
    expected_tool: str,
    expected_arg_subset: dict[str, Any],
) -> None:
    planner = LocalHeuristicPlannerProvider()
    steps = planner._plan_single_clause(goal, step_prefix="p")
    assert len(steps) >= 1
    assert steps[0]["step_id"] == "p1"
    assert steps[0]["tool_name"] == expected_tool
    for k, v in expected_arg_subset.items():
        assert steps[0]["arguments"].get(k) == v


def test_planner_avoids_false_positives_on_conversational_spanish_and_splits_abreme() -> None:
    planner = LocalHeuristicPlannerProvider()
    # Conversational Spanish with 'van' (verb ir) or 'espacio exterior' must not force tools
    assert planner._plan_single_clause("¿Cómo van las cosas hoy?") == []
    assert planner._plan_single_clause("¿Qué es el espacio exterior?") == []

    # Compound connector with 'ábreme' merges Chrome profile + target URL cleanly
    steps, ok = planner._plan_clauses("Abre Chrome en mi perfil chanchito y ábreme Facebook")
    assert ok is True and len(steps) == 1
    assert steps[0]["tool_name"] == "open_browser_url"
    assert steps[0]["arguments"] == {"url": "https://www.facebook.com", "profile_hint": "chanchito"}

    # Non-split prefix handles leading Spanish punctuation / polite prefix
    clauses = planner._split_compound_clauses("Por favor, aprende esto: Si pasa A y luego B entonces haz C")
    assert len(clauses) == 1


def test_cognitive_planner_classify_intent_avoids_substring_false_positives() -> None:
    reg = InMemoryToolRegistry()
    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    cp = CognitivePlanner(router, reg)

    # 'avanza' contains 'van', 'foro' contains 'oro', 'compartir' contains 'tir', 'parámetro' contains 'ram'
    assert cp.classify_intent("¿Cómo avanza la ciencia en el foro?").requires_tools is False
    assert cp.classify_intent("¿Cómo compartir ideas sobre un parámetro?").requires_tools is False
    assert cp.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False

    # Genuine tool intents and accentless PRIVATE sensitivity still classify accurately
    assert cp.classify_intent("Calcula el VAN del proyecto").requires_tools is True
    assert cp.classify_intent("Evalúa mi laptop y ve el consumo").requires_tools is True
    priv = cp.classify_intent("Guarda esta contrasena privada")
    assert priv.sensitivity == DataSensitivity.PRIVATE


# ---------------------------------------------------------------------------
# 2. Router resilience (429/503/high demand), bounded backoff & telemetry
# ---------------------------------------------------------------------------


def test_router_transient_backoff_fast_fail_permanent_and_telemetry() -> None:
    assert is_transient_provider_error({"status_code": 429, "error": "Too Many Requests"}) is True
    assert is_transient_provider_error({"status_code": 503, "error": "Service Unavailable"}) is True
    assert is_transient_provider_error({"error": "Model experiencing high demand"}) is True
    assert is_transient_provider_error({"status_code": 401, "error": "HTTP 401: Invalid API key"}) is False
    assert is_transient_provider_error({"status_code": 400, "error": "Bad Request"}) is False

    class _TransientThenOkProvider:
        name = "gemini"
        kind = "cloud"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def generate(self, prompt: str, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                return {"ok": False, "status_code": 429, "error": "HTTP 429: RESOURCE_EXHAUSTED", "retry_after_s": 5.0}
            if self.calls == 2:
                return {"ok": False, "status_code": 503, "error": "HTTP 503: high demand"}
            return {"ok": True, "provider": self.name, "text": f"ok:{prompt}"}

    sleeps: list[float] = []
    metrics = MetricsRegistry()
    prov = _TransientThenOkProvider()
    router = ModelRouter(
        {"gemini": prov, "local_offline": LocalHeuristicPlannerProvider()},
        priority=["gemini", "local_offline"],
        failure_threshold=4,
        base_backoff_s=0.05,
        max_backoff_s=0.4,
        metrics=metrics,
        sleep_fn=sleeps.append,
    )

    res = router.route_and_generate("hola", max_retries_per_provider=3)
    assert res["ok"] is True
    assert res["provider"] == "gemini"
    assert prov.calls == 3
    assert len(sleeps) == 2
    # Backoff must be strictly bounded by max_backoff_s even when retry_after_s=5.0
    assert all(0.0 < s <= 0.4 for s in sleeps)
    assert sleeps[0] == 0.4  # respected retry_after_s clamped to max_backoff_s

    telem = router.telemetry_snapshot()
    assert telem["gemini"]["calls"] == 3
    assert telem["gemini"]["successes"] == 1
    assert telem["gemini"]["failures"] == 2
    assert telem["gemini"]["transient_failures"] == 2
    assert telem["gemini"]["retries"] == 2
    assert telem["gemini"]["state"] == "closed"
    snap = metrics.snapshot()
    assert "router.gemini" in snap["timings"]  # type: ignore[operator]
    assert snap["counters"]["router.gemini.transient_error"] == 2  # type: ignore[index]


def test_router_fails_fast_on_permanent_error_and_catches_provider_exceptions() -> None:
    class _PermanentAuthFail:
        name = "bad_auth"
        kind = "cloud"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            return {"ok": False, "status_code": 401, "error": "HTTP 401: Unauthorized"}

    class _RaisingProvider:
        name = "exploding"
        kind = "cloud"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            raise TimeoutError("socket timed out")

    auth_p = _PermanentAuthFail()
    boom_p = _RaisingProvider()
    sleeps: list[float] = []
    router = ModelRouter(
        {"bad_auth": auth_p, "exploding": boom_p, "local_offline": LocalHeuristicPlannerProvider()},
        priority=["bad_auth", "exploding", "local_offline"],
        failure_threshold=5,
        sleep_fn=sleeps.append,
    )

    out = router.route_and_generate("hola mundo", max_retries_per_provider=3)
    assert out["ok"] is True
    assert out["provider"] == "local_offline"
    # Permanent 401 MUST NOT be retried on bad_auth
    assert auth_p.calls == 1
    # TimeoutError is transient so exploding retries up to 3 times before falling back
    assert boom_p.calls == 3
    assert len(sleeps) == 2


def test_gemini_provider_parses_retry_after_and_json_error_safely(tmp_path: Path) -> None:
    secrets = DPAPISecretStore(tmp_path / "sec.dpapi")
    secrets.set_secret("GEMINI_API_KEY", "fake-test-key")
    prov = GeminiProvider(secrets=secrets, model="gemini-3.1-flash-lite")

    class _Resp503:
        status_code = 503
        headers = {"Retry-After": "1.25"}

        def json(self) -> dict[str, Any]:
            return {"error": {"status": "UNAVAILABLE", "message": "Model is under high demand"}}

    class _Client:
        def post(self, *_a: Any, **_kw: Any) -> _Resp503:
            return _Resp503()

    prov._http_client = _Client()  # type: ignore[assignment]
    res = prov.generate("hola")
    assert res["ok"] is False
    assert res["status_code"] == 503
    assert "high demand" in res["error"].lower()
    assert res["retry_after_s"] == 1.25
    assert is_transient_provider_error(res) is True


# ---------------------------------------------------------------------------
# 3. Orchestrator modularization, retry backoff, token cleanup & telemetry
# ---------------------------------------------------------------------------


def test_orchestrator_modular_helpers_retry_telemetry_and_token_cleanup(tmp_path: Path) -> None:
    lines, _ = inspect.getsourcelines(MissionOrchestrator.run_mission)
    assert len(lines) <= 95, f"run_mission should stay modular, got {len(lines)} lines"

    sb = PathSandbox(allowed_roots=[tmp_path])
    reg = InMemoryToolRegistry()
    metrics = MetricsRegistry()
    bus = BoundedEventBus()
    exe = SafeToolExecutor(
        registry=reg,
        policy=DeterministicPolicyEngine(sandbox=sb, approvals=ApprovalManager()),
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=bus,
        metrics=metrics,
    )

    attempts = {"count": 0}

    def flaky_twice(_args: dict[str, Any]) -> dict[str, Any]:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise RuntimeError("transient glitch")
        return {"ok": True, "attempt": attempts["count"]}

    reg.register(
        ToolSpec(name="flaky_twice", description="fails twice then succeeds", risk_level=RiskLevel.R0),
        flaky_twice,
        lambda _a, o: VerificationResult(verified=bool(o and o.get("ok")), strategy="check"),
    )

    class _MockAdaptive:
        def __init__(self) -> None:
            self.rewards: list[tuple[str, str, float]] = []

        def record_reward(self, *, domain: str, strategy: str, reward: float) -> None:
            self.rewards.append((domain, strategy, reward))

        def record_error_lesson(self, **_kw: Any) -> None:
            pass

    adaptive = _MockAdaptive()
    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    orch = MissionOrchestrator(
        session=SessionState(mode=OperatingMode.OPERATOR),
        router=router,
        planner=CognitivePlanner(router, reg),
        executor=exe,
        event_bus=bus,
        adaptive_learner=adaptive,
    )
    try:
        task = TaskState(
            correlation_id="c_v80",
            source="cli",
            scope="workspace",
            goal="probar reintentos",
            plan=Plan(
                task_id="t_v80",
                goal="probar reintentos",
                max_retries=2,
                steps=[PlanStep(step_id="s1", title="flaky", tool_name="flaky_twice")],
            ),
        )
        done = orch.run_mission(UserRequest(text="probar reintentos"), existing_task=task)
        orch.flush_background(timeout=3.0)
        assert done.status == TaskStatus.SUCCEEDED
        assert attempts["count"] == 3
        # Terminal task cancellation token must be cleaned up (no memory leak)
        assert done.task_id not in orch._tokens
        # Adaptive learner hook ran even when learning/hermes/self_improver were None
        assert len(adaptive.rewards) == 1 and adaptive.rewards[0][2] > 0
        # Latency telemetry recorded
        lsnap = orch.latency_snapshot()
        assert lsnap["count"] >= 1
        msnap = metrics.snapshot()
        assert "orchestrator.mission" in msnap["timings"]  # type: ignore[operator]
        assert "orchestrator.plan" in msnap["timings"]  # type: ignore[operator]
    finally:
        orch.shutdown()


# ---------------------------------------------------------------------------
# 4. Memory, RAG, FTS5 sanitization, consistency & execution robustness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adversarial_query",
    [
        '"unclosed quote',
        '"""',
        "***",
        "atlas* wal*",
        "(((unbalanced",
        "nonexistent_col:atlas AND other:wal",
        "--neg -minus +plus ^caret",
        "AND OR NOT NEAR/3",
        '*** () : -- "" ^+ [] {} ;',
        "atlas\x00wal",
        "100% _wildcard_ (sqlite:wal) -drop",
        '"Proyecto Atlas": (migración*) -error OR "SQLite-WAL"',
    ],
)
def test_fts5_sanitization_never_raises_operational_error(tmp_path: Path, adversarial_query: str) -> None:
    safe_q = build_safe_fts5_query(adversarial_query)
    # Every emitted token must be strictly double-quoted alphanumeric/underscore
    if safe_q:
        for part in safe_q.split(" OR "):
            assert part.startswith('"') and part.endswith('"')
            inner = part[1:-1]
            assert inner == sanitize_fts5_token(inner)

    ws = tmp_path / "ws"
    ws.mkdir()
    store = SQLiteMemoryStore(tmp_path / "fts_safe.db")
    try:
        ing = RagIngestionPipeline(store, PathSandbox(allowed_roots=[ws]))
        ret = HybridRagRetriever(store)
        doc = ws / "atlas.md"
        doc.write_text(
            "El Proyecto Atlas completó la migración SQLite WAL con 100% de verificación y latencia reducida.",
            encoding="utf-8",
        )
        assert ing.ingest_file(doc)["ok"] is True
        store.append_conversation_turn(
            role="user",
            speaker="Tú",
            content="El Proyecto Atlas usa SQLite WAL con 100% de verificación.",
            channel="cli",
        )

        # Neither RAG search nor conversation FTS5 search may raise sqlite3.OperationalError
        rag_res = ret.search(adversarial_query, top_k=3)
        assert isinstance(rag_res, dict) and "hits" in rag_res
        conv_res = store.search_conversation_turns(adversarial_query, limit=5)
        assert isinstance(conv_res, list)
        mem_res = store.query_memory(adversarial_query, limit=5)
        assert isinstance(mem_res, list)
    finally:
        store.close()


def test_fts5_noisy_query_still_finds_relevant_document(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SQLiteMemoryStore(tmp_path / "fts_hit.db")
    try:
        ing = RagIngestionPipeline(store, PathSandbox(allowed_roots=[ws]))
        ret = HybridRagRetriever(store)
        doc = ws / "atlas.md"
        doc.write_text("El Proyecto Atlas completó la migración SQLite WAL con latencia reducida.", encoding="utf-8")
        assert ing.ingest_file(doc)["ok"] is True

        res = ret.search('"Proyecto Atlas": (migración*) -ruido AND "SQLite-WAL"', top_k=3)
        assert res["insufficient_evidence"] is False
        assert len(res["hits"]) == 1
        assert res["hits"][0]["path"] == str(doc.resolve())
    finally:
        store.close()


def test_store_deduplicates_layer_key_respects_utc_expiry_and_wal_backup(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "consistency.db")
    try:
        store.put_memory(MemoryRecord(layer="semantic", key="idioma", content="es"))
        c1 = store.put_memory(MemoryRecord(layer="semantic", key="idioma", content="es-PE"))
        assert len(c1) == 1 and "es" in c1[0]
        latest = MemoryRecord(layer="semantic", key="idioma", content="es-LATAM")
        c2 = store.put_memory(latest)
        assert len(c2) == 1 and "es-PE" in c2[0]

        # Exactly 1 row must exist for (semantic, idioma) — zero stale duplicates
        rows = store.conn.execute("SELECT record_id, content FROM memories WHERE layer='semantic' AND key='idioma'").fetchall()
        assert len(rows) == 1
        assert rows[0]["content"] == "es-LATAM"
        assert rows[0]["record_id"] == latest.record_id

        # Expired UTC record must be invisible to query_memory immediately
        past = utc_now() - timedelta(minutes=5)
        store.put_memory(MemoryRecord(layer="semantic", key="temporal", content="expirado", expires_at=past))
        assert all(m.key != "temporal" for m in store.query_memory("expirado"))

        # WAL-safe sqlite3 backup must contain latest committed rows
        bkp = store.create_backup(tmp_path / "bkp")
        check_conn = sqlite3.connect(str(bkp))
        try:
            val = check_conn.execute("SELECT content FROM memories WHERE key='idioma'").fetchone()
            assert val is not None and val[0] == "es-LATAM"
        finally:
            check_conn.close()

        assert store.delete_memory(latest.record_id) is True
    finally:
        store.close()


def test_rag_cache_invalidates_on_same_length_document_update_and_graph_query_returns_rag_hits(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SQLiteMemoryStore(tmp_path / "rag_cache.db")
    try:
        ing = RagIngestionPipeline(store, PathSandbox(allowed_roots=[ws]))
        ret = HybridRagRetriever(store)
        f = ws / "nota.md"
        txt_v1 = "AAAA_ALPHA_TOKEN_1111"
        txt_v2 = "BBBB_OMEGA_TOKEN_2222"
        assert len(txt_v1) == len(txt_v2)

        f.write_text(txt_v1, encoding="utf-8")
        assert ing.ingest_file(f)["version"] == 1
        assert len(ret.search("ALPHA_TOKEN", top_k=2)["hits"]) == 1

        # Same length replacement must still invalidate cache via document version sum
        f.write_text(txt_v2, encoding="utf-8")
        assert ing.ingest_file(f)["version"] == 2
        old_hits = ret.search("ALPHA_TOKEN", top_k=2)["hits"]
        new_hits = ret.search("OMEGA_TOKEN", top_k=2)["hits"]
        assert all("ALPHA_TOKEN" not in h["text"] for h in old_hits)
        assert len(new_hits) == 1 and "OMEGA_TOKEN" in new_hits[0]["text"]

        # GraphRAG lifecycle engine must return real RAG hits & unique autobiographical keys
        life = MemoryLifecycleEngine(store=store, retriever=ret)
        gq = life.graph_query("OMEGA_TOKEN", limit=5)
        assert gq["ok"] is True
        assert len(gq["vector_fts_rag_hits"]) >= 1
        assert "OMEGA_TOKEN" in gq["vector_fts_rag_hits"][0]["snippet"]

        ab1 = life.record_autobiographical(event_summary="Evento A")
        ab2 = life.record_autobiographical(event_summary="Evento B")
        assert ab1["key"] != ab2["key"]

        # segment_text_with_offsets safely handles extreme overlap/chunk_size
        segs = segment_text_with_offsets("abcdef", chunk_size=3, overlap=99)
        assert len(segs) >= 2
    finally:
        store.close()


def test_learning_category_word_boundaries_concurrent_writes_and_prefix_recall(tmp_path: Path) -> None:
    # Word-boundary protection prevents short-token substring misclassifications
    assert infer_learning_category("Cuando se apaga la laptop seguir este paso") == "procedimiento"
    assert infer_learning_category("Compartir archivos paso a paso") == "procedimiento"
    assert infer_learning_category("Avanzar en la rutina diaria") == "procedimiento"
    assert infer_learning_category("Usar normas APA 7 para bibliografía") == "academico"
    assert infer_learning_category("Calcular VAN y TIR de un bono") == "trading"

    store = SQLiteMemoryStore(tmp_path / "learn_conc.db")
    try:
        ing = RagIngestionPipeline(store, PathSandbox(allowed_roots=[tmp_path]))
        ret = HybridRagRetriever(store)
        eng = ContinuousLearningEngine(store=store, ingestion=ing, retriever=ret, knowledge_dir=tmp_path / "knowledge")

        # Seed unrelated memories so prefix-based recall proves it isn't drowned out
        for i in range(40):
            store.put_memory(MemoryRecord(layer="semantic", key=f"misc:{i}", content=f"nota suelta {i}"))

        errs: list[Exception] = []

        def _worker(idx: int) -> None:
            try:
                res = eng.learn(
                    f"Regla concurrente {idx}",
                    f"Procedimiento seguro número {idx} para validar concurrencia en SQLite.",
                    category="procedimiento",
                )
                assert res["ok"] is True
            except Exception as exc:
                errs.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errs
        st = eng.status()
        assert st["learned_records"] == 8
        rec = eng.recall("concurrencia SQLite", top_k=5)
        assert rec["count"] >= 1

        # Regression: long topics sharing >44-char prefix MUST NOT collide into the same mem_key,
        # while identical long topics still deduplicate cleanly.
        k1 = eng.learn(
            "arquitectura multiagente y latencia cero:turno_1",
            "Usar colas acotadas y aislamiento de hilos entre audio y herramientas.",
        )
        k2 = eng.learn(
            "arquitectura multiagente y latencia cero:turno_2",
            "Implementar backpressure adaptativo con jitter buffer de 50ms.",
        )
        k2_dup = eng.learn(
            "arquitectura multiagente y latencia cero:turno_2",
            "Implementar backpressure adaptativo con jitter buffer de 50ms.",
        )
        assert k1["memory_key"] != k2["memory_key"]
        assert k2_dup["memory_key"] == k2["memory_key"]
        assert k2_dup["rag_status"] == "unchanged"
        assert len(eng.recall_for_prompt("colas acotadas aislamiento hilos", limit=5)) >= 1
        assert len(eng.recall_for_prompt("backpressure jitter buffer", limit=5)) >= 1
    finally:
        store.close()


def test_executor_bounded_idempotency_cache_and_batch_malformed_step_isolation(tmp_path: Path) -> None:
    sb = PathSandbox(allowed_roots=[tmp_path])
    reg = InMemoryToolRegistry()
    exe = SafeToolExecutor(
        registry=reg,
        policy=DeterministicPolicyEngine(sandbox=sb, approvals=ApprovalManager()),
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=BoundedEventBus(),
        metrics=MetricsRegistry(),
        max_idempotency_cache=16,
    )
    calls = {"n": 0}

    def echo_h(args: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        return {"v": args.get("v")}

    def fail_verify(_args: dict[str, Any], _out: Any) -> VerificationResult:
        return VerificationResult(verified=False, strategy="strict", message="Postcondición incumplida")

    reg.register(ToolSpec(name="echo", description="echo", risk_level=RiskLevel.R0), echo_h)
    reg.register(ToolSpec(name="bad_ver", description="bad", risk_level=RiskLevel.R0), echo_h, fail_verify)
    register_batch_tools(reg, executor=exe)

    # Bounded LRU cache never exceeds configured limit (16)
    for i in range(25):
        res, _, _ = exe.execute_step(
            task_id="t1",
            step_id=f"s{i}",
            correlation_id="c1",
            tool_name="echo",
            arguments={"v": i},
            mode=OperatingMode.OPERATOR,
            idempotency_key=f"k_{i}",
        )
        assert res.ok is True
    assert len(exe._idempotency_cache) == 16

    # Failed verifier populates explicit VERIFICATION_FAILED error
    bad_res, _, _ = exe.execute_step(
        task_id="t2",
        step_id="s1",
        correlation_id="c2",
        tool_name="bad_ver",
        arguments={"v": 1},
        mode=OperatingMode.OPERATOR,
    )
    assert bad_res.ok is False
    assert bad_res.error is not None and bad_res.error.code == "VERIFICATION_FAILED"

    # Malformed non-dict step inside execute_parallel_batch is isolated cleanly
    batch_res, _, _ = exe.execute_step(
        task_id="t3",
        step_id="s1",
        correlation_id="c3",
        tool_name="execute_parallel_batch",
        arguments={"steps": ["not-a-dict", {"tool_name": "echo", "arguments": {"v": 42}}]},
        mode=OperatingMode.OPERATOR,
    )
    assert batch_res.output["total_steps"] == 2
    assert batch_res.output["succeeded"] == 1
    assert "inválida" in batch_res.output["results"][0]["error"].lower()
    assert batch_res.output["results"][1]["ok"] is True
