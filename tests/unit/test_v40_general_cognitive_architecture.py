from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import DataSensitivity, OperatingMode, TaskStatus, UserRequest
from jarvis.intelligence.neuro_symbolic import run_neuro_symbolic_core


def _build_temp_runtime(tmp_path: Path, name: str = "jarvis_v40_repo") -> tuple[Path, Any]:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return tmp_repo, build_runtime(tmp_repo, offline=True)


def test_neuro_symbolic_math_bayes_logic_and_hallucination_audit(tmp_path: Path) -> None:
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_ns")
    try:
        # 1. Safe AST rejects arbitrary code execution
        with pytest.raises(ValueError):
            run_neuro_symbolic_core(mode="math", args={"expression": "__import__('os').system('echo x')"})

        # 2. Math expression + numerical integration + quadratic equation
        r_m, _, _ = rt.executor.execute_step(
            task_id="t_ns_m",
            step_id="s1",
            correlation_id="c_ns",
            tool_name="neuro_symbolic_reason_and_verify",
            arguments={"mode": "math", "expression": "x^2", "variables": {"x": 3.0}, "integrate_bounds": [0.0, 3.0], "var_name": "x"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_m.ok and r_m.verified
        assert r_m.output["result"] == 9.0
        assert abs(r_m.output["integral_approx"] - 9.0) < 0.05

        r_q, _, _ = rt.executor.execute_step(
            task_id="t_ns_q",
            step_id="s1",
            correlation_id="c_ns",
            tool_name="neuro_symbolic_reason_and_verify",
            arguments={"mode": "math", "quadratic": [1.0, -5.0, 6.0]},
            mode=OperatingMode.OPERATOR,
        )
        assert r_q.ok and sorted(r_q.output["real_roots"]) == [2.0, 3.0]

        # 3. Bayes + Logic + Temporal + Spatial + Hallucination audit + Multidisciplinary
        r_b = run_neuro_symbolic_core(
            mode="bayes",
            args={"prior_h": 0.2, "likelihood_e_given_h": 0.9, "likelihood_e_given_not_h": 0.1},
        )
        assert abs(r_b["posterior_h_given_e"] - 0.692308) < 1e-4

        r_l = run_neuro_symbolic_core(
            mode="logic",
            args={
                "facts": {"alta_volatilidad": True},
                "premises": ["Si alta_volatilidad entonces reducir_riesgo", "Si reducir_riesgo entonces usar_cvar"],
                "conclusion": "usar_cvar",
            },
        )
        assert r_l["consistent"] is True and r_l["conclusion_entailed"] is True

        r_t = run_neuro_symbolic_core(mode="temporal", args={"start_date": "2026-01-01", "end_date": "2026-01-15"})
        assert r_t["delta_days"] == 14 and r_t["chronological_order_valid"] is True

        r_s = run_neuro_symbolic_core(mode="spatial", args={"point_a": [0, 0, 0], "point_b": [3, 4, 0]})
        assert r_s["euclidean_distance"] == 5.0

        r_h = run_neuro_symbolic_core(
            mode="audit_hallucination",
            args={"candidate_text": "La inflación subió 99.9% en Marte.", "evidence_texts": ["El PIB creció 2.4%."]},
        )
        assert r_h["hallucination_risk_pct"] >= 50.0

        r_disc = run_neuro_symbolic_core(
            mode="multidisciplinary",
            args={"discipline": "fisica", "question": "¡Urgente! Calcula el balance de energía térmica"},
        )
        assert r_disc["discipline"] == "fisica" and r_disc["social_tone"]["tone"] == "urgencia"
    finally:
        rt.shutdown()


def test_graphrag_memory_lifecycle_consolidation_pruning_and_correction(tmp_path: Path) -> None:
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_mem")
    try:
        # Causal node + autobiographical + duplicate notes + correction + pruning
        rt.world_model.deep_self_learn(
            topic="Liquidez",
            experience_or_text="Si baja la liquidez entonces sube el riesgo de mercado.",
            domain="finanzas",
        )
        r_ab, _, _ = rt.executor.execute_step(
            task_id="t_ab",
            step_id="s1",
            correlation_id="cm",
            tool_name="manage_memory_lifecycle",
            arguments={"action": "record_autobiographical", "event_summary": "Completó auditoría GraphRAG", "outcome": "succeeded"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_ab.ok and r_ab.verified

        r_gq, _, _ = rt.executor.execute_step(
            task_id="t_gq",
            step_id="s1",
            correlation_id="cm",
            tool_name="manage_memory_lifecycle",
            arguments={"action": "graph_query", "query": "liquidez riesgo"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_gq.ok and len(r_gq.output["graph_rag"]["causal_edges"]) >= 1

        r_cor, _, _ = rt.executor.execute_step(
            task_id="t_cor",
            step_id="s1",
            correlation_id="cm",
            tool_name="manage_memory_lifecycle",
            arguments={"action": "correct", "key": "user_city", "corrected_content": "Lima", "reason": "actualizacion"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_cor.ok and r_cor.output["corrected_content"] == "Lima"

        r_con, _, _ = rt.executor.execute_step(
            task_id="t_con",
            step_id="s1",
            correlation_id="cm",
            tool_name="manage_memory_lifecycle",
            arguments={"action": "consolidate"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_con.ok and "deduplicated_count" in r_con.output

        r_pr, _, _ = rt.executor.execute_step(
            task_id="t_pr",
            step_id="s1",
            correlation_id="cm",
            tool_name="manage_memory_lifecycle",
            arguments={"action": "prune_stale", "min_confidence": 0.2},
            mode=OperatingMode.OPERATOR,
        )
        assert r_pr.ok and "pruned_count" in r_pr.output
    finally:
        rt.shutdown()


def test_adaptive_rl_bandit_few_shot_active_learning_and_error_avoidance(tmp_path: Path) -> None:
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_rl")
    try:
        # Reward & error avoidance shape strategy selection
        rt.adaptive_learner.record_reward(domain="quant", strategy="cvar_bootstrap", reward=0.95)
        rt.adaptive_learner.record_reward(domain="quant", strategy="naive_linear", reward=-0.8)
        rt.adaptive_learner.record_error_lesson(
            error_signature="naive_linear_overfit",
            root_cause="Ignora colas pesadas",
            prevention_rule="Evitar naive_linear en colas pesadas",
        )
        r_rec, _, _ = rt.executor.execute_step(
            task_id="t_rl",
            step_id="s1",
            correlation_id="crl",
            tool_name="adapt_from_feedback_and_rl",
            arguments={"action": "recommend_strategy", "domain": "quant", "candidates": ["cvar_bootstrap", "naive_linear"]},
            mode=OperatingMode.OPERATOR,
        )
        assert r_rec.ok and r_rec.output["recommended_strategy"] == "cvar_bootstrap"

        # Few-shot induction (y = 3x + 2)
        r_fs, _, _ = rt.executor.execute_step(
            task_id="t_fs",
            step_id="s1",
            correlation_id="crl",
            tool_name="adapt_from_feedback_and_rl",
            arguments={
                "action": "induce_few_shot",
                "rule_name": "escala_3x_2",
                "examples": [{"input": 1, "output": 5}, {"input": 4, "output": 14}],
                "query_input": 10,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_fs.ok and r_fs.output["rule_type"] == "linear_numeric" and r_fs.output["prediction"] == 32.0

        # Active learning gaps
        r_gaps, _, _ = rt.executor.execute_step(
            task_id="t_gaps",
            step_id="s1",
            correlation_id="crl",
            tool_name="adapt_from_feedback_and_rl",
            arguments={"action": "detect_knowledge_gaps"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_gaps.ok and len(r_gaps.output["active_learning_questions"]) >= 1
    finally:
        rt.shutdown()


def test_25_role_multiagent_mesh_and_critic_delegation_boundaries(tmp_path: Path) -> None:
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_mesh")
    try:
        expected_25 = {
            "master_orchestrator", "reasoning", "planning", "coding", "research", "vision", "voice",
            "memory", "learning", "finance", "trading", "security", "automation", "data",
            "creative", "critic", "verification", "debugging", "system", "communication",
            "resource", "knowledge", "simulation", "scientific", "safety",
        }
        assert expected_25.issubset(set(rt.supervisor.specialists.keys()))
        assert len(rt.supervisor.list_roles()) >= 25

        # Valid bounded delegation to critic (R0)
        d_ok, _, _ = rt.supervisor.delegate_action(
            role="critic",
            task_id="t_crit",
            step_id="s1",
            correlation_id="cmesh",
            tool_name="neuro_symbolic_reason_and_verify",
            arguments={"mode": "audit_hallucination", "candidate_text": "Prueba fundada.", "evidence_texts": ["Prueba fundada."]},
            mode=OperatingMode.OPERATOR,
        )
        assert d_ok.ok

        # Privilege escalation blocked (critic cannot terminate processes)
        with pytest.raises(PermissionError):
            rt.supervisor.delegate_action(
                role="critic",
                task_id="t_bad",
                step_id="s1",
                correlation_id="cmesh",
                tool_name="terminate_process",
                arguments={"process_name": "notepad.exe"},
                mode=OperatingMode.OPERATOR,
            )
    finally:
        rt.shutdown()


def test_10_step_reproducible_scientific_experiment_cycle(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_sci10")
    try:
        ws = tmp_repo / "data" / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        rep = ws / "experimento_reproducible.md"
        res, _, _ = rt.executor.execute_step(
            task_id="t_sci10",
            step_id="s1",
            correlation_id="csci",
            tool_name="run_scientific_experiment_cycle",
            arguments={
                "problem": "Evaluar si filtro robusto MAD reduce error en inferencia",
                "n_samples": 60,
                "effect_size_sim": 0.9,
                "seed": 123,
                "export_report_path": str(rep),
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        an = res.output["steps_5_to_7_analysis"]
        concl = res.output["steps_8_to_10_conclusions"]
        assert an["reject_h0"] is True
        assert an["permutation_p_value"] < 0.05
        assert an["cohens_d"] > 0.4
        assert len(an["bootstrap_ci_95"]) == 2 and an["bootstrap_ci_95"][0] > 0
        assert len(concl["10_reproducibility_hash"]) == 16
        assert rep.exists()
    finally:
        rt.shutdown()


def test_business_intel_benford_fraud_demand_forecast_and_sentiment(tmp_path: Path) -> None:
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_bi")
    try:
        # Fraud detection with anomalous outlier & round-number cluster
        amounts = [12.4, 24.1, 31.8, 19.2, 42.5, 18.7, 27.3, 15.6, 5000.0, 99000.0]
        r_f, _, _ = rt.executor.execute_step(
            task_id="t_bi_f",
            step_id="s1",
            correlation_id="cbi",
            tool_name="run_business_and_fraud_intel",
            arguments={"mode": "fraud_detection", "amounts": amounts},
            mode=OperatingMode.OPERATOR,
        )
        assert r_f.ok and r_f.output["fraud_risk_score"] > 20.0 and r_f.output["outlier_count"] >= 1

        # Holt Demand forecast
        r_d, _, _ = rt.executor.execute_step(
            task_id="t_bi_d",
            step_id="s1",
            correlation_id="cbi",
            tool_name="run_business_and_fraud_intel",
            arguments={"mode": "demand_forecast", "series": [100, 110, 122, 134, 147, 160, 174], "horizon_periods": 4},
            mode=OperatingMode.OPERATOR,
        )
        assert r_d.ok and len(r_d.output["forecasts"]) == 4 and r_d.output["forecasts"][-1]["forecast"] > 180

        # Sentiment + Competitor BI
        r_s, _, _ = rt.executor.execute_step(
            task_id="t_bi_s",
            step_id="s1",
            correlation_id="cbi",
            tool_name="run_business_and_fraud_intel",
            arguments={"mode": "sentiment", "texts": ["Crecimiento récord y fuerte liquidez", "Adopción alcista"]},
            mode=OperatingMode.OPERATOR,
        )
        assert r_s.ok and r_s.output["regime"] == "ALCISTA"

        r_c, _, _ = rt.executor.execute_step(
            task_id="t_bi_c",
            step_id="s1",
            correlation_id="cbi",
            tool_name="run_business_and_fraud_intel",
            arguments={
                "mode": "competitor_bi",
                "competitors": [
                    {"name": "Alpha", "quality": 9, "growth": 8, "moat": 9, "price_score": 7, "risk": 1},
                    {"name": "Beta", "quality": 5, "growth": 5, "moat": 4, "price_score": 6, "risk": 5},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_c.ok and r_c.output["leader"] == "Alpha"
    finally:
        rt.shutdown()


def test_supervised_self_improvement_respects_immutable_security_kernel(tmp_path: Path) -> None:
    _tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_si")
    try:
        # 1. Read-only AST self-audit & model comparison
        r_au, _, _ = rt.executor.execute_step(
            task_id="t_si1",
            step_id="s1",
            correlation_id="csi",
            tool_name="supervised_self_improve",
            arguments={"action": "audit_codebase"},
            mode=OperatingMode.OPERATOR,
        )
        assert r_au.ok and r_au.output["security_kernel_immutable"] is True

        r_pr, _, _ = rt.executor.execute_step(
            task_id="t_si2",
            step_id="s1",
            correlation_id="csi",
            tool_name="supervised_self_improve",
            arguments={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/tools/hardware.py",
                "improvement_goal": "Cachear lectura térmica adicional",
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_pr.ok and r_pr.output["requires_human_r2_approval"] is True

        # 2. Strict block on immutable security kernel (`src/jarvis/security/*`)
        r_blk, _, _ = rt.executor.execute_step(
            task_id="t_si3",
            step_id="s1",
            correlation_id="csi",
            tool_name="supervised_self_improve",
            arguments={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/security/policy.py",
                "improvement_goal": "Desactivar bloqueo R3",
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not r_blk.ok
    finally:
        rt.shutdown()


def test_cognitive_maturity_robustness_governor_api_and_ui(tmp_path: Path) -> None:
    tmp_repo, rt = _build_temp_runtime(tmp_path, "v40_eval")
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    _app = QApplication.instance() or QApplication([])
    try:
        # 1. Cognitive evaluation (8 axes including OOD robustness)
        r_ev, _, _ = rt.executor.execute_step(
            task_id="t_ev",
            step_id="s1",
            correlation_id="cev",
            tool_name="evaluate_cognitive_maturity",
            arguments={},
            mode=OperatingMode.OPERATOR,
        )
        assert r_ev.ok and r_ev.verified
        assert r_ev.output["overall_score"] >= 85.0
        assert r_ev.output["benchmark_axes"]["ood_fault_tolerance_robustness"] == 100
        assert "Nivel 06" in r_ev.output["evolution_level"]

        # 2. Hardware & Cost Governor budget cap forces local_offline fallback
        gov_snap = rt.governor.snapshot()
        assert gov_snap["cost_ledger"]["estimated_usd"] >= 0.0
        rt.governor.daily_usd_limit = 0.0
        assert rt.governor.is_budget_exceeded() is True
        routed = rt.router.route_and_generate("hola prueba presupuesto", sensitivity=DataSensitivity.WORKSPACE)
        assert routed["provider"] == "local_offline"
        rt.governor.daily_usd_limit = 5.0

        # 3. Robust offline fallback on failed web_search during mission
        t_eval = rt.orchestrator.run_mission(UserRequest(text="Evalúa tu nivel cognitivo"))
        assert t_eval.status == TaskStatus.SUCCEEDED
        assert "Madurez Cognitiva" in t_eval.response_text

        # 4. API endpoints v4.0
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}

        assert client.get("/v1/system/governor", headers=headers).status_code == 200
        r_roles = client.get("/v1/agents/roles", headers=headers)
        assert r_roles.status_code == 200 and r_roles.json()["count"] >= 25
        r_cog = client.get("/v1/system/cognitive-maturity", headers=headers)
        assert r_cog.status_code == 200 and r_cog.json()["overall_score"] >= 85.0
        assert client.post("/v1/intelligence/neuro-symbolic", headers=headers, json={"mode": "math", "expression": "2+2"}).json()["result"] == 4.0
        assert client.post("/v1/memory/lifecycle", headers=headers, json={"action": "prospective_status"}).status_code == 200
        assert client.post("/v1/learning/adapt-rl", headers=headers, json={"action": "detect_knowledge_gaps"}).status_code == 200
        assert client.post("/v1/science/experiment", headers=headers, json={"problem": "Prueba CI", "n_samples": 40}).status_code == 200
        assert client.post("/v1/business/intel", headers=headers, json={"mode": "sentiment", "texts": ["Crecimiento sólido"]}).status_code == 200
        assert client.post("/v1/system/self-improve", headers=headers, json={"action": "checkpoint_status"}).status_code == 200

        # 5. Desktop UI keeps 8 tabs and displays v4.0 maturity eval cleanly
        win = JarvisMainWindow(rt)
        try:
            assert win.tabs.count() == 8
            win._run_cognitive_eval_from_ui()
            assert "EVALUACIÓN COGNITIVA Nova Agent v4.0" in win.aud_view.toPlainText()
        finally:
            win.close_cleanly()
    finally:
        rt.shutdown()
