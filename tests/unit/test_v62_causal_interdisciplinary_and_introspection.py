from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode


def _make_runtime(tmp_path: Path, name: str = "jarvis_v62") -> Any:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return build_runtime(tmp_repo, offline=True)


def test_full_readonly_architecture_introspection_and_secret_protection() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    rt = build_runtime(repo_root, offline=True)
    try:
        # 1. Full architectural introspection across all packages
        arch_res, _, _ = rt.executor.execute_step(
            task_id="v62_arch",
            step_id="s1",
            correlation_id="v62",
            tool_name="supervised_self_improve",
            arguments={"action": "inspect_architecture_map"},
            mode=OperatingMode.OPERATOR,
        )
        assert arch_res.ok and arch_res.output["ok"] is True
        assert arch_res.output["read_only_full_visibility"] is True
        assert arch_res.output["security_kernel_immutable"] is True
        subs = arch_res.output["subsystems"]
        for expected_pkg in ("core", "voice", "intelligence", "security", "memory", "perception"):
            assert expected_pkg in subs and subs[expected_pkg]["files_count"] >= 1

        # 2. Read-only inspection of any codebase file including security/ to understand how JARVIS is built
        read_res, _, _ = rt.executor.execute_step(
            task_id="v62_read",
            step_id="s2",
            correlation_id="v62",
            tool_name="supervised_self_improve",
            arguments={"action": "read_own_source", "target_file": "src/jarvis/security/policy.py", "start_line": 1, "max_lines": 30},
            mode=OperatingMode.OPERATOR,
        )
        assert read_res.ok and read_res.output["ok"] is True
        assert read_res.output["read_only"] is True
        assert "class DeterministicPolicyEngine" in read_res.output["content"] or "1:" in read_res.output["content"]

        # 3. Path traversal and secret artifact reads stay strictly blocked
        env_res, _, _ = rt.executor.execute_step(
            task_id="v62_env",
            step_id="s3",
            correlation_id="v62",
            tool_name="supervised_self_improve",
            arguments={"action": "read_own_source", "target_file": ".env"},
            mode=OperatingMode.OPERATOR,
        )
        assert env_res.output["ok"] is False and env_res.output["blocked"] is True

        esc_res, _, _ = rt.executor.execute_step(
            task_id="v62_esc",
            step_id="s4",
            correlation_id="v62",
            tool_name="supervised_self_improve",
            arguments={"action": "read_own_source", "target_file": "../../Windows/win.ini"},
            mode=OperatingMode.OPERATOR,
        )
        assert esc_res.output["ok"] is False and esc_res.output["blocked"] is True

        # 4. Detect improvement opportunities & confirm write mutations on security kernel remain blocked
        opp_res, _, _ = rt.executor.execute_step(
            task_id="v62_opp",
            step_id="s5",
            correlation_id="v62",
            tool_name="supervised_self_improve",
            arguments={"action": "detect_improvement_opportunities"},
            mode=OperatingMode.OPERATOR,
        )
        assert opp_res.ok and opp_res.output["opportunities_count"] >= 1

        prop_sec, _, _ = rt.executor.execute_step(
            task_id="v62_sec_block",
            step_id="s6",
            correlation_id="v62",
            tool_name="supervised_self_improve",
            arguments={"action": "propose_upgrade", "target_file": "src/jarvis/security/policy.py", "improvement_goal": "bypass"},
            mode=OperatingMode.OPERATOR,
        )
        assert not prop_sec.ok
        assert prop_sec.error is not None and prop_sec.error.context.get("risk_level") == "R3"
    finally:
        rt.shutdown()


def test_pearl_do_calculus_confounders_mediators_feedback_and_root_cause(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v62_causal")
    try:
        causal_edges = [
            {"cause": "carga_cpu", "effect": "latencia_red", "polarity": "positive", "confidence": 0.9, "strength": 1.0},
            {"cause": "carga_cpu", "effect": "errores_timeout", "polarity": "positive", "confidence": 0.85, "strength": 0.8},
            {"cause": "latencia_red", "effect": "cola_reintentos", "polarity": "positive", "confidence": 0.92, "strength": 1.0},
            {"cause": "cola_reintentos", "effect": "errores_timeout", "polarity": "positive", "confidence": 0.95, "strength": 1.0},
            {"cause": "latencia_red", "effect": "errores_timeout", "polarity": "positive", "confidence": 0.88, "strength": 0.9},
            {"cause": "errores_timeout", "effect": "latencia_red", "polarity": "positive", "confidence": 0.70, "strength": 0.5},
        ]
        do_res = rt.world_model.simulate_causal_intervention(
            intervention_node="latencia_red",
            intervention_delta=1.0,
            target_node="errores_timeout",
            custom_edges=causal_edges,
            max_depth=5,
        )
        assert do_res["ok"] is True
        assert "carga_cpu" in do_res["backdoor_parents_severed"]
        assert any(c["confounder"] == "carga_cpu" for c in do_res["confounders"])
        assert len(do_res["correlation_vs_causation_warnings"]) >= 1
        assert len(do_res["feedback_loops"]) >= 1
        t_ana = do_res["target_analysis"]
        assert t_ana is not None
        assert t_ana["direct_effect"] > 0 and t_ana["indirect_mediated_effect"] > 0
        assert t_ana["total_causal_effect"] > t_ana["direct_effect"]
        # Confounder carga_cpu must NOT appear as a downstream effect under do(latencia_red) surgery
        downstream_names = {d["node"] for d in do_res["downstream_effects"]}
        assert "carga_cpu" not in downstream_names

        rc_res = rt.world_model.diagnose_root_causes(
            observed_effect="errores_timeout",
            custom_edges=causal_edges,
            max_depth=4,
        )
        assert rc_res["ok"] is True
        root_names = [r["root_cause"] for r in rc_res["root_causes"]]
        assert "latencia_red" in root_names
        assert "carga_cpu" in root_names
    finally:
        rt.shutdown()


def test_interdisciplinary_synthesis_12_hermes_skills_and_v62_api_routes(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v62_inter")
    try:
        # 12 pre-installed practical + interdisciplinary Hermes skills seeded on runtime boot
        skills = rt.hermes.list_skills()
        assert len(skills) == 12
        slugs = {Path(str(s["path"])).parent.name for s in skills}
        assert {
            "razonamiento-causal-e-intervenciones",
            "ingenieria-de-sistemas-y-arquitectura",
            "bioinformatica-y-sistemas-complejos",
            "etica-privacidad-y-gobernanza-ia",
        }.issubset(slugs)

        syn = rt.world_model.interdisciplinary_synthesis(
            problem="Reducir latencia en sistemas de voz con incentivos económicos y homeostasis",
            disciplines=["ingenieria_sistemas", "ciencia_causal", "biologia_sistemas", "economia_incentivos"],
        )
        assert syn["ok"] is True and syn["disciplines_applied_count"] == 4
        assert len(syn["cross_disciplinary_bridges"]) >= 2

        app = create_api_app(rt)
        client = TestClient(app)
        assert client.get("/v1/system/architecture").status_code == 401
        hdrs = {"X-Jarvis-Token": rt.api_token}

        r_arch = client.get("/v1/system/architecture", headers=hdrs)
        assert r_arch.status_code == 200 and r_arch.json()["ok"] is True

        r_do = client.post(
            "/v1/intelligence/causal-do",
            headers=hdrs,
            json={
                "mode": "do_intervention",
                "intervention_node": "cache",
                "intervention_delta": 1.0,
                "target_node": "velocidad",
                "custom_edges": [{"cause": "cache", "effect": "velocidad", "polarity": "positive", "confidence": 0.9}],
            },
        )
        assert r_do.status_code == 200 and r_do.json()["target_analysis"]["total_causal_effect"] > 0

        r_int = client.post(
            "/v1/intelligence/interdisciplinary",
            headers=hdrs,
            json={"problem": "Optimizar arquitectura y estrategia causal interdisciplinaria"},
        )
        assert r_int.status_code == 200 and r_int.json()["disciplines_applied_count"] >= 4
    finally:
        rt.shutdown()
