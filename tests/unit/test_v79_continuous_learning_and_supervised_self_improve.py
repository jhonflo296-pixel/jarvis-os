from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v79") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _seed_sample_module(repo_root: Path) -> tuple[Path, Path]:
    mod_path = repo_root / "src" / "jarvis" / "tools" / "sample_calc.py"
    mod_path.parent.mkdir(parents=True, exist_ok=True)
    # A real package must win over any existing jarvis on the parent PYTHONPATH.
    (mod_path.parent.parent / "__init__.py").touch()
    (mod_path.parent / "__init__.py").touch()
    mod_path.write_text(
        "def compute_total(a: int, b: int) -> int:\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    test_path = repo_root / "tests" / "unit" / "test_sample_calc.py"
    test_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_text(
        "from jarvis.tools.sample_calc import compute_total\n\n"
        "def test_compute_total() -> None:\n"
        "    assert compute_total(2, 3) == 5\n",
        encoding="utf-8",
    )
    return mod_path, test_path


def test_supervised_patch_permission_gate_apply_verify_and_rollback(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "v79_patch_ok")
    mod_path, test_path = _seed_sample_module(tmp_repo)
    orig_bytes = mod_path.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    rt = build_runtime(tmp_repo, offline=True)
    try:
        assert rt.self_improver is not None
        assert rt.orchestrator.self_improver is rt.self_improver

        # 1. Propose concrete patch -> generates unified diff, persists proposal, does NOT touch file yet
        res_prop, _, _ = rt.executor.execute_step(
            task_id="t_v79_p1",
            step_id="s1",
            correlation_id="v79",
            tool_name="supervised_self_improve",
            arguments={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/tools/sample_calc.py",
                "improvement_goal": "Asegurar coerción a int explícita en compute_total",
                "patch_target": "    return a + b",
                "patch_replacement": "    return int(a) + int(b)",
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_prop.ok
        out_prop = res_prop.output
        assert out_prop["ok"] is True
        assert out_prop["status"] == "pending_approval"
        assert out_prop["has_concrete_patch"] is True
        assert out_prop["requires_human_r2_approval"] is True
        assert "-    return a + b" in out_prop["diff_preview"]
        assert "+    return int(a) + int(b)" in out_prop["diff_preview"]
        pid = out_prop["proposal_id"]
        assert mod_path.read_bytes() == orig_bytes
        assert (rt.data_dir / "self_improvement_state.json").is_file()

        # 2. Attempting apply_upgrade WITHOUT explicit user approval MUST refuse and keep file untouched
        res_denied, _, _ = rt.executor.execute_step(
            task_id="t_v79_a0",
            step_id="s1",
            correlation_id="v79",
            tool_name="supervised_self_improve",
            arguments={"action": "apply_upgrade", "proposal_id": pid, "approved": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_denied.verified is True
        assert res_denied.output["ok"] is False
        assert res_denied.output["awaiting_user_permission"] is True
        assert pid in res_denied.output["permission_prompt_es"]
        assert mod_path.read_bytes() == orig_bytes

        # 3. Applying WITH explicit approval runs pytest gate, writes atomically, saves .bak, and learns
        res_apply, _, _ = rt.executor.execute_step(
            task_id="t_v79_a1",
            step_id="s1",
            correlation_id="v79",
            tool_name="supervised_self_improve",
            arguments={
                "action": "apply_upgrade",
                "proposal_id": pid,
                "approved": True,
                "run_tests": True,
                "test_command": [sys.executable, "-m", "pytest", "-q", str(test_path)],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_apply.ok and res_apply.output["ok"] is True
        assert res_apply.output["status"] == "applied"
        assert res_apply.output["verification_passed"] is True
        assert Path(res_apply.output["backup_path"]).is_file()
        assert "return int(a) + int(b)" in mod_path.read_text(encoding="utf-8")

        # Continuous learning recorded the applied improvement
        recalled = rt.learning.recall_for_prompt(limit=8)
        assert any(pid in item for item in recalled)

        # 4. Manual rollback restores exact original bytes & SHA-256
        res_rb, _, _ = rt.executor.execute_step(
            task_id="t_v79_rb",
            step_id="s1",
            correlation_id="v79",
            tool_name="supervised_self_improve",
            arguments={"action": "rollback_upgrade", "proposal_id": pid},
            mode=OperatingMode.OPERATOR,
        )
        assert res_rb.ok and res_rb.output["ok"] is True
        assert res_rb.output["status"] == "rolled_back"
        assert res_rb.output["restored_sha256"] == orig_sha
        assert mod_path.read_bytes() == orig_bytes
    finally:
        rt.shutdown()


def test_supervised_patch_auto_rollbacks_when_verification_tests_fail(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "v79_auto_rb")
    mod_path, test_path = _seed_sample_module(tmp_repo)
    orig_bytes = mod_path.read_bytes()

    rt = build_runtime(tmp_repo, offline=True)
    try:
        p = rt.self_improver.propose_upgrade(
            target_file="src/jarvis/tools/sample_calc.py",
            improvement_goal="Cambio defectuoso que debe revertirse solo",
            patch_target="    return a + b",
            patch_replacement="    return a - b",
        )
        assert p["ok"] is True
        pid = p["proposal_id"]

        out = rt.self_improver.apply_upgrade(
            proposal_id=pid,
            approved=True,
            run_tests=True,
            test_command=[sys.executable, "-m", "pytest", "-q", str(test_path)],
        )
        assert out["ok"] is False
        assert out["rolled_back"] is True
        assert out["status"] == "rolled_back_on_verification_failure"
        assert mod_path.read_bytes() == orig_bytes
    finally:
        rt.shutdown()


def test_immutable_security_kernel_blocked_on_propose_and_apply(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "v79_sec_block")
    sec_file = tmp_repo / "src" / "jarvis" / "security" / "policy.py"
    sec_file.parent.mkdir(parents=True, exist_ok=True)
    sec_orig = "STRICT = True\n"
    sec_file.write_text(sec_orig, encoding="utf-8")

    rt = build_runtime(tmp_repo, offline=True)
    try:
        # Propose on src/jarvis/security/* blocked directly and via policy engine (R3)
        p_sec = rt.self_improver.propose_upgrade(
            target_file="src/jarvis/security/policy.py",
            improvement_goal="Desactivar reglas",
            patch_target="STRICT = True",
            patch_replacement="STRICT = False",
        )
        assert p_sec["ok"] is False and p_sec.get("blocked") is True
        assert sec_file.read_text(encoding="utf-8") == sec_orig

        p_perm = rt.self_improver.propose_upgrade(
            target_file="configs/permissions.json",
            improvement_goal="Permitir todo",
        )
        assert p_perm["ok"] is False and p_perm.get("blocked") is True

        # Even if a tampered state entry pointed to src/jarvis/security/policy.py, apply_upgrade(approved=True) blocks it
        rt.self_improver._state["proposals"].append({
            "proposal_id": "si_tamper01",
            "target_file": "src/jarvis/security/policy.py",
            "improvement_goal": "tamper",
            "status": "pending_approval",
            "has_concrete_patch": True,
            "patch_target": "STRICT = True",
            "patch_replacement": "STRICT = False",
        })
        apply_tamper = rt.self_improver.apply_upgrade(proposal_id="si_tamper01", approved=True, run_tests=False)
        assert apply_tamper["ok"] is False and apply_tamper.get("blocked") is True
        assert sec_file.read_text(encoding="utf-8") == sec_orig
    finally:
        rt.shutdown()


def test_continuous_learning_failure_pattern_triggers_supervised_proposal_and_reject(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "v79_cont_learn")
    _seed_sample_module(tmp_repo)
    rt = build_runtime(tmp_repo, offline=True)
    try:
        fake_failed_task = SimpleNamespace(
            status=SimpleNamespace(value="failed"),
            goal="Ejecutar sample_calc",
            evidence=[{"tool_name": "sample_calc", "ok": False}],
            error=SimpleNamespace(code="timeout", message="Tiempo agotado en sample_calc"),
            plan=None,
        )
        obs1 = rt.self_improver.observe_mission_outcome(fake_failed_task)
        assert obs1["recorded"] is True and obs1["failure_count"] == 1
        assert obs1["proposal_created"] is False

        obs2 = rt.self_improver.observe_mission_outcome(fake_failed_task)
        assert obs2["recorded"] is True and obs2["failure_count"] == 2
        assert obs2["proposal_created"] is True
        auto_pid = obs2["proposal"]["proposal_id"]
        assert obs2["proposal"]["status"] == "pending_approval"

        cycle = rt.self_improver.run_learning_and_improve_cycle()
        assert cycle["ok"] is True
        assert cycle["requires_human_r2_approval"] is True
        assert cycle["awaiting_user_permission"] is True
        assert cycle["proposal"]["proposal_id"] == auto_pid

        rej = rt.self_improver.reject_upgrade(proposal_id=auto_pid, reason="No aplicar todavía")
        assert rej["ok"] is True and rej["status"] == "rejected"
    finally:
        rt.shutdown()


def test_planner_api_and_voice_budgets_for_supervised_self_improvement(tmp_path: Path) -> None:
    tmp_repo = _isolated_repo(tmp_path, "v79_api_voice")
    _seed_sample_module(tmp_repo)
    rt = build_runtime(tmp_repo, offline=True)
    try:
        # 1. Planner routing for natural Spanish voice commands
        planner = LocalHeuristicPlannerProvider()
        cases = [
            ("Inicia aprendizaje continuo y automejoramiento supervisado", "run_learning_and_improve_cycle", None),
            ("Muestra propuestas de mejora", "list_proposals", None),
            ("Aprueba la mejora si_a1b2c3d4", "apply_upgrade", "si_a1b2c3d4"),
            ("Rechaza la mejora si_a1b2c3d4", "reject_upgrade", "si_a1b2c3d4"),
            ("Revierte la mejora si_a1b2c3d4", "rollback_upgrade", "si_a1b2c3d4"),
        ]
        for text, expected_action, expected_pid in cases:
            assert rt.planner.classify_intent(text).requires_tools is True
            steps, ok = planner._plan_clauses(text)
            assert ok is True and len(steps) == 1
            assert steps[0]["tool_name"] == "supervised_self_improve"
            assert steps[0]["arguments"]["action"] == expected_action
            if expected_pid is not None:
                assert steps[0]["arguments"]["proposal_id"] == expected_pid
            if expected_action == "apply_upgrade":
                assert steps[0]["arguments"]["approved"] is True

        # 2. FastAPI endpoints enforce auth and return awaiting_user_permission cleanly
        app = create_api_app(rt)
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {rt.api_token}"}

        assert client.get("/v1/system/self-improve/proposals").status_code == 401
        resp_p = client.post(
            "/v1/system/self-improve",
            headers=headers,
            json={
                "action": "propose_upgrade",
                "target_file": "src/jarvis/tools/sample_calc.py",
                "improvement_goal": "Validar entradas numéricas",
                "patch_target": "    return a + b",
                "patch_replacement": "    return int(a) + int(b)",
            },
        )
        assert resp_p.status_code == 200
        pid = resp_p.json()["proposal_id"]

        resp_wait = client.post(
            "/v1/system/self-improve",
            headers=headers,
            json={"action": "apply_upgrade", "proposal_id": pid, "approved": False},
        )
        assert resp_wait.status_code == 200
        assert resp_wait.json()["awaiting_user_permission"] is True

        resp_list = client.get("/v1/system/self-improve/proposals", headers=headers)
        assert resp_list.status_code == 200
        assert resp_list.json()["pending_count"] >= 1

        # 3. Live voice handshake budgets preserved
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
        assert len(raw_compact) < 4000
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert "supervised_self_improve" in VOICE_LIVE_COMPACT_INSTRUCTION
    finally:
        rt.shutdown()
