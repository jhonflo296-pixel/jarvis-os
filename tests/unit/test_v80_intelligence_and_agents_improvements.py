from __future__ import annotations

import datetime as dt
import json
import math
import py_compile
import time
from pathlib import Path

import pytest

from jarvis.agents.hermes import (
    MAX_PROFILE_TRAITS_PER_SECTION,
    MAX_SKILL_BODY_CHARS,
    MAX_SKILL_TRIGGERS,
    HermesCoreEngine,
)
from jarvis.agents.supervisor import SpecialistSpec, SupervisorAgent
from jarvis.automation.scheduler import PersistentScheduler, is_in_quiet_hours
from jarvis.core.contracts import OperatingMode, RiskLevel, ToolSpec, VerificationResult
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor
from jarvis.intelligence.adaptive_learning import AdaptivePolicyLearner
from jarvis.intelligence.autonomous_inquiry import AutonomousInquiryEngine
from jarvis.intelligence.autonomous_learner import AutonomousWebLearner, register_autonomous_learner_tool
from jarvis.intelligence.business_intel import (
    analyze_competitors_bi,
    analyze_market_sentiment,
    detect_fraud_and_anomalies,
    forecast_demand_holt,
)
from jarvis.intelligence.cognitive_engine import CognitiveReasoningEngine
from jarvis.intelligence.data_analytics import analyze_dataset_core
from jarvis.intelligence.metacognition import MetacognitiveVerifier, ReflexiveMetaReasoner
from jarvis.intelligence.neuro_symbolic import run_neuro_symbolic_core, safe_eval_math_ast
from jarvis.intelligence.quant_forecaster import compute_hurst_exponent, compute_institutional_quant_forecast
from jarvis.intelligence.realtime_adaptation import RealtimeAdaptationEngine
from jarvis.intelligence.scientific_method import execute_10_step_scientific_cycle
from jarvis.intelligence.scientific_research import synthesize_scientific_corpus
from jarvis.intelligence.self_evolution import AutonomousEvolutionEngine, validate_evolved_code_ast
from jarvis.intelligence.self_improvement import (
    SupervisedSelfImprovementEngine,
    is_immutable_security_target,
)
from jarvis.intelligence.world_cognition import DeepWorldModelEngine
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


def _make_mini_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    (root / "src" / "jarvis" / "tools").mkdir(parents=True, exist_ok=True)
    (root / "src" / "jarvis" / "security").mkdir(parents=True, exist_ok=True)
    (root / "configs" / "permissions").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (root / "src" / "jarvis" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "jarvis" / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "jarvis" / "security" / "policy.py").write_text("STRICT = True\n", encoding="utf-8")
    (root / "configs" / "permissions.yaml").write_text("mode: strict\n", encoding="utf-8")
    (root / "configs" / "permissions" / "rules.json").write_text('{"strict": true}\n', encoding="utf-8")
    return root


def _make_hermes(tmp_path: Path) -> tuple[SQLiteMemoryStore, HermesCoreEngine, InMemoryToolRegistry, SafeToolExecutor, BoundedEventBus]:
    store = SQLiteMemoryStore(tmp_path / "hermes.db")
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
    return store, eng, reg, exe, bus


# ---------------------------------------------------------------------------
# 1. Supervised Self-Improvement & Self-Evolution Hardening
# ---------------------------------------------------------------------------


def test_self_improvement_immutable_security_paths_dedup_state_and_test_discovery(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path, "si_repo")
    mod = repo / "src" / "jarvis" / "tools" / "alpha_math.py"
    mod.write_text("def double_val(x: int) -> int:\n    return x * 2\n", encoding="utf-8")

    # Test file name does NOT contain 'alpha_math' -> discovered via import inspection!
    linked_test = repo / "tests" / "unit" / "test_custom_feature_suite.py"
    linked_test.write_text(
        "from jarvis.tools.alpha_math import double_val\n\n"
        "def test_double_val() -> None:\n"
        "    assert double_val(4) == 8\n",
        encoding="utf-8",
    )

    eng = SupervisedSelfImprovementEngine(repo_root=repo, data_dir=repo / "data")

    # Strict security immutability across tricky path variants
    for forbidden in (
        "src/jarvis/security/policy.py",
        "src\\jarvis\\security\\sandbox.py",
        "src//jarvis/./security/policy.py",
        "src/jarvis/tools/../security/policy.py",
        "configs/permissions",
        "configs/permissions.yaml",
        "configs/permissions/rules.json",
        "configs\\permissions\\rules.json",
    ):
        assert is_immutable_security_target(forbidden) is True
        blocked = eng.propose_upgrade(target_file=forbidden, improvement_goal="Intento no autorizado")
        assert blocked["ok"] is False and blocked.get("blocked") is True
        assert blocked.get("security_kernel_immutable") is True

    # Null byte path blocked cleanly
    nul_res = eng.propose_upgrade(target_file="src/jarvis/tools/alpha_math.py\x00.txt", improvement_goal="bad")
    assert nul_res["ok"] is False and nul_res.get("blocked") is True

    # Associated test discovery resolves import-based test cleanly
    discovered = eng.discover_associated_tests(mod)
    assert any(p.name == "test_custom_feature_suite.py" for p in discovered)

    # No-op patch rejected cleanly
    noop = eng.propose_upgrade(
        target_file="src/jarvis/tools/alpha_math.py",
        improvement_goal="Sin cambios",
        patch_target="    return x * 2",
        patch_replacement="    return x * 2",
    )
    assert noop["ok"] is False and "idéntico" in noop["error"].lower()

    # Duplicate proposal handling: conceptual proposal -> duplicate -> upgraded to concrete in-place
    p1 = eng.propose_upgrade(
        target_file="src/jarvis/tools/alpha_math.py",
        improvement_goal="Asegurar conversión entera en double_val",
    )
    assert p1["ok"] is True and p1["has_concrete_patch"] is False

    p2 = eng.propose_upgrade(
        target_file="src/jarvis/tools/alpha_math.py",
        improvement_goal="Asegurar conversión entera en double_val",
    )
    assert p2["ok"] is True and p2.get("deduplicated") is True
    assert p2["proposal_id"] == p1["proposal_id"]
    assert eng.list_proposals()["pending_count"] == 1

    p3 = eng.propose_upgrade(
        target_file="src/jarvis/tools/alpha_math.py",
        improvement_goal="Asegurar conversión entera en double_val",
        patch_target="    return x * 2",
        patch_replacement="    return int(x) * 2",
    )
    assert p3["ok"] is True and p3.get("upgraded_existing") is True
    assert p3["proposal_id"] == p1["proposal_id"]
    assert p3["has_concrete_patch"] is True
    assert eng.list_proposals()["pending_count"] == 1

    # Apply WITHOUT explicit test_command -> auto-discovers test_custom_feature_suite.py and passes!
    applied = eng.apply_upgrade(proposal_id=p1["proposal_id"], approved=True, run_tests=True)
    assert applied["ok"] is True and applied["status"] == "applied"
    assert "test_custom_feature_suite.py" in applied["verification_output"]

    # State-transition guards: cannot re-apply or reject an already-applied proposal
    reapply = eng.apply_upgrade(proposal_id=p1["proposal_id"], approved=True, run_tests=False)
    assert reapply["ok"] is False and "no está pendiente" in reapply["error"].lower()
    rej_applied = eng.reject_upgrade(proposal_id=p1["proposal_id"], reason="late")
    assert rej_applied["ok"] is False

    # Pre-warm a matching-size .pyc in __pycache__ to prove stale bytecode is invalidated before verification
    py_compile.compile(str(mod), doraise=True)
    assert list((mod.parent / "__pycache__").glob("alpha_math.*.pyc"))

    # Broken same-byte-length patch triggers auto-rollback via auto-discovered test (no stale .pyc false pass)
    p_bad = eng.propose_upgrade(
        target_file="src/jarvis/tools/alpha_math.py",
        improvement_goal="Romper cálculo para probar rollback automático",
        patch_target="    return int(x) * 2",
        patch_replacement="    return int(x) * 3",
    )
    assert p_bad["ok"] is True
    bad_apply = eng.apply_upgrade(proposal_id=p_bad["proposal_id"], approved=True, run_tests=True)
    assert bad_apply["ok"] is False and bad_apply.get("rolled_back") is True
    assert list((mod.parent / "__pycache__").glob("alpha_math.*.pyc")) == []
    assert "return int(x) * 2" in mod.read_text(encoding="utf-8")

    # Cannot rollback a proposal that is not in 'applied' status
    rb_bad = eng.rollback_upgrade(proposal_id=p_bad["proposal_id"])
    assert rb_bad["ok"] is False


def test_self_evolution_defensive_ast_and_runtime_guards(tmp_path: Path) -> None:
    unsafe_cases = [
        # Relative import
        "from . import helper\nCAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(args=None): return {'ok': True}\ndef self_test(): return True\n",
        # Star import
        "from math import *\nCAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(args=None): return {'ok': True}\ndef self_test(): return True\n",
        # Dunder sandbox escape
        "CAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(args=None): return {'ok': True, 'x': ().__class__.__base__.__subclasses__()}\ndef self_test(): return True\n",
        # Async self_test coroutine truthiness bypass
        "CAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(args=None): return {'ok': True}\nasync def self_test(): return False\n",
        # Top-level executable side effect
        "CAPABILITY_META={'name':'a','domain':'d','description':'x'}\nprint('side effect')\ndef run(args=None): return {'ok': True}\ndef self_test(): return True\n",
        # Non-literal dynamic CAPABILITY_META
        "CAPABILITY_META = dict(name='x')\ndef run(args=None): return {'ok': True}\ndef self_test(): return True\n",
        # Dynamic 3-arg type() class construction
        "CAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(args=None): return {'ok': True, 't': type('X', (), {})}\ndef self_test(): return True\n",
        # Incompatible run() arity
        "CAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(): return {'ok': True}\ndef self_test(): return True\n",
        # Forbidden pickle import
        "import pickle\nCAPABILITY_META={'name':'a','domain':'d','description':'x'}\ndef run(args=None): return {'ok': True}\ndef self_test(): return True\n",
    ]
    for code in unsafe_cases:
        res = validate_evolved_code_ast(code)
        assert res["ok"] is False, f"Expected AST gate to reject:\n{code}"
        assert len(res["errors"]) >= 1

    # Engine guards on empty names, runtime errors, and tampered manifest path escape
    reg = InMemoryToolRegistry()
    eng = AutonomousEvolutionEngine(registry=reg, data_dir=tmp_path, offline_only=True)
    assert eng.invoke("")["ok"] is False
    assert eng.rollback("")["ok"] is False

    # Tampered manifest pointing outside evolved_dir must be ignored on load
    outside = tmp_path / "outside_mod.py"
    outside.write_text(
        "CAPABILITY_META={'name':'out','domain':'d','description':'x'}\n"
        "def run(args=None): return {'ok': True}\n"
        "def self_test(): return True\n",
        encoding="utf-8",
    )
    eng.evolved_dir.mkdir(parents=True, exist_ok=True)
    eng.manifest_path.write_text(
        json.dumps({"modules": {"out": {"module_path": str(outside), "description": "escape"}}}),
        encoding="utf-8",
    )
    assert eng.load_persisted_modules() == []

    # Runtime exception inside evolved module is caught cleanly on invoke
    crashing_code = (
        "from __future__ import annotations\n"
        "CAPABILITY_META = {'name': 'boom', 'domain': 'test', 'description': 'test'}\n"
        "def run(args=None):\n"
        "    if (args or {}).get('boom'):\n"
        "        raise RuntimeError('fallo controlado')\n"
        "    return {'ok': True}\n"
        "def self_test():\n"
        "    return run({})['ok'] is True\n"
    )
    evo = eng.evolve(goal="boom", use_web=False, code_override=crashing_code)
    assert evo["ok"] is True
    err_inv = eng.invoke("boom", {"boom": True})
    assert err_inv["ok"] is False and "RuntimeError" in err_inv["error"]


# ---------------------------------------------------------------------------
# 2. Analytical, Learning, Cognitive & Adaptation Edge Cases
# ---------------------------------------------------------------------------


def test_adaptive_learning_and_realtime_adaptation_edge_cases(tmp_path: Path) -> None:
    al = AdaptivePolicyLearner(data_dir=tmp_path)
    # Corrupted state JSON recovers cleanly
    al.state_path.write_text("{corrupt_json", encoding="utf-8")
    assert al.record_reward(domain="quant", strategy="s1", reward=float("nan"))["ok"] is False
    assert al.record_reward(domain="quant", strategy="s1", reward=float("inf"))["ok"] is False
    assert al.record_reward(domain="quant", strategy="s1", reward=0.8)["ok"] is True

    # Deduplicated / sanitized strategy candidates
    rec = al.recommend_strategy(domain="quant", candidates=["s1", "s1", None, "", "s2"])  # type: ignore[list-item]
    assert rec["ok"] is True
    assert len(rec["ranking"]) == 2

    # Few-shot induction with malformed elements + repeated anchor x + non-numeric query_input
    assert al.induce_few_shot(examples=["bad", {"input": 1}])["ok"] is False  # type: ignore[list-item]
    fs = al.induce_few_shot(
        examples=[{"input": 1, "output": 3}, {"input": 1, "output": 3}, {"input": 3, "output": 7}],
        query_input="no_num",
    )
    assert fs["ok"] is True and fs["rule_type"] == "linear_numeric" and fs["prediction"] is None

    # Realtime adaptation atomic persistence + corrupt state recovery + NaN cooldown guard
    rta_dir = tmp_path / "rta"
    rta_dir.mkdir()
    (rta_dir / "realtime_adaptation_state.json").write_text(
        json.dumps({"interactions_observed": "bad", "tone_counts": ["not_dict"]}),
        encoding="utf-8",
    )
    rta = RealtimeAdaptationEngine(data_dir=rta_dir)
    obs = rta.observe_interaction("Excelente solución técnica de API Python", channel="chat")
    assert obs["ok"] is True
    assert list(rta_dir.glob("*.tmp")) == []
    pro = rta.proactive.evaluate({"active_app": "Code.exe"}, cooldown_s=float("nan"), min_relevance=float("nan"))
    assert pro["ok"] is True


def test_metacognition_world_cognition_cognitive_engine_and_inquiry_edge_cases(tmp_path: Path) -> None:
    ver = MetacognitiveVerifier()
    assert ver.audit_response("")["ok"] is False
    assert ver.cross_check_sources([])["ok"] is False

    reasoner = ReflexiveMetaReasoner(verifier=ver)
    dec = reasoner.evaluate_and_decide(
        "Evaluar arquitectura",
        statistical_metrics={
            "sigma_values": [float("nan"), float("inf"), 2.5],
            "win_rate": float("nan"),
            "p_value": float("inf"),
            "sample_size": float("inf"),
        },
    )
    assert dec["ok"] is True and math.isfinite(dec["decision_quality_score"])

    wm = DeepWorldModelEngine(data_dir=tmp_path)
    # Corrupted graph JSON recovers cleanly
    wm.graph_path.write_text('{"causal_edges": "bad", "nodes": []}', encoding="utf-8")
    assert wm.deep_self_learn(topic="test", experience_or_text="A provoca B", causal_relations=["bad"])["ok"] is True  # type: ignore[list-item]
    assert wm.simulate_causal_intervention(intervention_node="A", intervention_delta=float("nan"))["ok"] is False

    # Dense cyclic causal graph terminates swiftly under visit budget
    dense_edges = [
        {"cause": f"n{i}", "effect": f"n{j}", "confidence": 0.8}
        for i in range(6)
        for j in range(6)
        if i != j
    ]
    do_dense = wm.simulate_causal_intervention(intervention_node="n0", target_node="n5", custom_edges=dense_edges, max_depth=6)
    assert do_dense["ok"] is True and len(do_dense["feedback_loops"]) >= 1
    assert wm.interdisciplinary_synthesis(problem="latencia", disciplines="ingenieria_sistemas")["ok"] is True  # type: ignore[arg-type]

    # CognitiveReasoningEngine strict bool-as-float & NaN contract checks
    cog = CognitiveReasoningEngine()
    bad_num = cog.validate_tool_contract(
        "t",
        {"ratio": "float"},
        {"ok": "bool"},
        {"ratio": True},
        {"ok": True},
    )
    assert bad_num["contract_valid"] is False
    bad_nan = cog.validate_tool_contract(
        "t",
        {"ratio": "number"},
        {"ok": "bool"},
        {"ratio": float("nan")},
        {"ok": True},
    )
    assert bad_nan["contract_valid"] is False
    sim = cog.simulate_scenario(
        "x",
        baseline_metrics={"score": float("nan")},
        risk_factors=[{"name": "r", "probability": float("nan"), "impact_pct": float("inf")}],
        trials="bad",  # type: ignore[arg-type]
    )
    assert sim["ok"] is True and math.isfinite(sim["expected_score"])

    # Autonomous learner unsupported action + inquiry malformed turns
    reg = InMemoryToolRegistry()
    register_autonomous_learner_tool(reg, data_dir=tmp_path, offline_only=True)
    bad_al = reg.get("autonomous_web_self_learn").handler({"action": "delete_everything"})
    assert bad_al["ok"] is False
    al_eng = AutonomousWebLearner(data_dir=tmp_path, offline_only=True)
    try:
        assert al_eng.learn_autonomously(topic_hint="testing", max_topics="bad", use_web=False, source_overrides=["bad"])["ok"] is True  # type: ignore[arg-type]
    finally:
        al_eng.close()

    inq = AutonomousInquiryEngine(data_dir=tmp_path)
    st = inq.start_session(topic="tema", max_turns="bad")  # type: ignore[arg-type]
    assert st["ok"] is True and st["max_turns"] == 0
    assert inq.stop_session("done")["ok"] is True


def test_data_analytics_quant_scientific_neuro_and_bi_edge_cases(tmp_path: Path) -> None:
    # 1. data_analytics: duplicate CSV headers, Inf values, zero-variance constant target, malformed JSON
    csv_const = tmp_path / "const_and_dup.csv"
    csv_const.write_text(
        "x,x,const_y\n1.0,10.0,5.0\n2.0,20.0,5.0\n3.0,inf,5.0\n4.0,40.0,5.0\n5.0,50.0,5.0\n",
        encoding="utf-8",
    )
    da = analyze_dataset_core(csv_const, target_column="const_y")
    assert da["ok"] is True
    assert "x_2" in da["numeric_columns"]
    assert da["regression_model"]["constant_target"] is True
    assert da["regression_model"]["r2_score"] == 0.0

    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    assert analyze_dataset_core(bad_json)["ok"] is False

    # 2. quant_forecaster: NaN/zero/mismatched rejected; zero-variance flat series succeeds cleanly
    assert compute_hurst_exponent([float("nan"), None, -5.0, 10.0]) == 0.5  # type: ignore[list-item]
    flat = [100.0] * 40
    q_flat = compute_institutional_quant_forecast("FLAT", flat, flat, flat)
    assert q_flat["ok"] is True and math.isfinite(q_flat["position_plan"]["recommended_position_usd"])
    assert compute_institutional_quant_forecast("BAD", flat, flat[:10], flat)["ok"] is False
    assert compute_institutional_quant_forecast("BAD", [float("nan")] * 40, flat, flat)["ok"] is False
    assert compute_institutional_quant_forecast("BAD", flat, flat, flat, capital_usd=-100.0)["ok"] is False

    # 3. scientific_method & scientific_research: invalid empirical / zero variance / malformed docs
    assert execute_10_step_scientific_cycle(problem="test", control_values=[1.0, 2.0], treatment_values=[3.0, 4.0])["ok"] is False
    assert execute_10_step_scientific_cycle(problem="test", control_values=[1.0, float("nan"), 2.0, 3.0], treatment_values=[1.0, 2.0, 3.0, 4.0])["ok"] is False
    assert execute_10_step_scientific_cycle(problem="test", alpha=1.5)["ok"] is False
    zero_var = execute_10_step_scientific_cycle(
        problem="varianza cero",
        control_values=[5.0, 5.0, 5.0, 5.0, 5.0],
        treatment_values=[5.0, 5.0, 5.0, 5.0, 5.0],
    )
    assert zero_var["ok"] is True
    assert zero_var["steps_5_to_7_analysis"]["welch_t"] == 0.0
    assert any("Varianza cero" in c for c in zero_var["steps_8_to_10_conclusions"]["8_biases_and_errors"])
    assert synthesize_scientific_corpus(query_or_topic="x", local_docs=["bad"], online_papers=[])["ok"] is False  # type: ignore[list-item]

    # 4. neuro_symbolic: division by zero, overflow, round(x, 2), invalid dates/spatial/bayes/empty hallucination
    with pytest.raises(ValueError, match="División por cero"):
        safe_eval_math_ast("10 / 0")
    with pytest.raises(ValueError):
        safe_eval_math_ast("exp(1000)")
    assert safe_eval_math_ast("round(3.14159, 2)") == 3.14
    assert run_neuro_symbolic_core(mode="temporal", args={"start_date": "bad", "end_date": "2026-01-01"})["ok"] is False
    assert run_neuro_symbolic_core(mode="spatial", args={"point_a": [], "point_b": [1, 2]})["ok"] is False
    assert run_neuro_symbolic_core(mode="bayes", args={"prior_h": float("nan")})["ok"] is False
    assert run_neuro_symbolic_core(mode="audit_hallucination", args={"candidate_text": "   "})["ok"] is False

    # 5. business_intel: bool/Inf rejected, NaN series rejected, empty sentiment rejected, non-dict competitors filtered
    assert detect_fraud_and_anomalies([True, False, float("inf"), float("nan"), 10.0, 20.0, 30.0, 40.0, 50.0])["ok"] is False
    assert forecast_demand_holt([10.0, 20.0, float("nan"), 40.0, 50.0, 60.0])["ok"] is False
    assert analyze_market_sentiment(["", "   "])["ok"] is False
    assert analyze_competitors_bi(["not_a_dict"])["ok"] is False  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# 3. Agents (Hermes, Supervisor) & PersistentScheduler Idempotency
# ---------------------------------------------------------------------------


def test_hermes_corrupt_empty_skills_limits_and_atomic_persistence(tmp_path: Path) -> None:
    store, eng, _reg, _exe, _bus = _make_hermes(tmp_path)
    try:
        # Empty name & unsupported action rejected
        assert eng.view_skill("")["ok"] is False
        assert eng.manage_skill("create", name="", instructions="algo")["ok"] is False
        assert eng.manage_skill("delete", name="")["ok"] is False
        assert eng.manage_skill("drop_all", name="x", instructions="y")["ok"] is False

        # Seed valid skill + empty skill + binary/corrupt skill
        ok_sk = eng.manage_skill(
            "create",
            name="valida",
            description="Skill válida",
            instructions="1. Paso real." + ("x" * (MAX_SKILL_BODY_CHARS + 500)),
            triggers=[f"t{i}" for i in range(MAX_SKILL_TRIGGERS + 10)],
        )
        assert ok_sk["ok"] is True
        assert list((tmp_path / "skills" / "valida").glob("*.tmp")) == []

        empty_dir = tmp_path / "skills" / "vacia"
        empty_dir.mkdir(parents=True, exist_ok=True)
        (empty_dir / "SKILL.md").write_text("   \n", encoding="utf-8")

        corrupt_dir = tmp_path / "skills" / "corrupta"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        (corrupt_dir / "SKILL.md").write_bytes(b"\x00\xff\xfe\x00corrupt")

        eng._skills_cache = None
        listed = eng.list_skills()
        names = [s["name"] for s in listed]
        assert "valida" in names
        assert "vacia" not in names and "corrupta" not in names

        # Viewing empty or corrupt skill returns corrupted=True without overwriting
        v_empty = eng.view_skill("vacia")
        assert v_empty["ok"] is False and v_empty.get("corrupted") is True
        v_corrupt = eng.view_skill("corrupta")
        assert v_corrupt["ok"] is False and v_corrupt.get("corrupted") is True
        assert (corrupt_dir / "SKILL.md").read_bytes() == b"\x00\xff\xfe\x00corrupt"

        # Verify bounded limits on body, triggers, and profile traits
        v_ok = eng.view_skill("valida")
        assert v_ok["ok"] is True and len(v_ok["instructions"]) <= MAX_SKILL_BODY_CHARS
        assert len(listed[0]["triggers"]) <= MAX_SKILL_TRIGGERS

        for i in range(MAX_PROFILE_TRAITS_PER_SECTION + 5):
            eng.profile.update_trait("preferences", f"k{i}", f"v{i}")
        assert len(eng.profile.snapshot()["preferences"]) <= MAX_PROFILE_TRAITS_PER_SECTION
    finally:
        store.close()


def test_supervisor_bounds_and_max_risk_enforcement(tmp_path: Path) -> None:
    store, _eng, reg, exe, bus = _make_hermes(tmp_path)
    try:
        # Register an R2 tool and a specialist capped at R0
        reg.register(
            ToolSpec(name="high_risk_op", description="R2 op", risk_level=RiskLevel.R2),
            lambda _a: {"ok": True},
            lambda _a, _o: VerificationResult(verified=True, strategy="ok"),
        )
        with pytest.raises(ValueError):
            SupervisorAgent(executor=exe, locks=ResourceLockManager(), event_bus=bus, max_depth=0)
        with pytest.raises(ValueError):
            SupervisorAgent(executor=exe, locks=ResourceLockManager(), event_bus=bus, max_depth=9)

        sup = SupervisorAgent(
            executor=exe,
            locks=ResourceLockManager(),
            event_bus=bus,
            specialists={
                "auditor": SpecialistSpec(
                    role="auditor",
                    description="Solo R0",
                    allowed_tools=frozenset({"high_risk_op"}),
                    max_risk=RiskLevel.R0,
                )
            },
            max_depth=2,
        )
        # Depth < 1 rejected
        with pytest.raises(ValueError):
            sup.delegate_action(
                role="auditor", task_id="t", step_id="s", correlation_id="c",
                tool_name="high_risk_op", arguments={}, mode=OperatingMode.OPERATOR, depth=0,
            )
        # Depth > max_depth rejected
        with pytest.raises(RecursionError):
            sup.delegate_action(
                role="auditor", task_id="t", step_id="s", correlation_id="c",
                tool_name="high_risk_op", arguments={}, mode=OperatingMode.OPERATOR, depth=3,
            )
        # Tool exceeding specialist max_risk blocked with PermissionError
        with pytest.raises(PermissionError, match="excede el riesgo máximo"):
            sup.delegate_action(
                role="auditor", task_id="t", step_id="s", correlation_id="c",
                tool_name="high_risk_op", arguments={}, mode=OperatingMode.OPERATOR, depth=1,
            )
        # Non-dict arguments rejected
        with pytest.raises(ValueError):
            sup.delegate_action(
                role="auditor", task_id="t", step_id="s", correlation_id="c",
                tool_name="high_risk_op", arguments="bad", mode=OperatingMode.OPERATOR, depth=1,  # type: ignore[arg-type]
            )
    finally:
        store.close()


def test_persistent_scheduler_validation_idempotency_and_fault_isolation(tmp_path: Path) -> None:
    store = SQLiteMemoryStore(tmp_path / "sched_v80.db")
    bus = BoundedEventBus()
    fired: list[dict] = []
    bus.subscribe("notification.", lambda _t, p: fired.append(p))

    try:
        assert is_in_quiet_hours(dt.datetime(2026, 1, 1, 2, 0), {"enabled": True, "start": "25:99", "end": "07:00"}) is False
        assert is_in_quiet_hours(dt.datetime(2026, 1, 1, 2, 0), {"enabled": True, "start": "08:00", "end": "08:00"}) is False

        def flaky_eval(payload: dict) -> dict | None:
            if payload.get("crash"):
                raise RuntimeError("evaluador roto")
            return {"severity": "warning", "msg": "ok"}

        sched = PersistentScheduler(store=store, event_bus=bus, rule_evaluator=flaky_eval)

        # Input validations
        with pytest.raises(ValueError):
            sched.schedule_job(name="   ")
        with pytest.raises(ValueError):
            sched.schedule_job(name="bad_interval", interval_seconds=0.0)
        with pytest.raises(ValueError):
            sched.schedule_job(name="nan_delay", delay_seconds=float("nan"))

        # Idempotent schedule deduplication when requested
        j1 = sched.schedule_job(name="check_diario", kind="reminder", delay_seconds=0.0, interval_seconds=60.0, dedupe_by_name=True)
        j1_dup = sched.schedule_job(name="check_diario", kind="reminder", delay_seconds=0.0, interval_seconds=60.0, dedupe_by_name=True)
        assert j1 == j1_dup

        # Corrupt payload_json and crashing rule_evaluator do NOT starve other pending jobs
        j_crash = sched.schedule_job(name="regla_rota", kind="health_rule", payload={"crash": True}, delay_seconds=0.0)
        j_corrupt = sched.schedule_job(name="payload_roto", kind="reminder", payload={}, delay_seconds=0.0)
        with store._lock:
            store.conn.execute("UPDATE scheduled_jobs SET payload_json = '{bad_json' WHERE job_id = ?", (j_corrupt,))
            store.conn.commit()

        base_ts = time.time() + 5.0
        out1 = sched.run_pending(now_ts=base_ts)
        assert len(out1) == 3
        assert any(item["name"] == "regla_rota" and "error" in item for item in out1)
        assert any(item["name"] == "payload_roto" for item in out1)
        assert j_crash

        # Simulate recurring job crash recovery: job_runs already has slot for j1, next_run_ts reverted -> advances cleanly without re-firing
        with store._lock:
            row = store.conn.execute("SELECT next_run_ts FROM scheduled_jobs WHERE job_id = ?", (j1,)).fetchone()
            slot_ms = int(round(float(row["next_run_ts"]) * 1000.0))
            store.conn.execute(
                "INSERT INTO job_runs(run_id, job_id, idempotency_key, status, executed_at, details_json) VALUES (?, ?, ?, ?, ?, ?)",
                ("run_preclaimed", j1, f"{j1}:{slot_ms}", "executed", "2026-01-01T00:00:00", "{}"),
            )
            store.conn.commit()
            prev_next = float(row["next_run_ts"])

        before_alerts = len(fired)
        out2 = sched.run_pending(now_ts=prev_next + 1.0)
        assert out2 == []
        assert len(fired) == before_alerts
        with store._lock:
            advanced_next = float(store.conn.execute("SELECT next_run_ts FROM scheduled_jobs WHERE job_id = ?", (j1,)).fetchone()["next_run_ts"])
        assert advanced_next > prev_next

        # Idempotent start/stop lifecycle
        sched.start(poll_seconds=0.2)
        t_first = sched._thread
        sched.start(poll_seconds=0.2)
        assert sched._thread is t_first
        sched.stop()
        sched.stop()
        assert sched._running is False
    finally:
        store.close()
