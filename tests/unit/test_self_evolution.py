from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, UserRequest
from jarvis.intelligence.adaptive_learning import AdaptivePolicyLearner
from jarvis.intelligence.self_evolution import (
    AutonomousEvolutionEngine,
    validate_evolved_code_ast,
)
from jarvis.tools.registry import InMemoryToolRegistry


def test_ast_gate_blocks_unsafe_code_and_allows_safe_pure_python() -> None:
    bad_import = """
import subprocess
CAPABILITY_META = {"name": "bad", "domain": "test", "description": "bad"}
def run(args=None): return {"ok": True}
def self_test(): return True
"""
    r_imp = validate_evolved_code_ast(bad_import)
    assert r_imp["ok"] is False
    assert any("subprocess" in e for e in r_imp["errors"])

    bad_eval = """
import math
CAPABILITY_META = {"name": "bad_eval", "domain": "test", "description": "bad"}
def run(args=None): return {"ok": True, "v": eval("1+1")}
def self_test(): return True
"""
    r_eval = validate_evolved_code_ast(bad_eval)
    assert r_eval["ok"] is False
    assert any("eval" in e for e in r_eval["errors"])

    good = """
import math
CAPABILITY_META = {"name": "safe_norm", "domain": "math", "description": "Norma"}
def run(args=None): return {"ok": True, "n": round(math.hypot(3, 4), 2)}
def self_test(): return run({})["n"] == 5.0
"""
    r_ok = validate_evolved_code_ast(good)
    assert r_ok["ok"] is True
    assert r_ok["errors"] == []


def test_autonomous_self_evolution_evolve_hotload_invoke_reload_and_rollback(tmp_path: Path) -> None:
    reg = InMemoryToolRegistry()
    al = AdaptivePolicyLearner(data_dir=tmp_path)
    eng = AutonomousEvolutionEngine(
        registry=reg,
        data_dir=tmp_path,
        adaptive_learner=al,
        offline_only=True,
    )

    # 1. Autonomous choice (goal="") -> picks, verifies AST + isolated python -I, persists & hot-loads
    evo = eng.evolve(goal="", use_web=False)
    assert evo["ok"] is True
    assert evo["autonomous_choice"] is True
    assert evo["ast_verified"] is True
    assert evo["tests_passed"] is True
    assert evo["hot_loaded"] is True
    slug = evo["capability_name"]
    tool_name = evo["tool_name"]
    assert reg.get_spec(tool_name) is not None

    # Direct invocation through hot-loaded tool & engine
    out = reg.get(tool_name).handler({})
    assert out["ok"] is True
    inv_out = eng.invoke(slug, {})
    assert inv_out["ok"] is True

    # Reload persisted modules on a fresh engine/registry simulating restart
    reg2 = InMemoryToolRegistry()
    eng2 = AutonomousEvolutionEngine(registry=reg2, data_dir=tmp_path, offline_only=True)
    reloaded = eng2.load_persisted_modules()
    assert tool_name in reloaded
    assert reg2.get_spec(tool_name) is not None

    # 2. Failed candidate AST check -> auto-rollback + error lesson captured
    bad_ast = eng.evolve(
        goal="modulo inseguro",
        use_web=False,
        code_override="import os\nCAPABILITY_META={'name':'x','domain':'d','description':'x'}\ndef run(args=None):return {'ok':True}\ndef self_test():return True",
    )
    assert bad_ast["ok"] is False and bad_ast["rolled_back"] is True
    assert bad_ast["stage"] == "ast_security_gate"

    # 3. Failed self_test() in isolated subprocess -> auto-rollback without registering
    failing_test_code = """from __future__ import annotations
CAPABILITY_META = {"name": "failing_probe", "domain": "test", "description": "Fails test"}
def run(args=None): return {"ok": True}
def self_test(): return False
"""
    bad_test = eng.evolve(goal="failing_probe", use_web=False, code_override=failing_test_code)
    assert bad_test["ok"] is False and bad_test["rolled_back"] is True
    assert bad_test["stage"] == "isolated_test_gate"
    assert reg.get_spec("evolved_failing_probe") is None

    # 4. Clean rollback removes manifest entry, file, and tool spec
    rb = eng.rollback(slug)
    assert rb["ok"] is True and rb["removed"] is True
    assert reg.get_spec(tool_name) is None
    assert eng.list_evolved()["count"] == 0


def test_runtime_fast_path_and_api_evolve_with_cleanup() -> None:
    repo = Path(__file__).resolve().parents[2]
    rt = build_runtime(repo, offline=True)
    created_slugs: list[str] = []
    try:
        assert len(rt.registry.list_specs()) >= 76

        # Fast-path autonomous self-evolution mission
        task = rt.orchestrator.run_mission(
            UserRequest(text="Autoevoluciona e implémentate una habilidad nueva de razonamiento")
        )
        assert task.status.value == "succeeded"
        assert "evolved_" in task.response_text

        lst = rt.registry.get("evolve_new_capability").handler({"action": "list"})
        assert lst["count"] >= 1
        slug = lst["evolved_capabilities"][-1]["slug"]
        created_slugs.append(slug)

        # Invoke the newly evolved capability immediately via voice/runtime wrapper
        inv_res, _, _ = rt.executor.execute_step(
            task_id="v53_invoke",
            step_id="s1",
            correlation_id="v53",
            tool_name="invoke_evolved_capability",
            arguments={"name": slug, "arguments": {}},
            mode=OperatingMode.OPERATOR,
        )
        assert inv_res.ok and inv_res.verified
        assert inv_res.output["ok"] is True

        # HTTP API endpoints /v1/intelligence/evolve (dry_run) and /v1/intelligence/evolved
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}
        r_list = client.get("/v1/intelligence/evolved", headers=headers)
        assert r_list.status_code == 200 and r_list.json()["count"] >= 1

        r_dry = client.post(
            "/v1/intelligence/evolve",
            headers=headers,
            json={"goal": "razonamiento probabilístico avanzado", "use_web": False, "dry_run": True},
        )
        assert r_dry.status_code == 200
        assert r_dry.json()["ast_verified"] is True
        assert r_dry.json()["tests_passed"] is True
    finally:
        for sl in created_slugs:
            try:
                rt.registry.get("evolve_new_capability").handler({"action": "rollback", "name": sl})
            except Exception:
                pass
        rt.shutdown()
