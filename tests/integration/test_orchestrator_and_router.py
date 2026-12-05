from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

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
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor, reconcile_interrupted_tasks
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


class FlakyCloudProvider:
    name = "flaky_cloud"
    kind = "cloud"

    def __init__(self) -> None:
        self.calls = 0

    def is_available(self) -> bool:
        return True

    def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {"ok": False, "error": "HTTP 503 overloaded"}


def _build_test_orchestrator(tmp_path: Path, offline_only: bool = False):
    sb = PathSandbox(allowed_roots=[tmp_path])
    approvals = ApprovalManager(ttl_seconds=60)
    policy = DeterministicPolicyEngine(sandbox=sb, approvals=approvals)
    registry = InMemoryToolRegistry()
    locks = ResourceLockManager()
    audit = AuditLog()
    bus = BoundedEventBus()
    metrics = MetricsRegistry()
    executor = SafeToolExecutor(
        registry=registry, policy=policy, locks=locks, audit=audit, event_bus=bus, metrics=metrics
    )
    flaky = FlakyCloudProvider()
    local = LocalHeuristicPlannerProvider()
    router = ModelRouter(
        {"flaky_cloud": flaky, "local_offline": local},
        priority=["flaky_cloud", "local_offline"],
        offline_only=offline_only,
        allow_cloud_for_private=False,
        failure_threshold=2,
        cooldown_seconds=60.0,
    )
    planner = CognitivePlanner(router, registry)
    session = SessionState(mode=OperatingMode.OPERATOR)
    orch = MissionOrchestrator(
        session=session, router=router, planner=planner, executor=executor, event_bus=bus
    )
    return orch, registry, approvals, router, flaky


def test_router_circuit_breaker_and_private_isolation(tmp_path: Path) -> None:
    _orch, _reg, _apr, router, flaky = _build_test_orchestrator(tmp_path, offline_only=False)

    # Private sensitivity MUST NEVER hit cloud provider
    res_priv = router.route_and_generate("dato privado", sensitivity=DataSensitivity.PRIVATE)
    assert res_priv["ok"] is True
    assert res_priv["provider"] == "local_offline"
    assert flaky.calls == 0

    # Workspace sensitivity hits flaky_cloud, trips circuit breaker after 2 failures, falls back cleanly
    res_ws = router.route_and_generate("hola", sensitivity=DataSensitivity.WORKSPACE)
    assert res_ws["ok"] is True
    assert res_ws["provider"] == "local_offline"
    assert router.circuit_status()["flaky_cloud"]["state"] == "open"


def test_orchestrator_verified_execution_and_approval_flow(tmp_path: Path) -> None:
    orch, reg, approvals, _router, _flaky = _build_test_orchestrator(tmp_path, offline_only=True)
    target = tmp_path / "doc.txt"

    def write_h(args: dict[str, Any]) -> dict[str, Any]:
        p = Path(args["path"])
        p.write_text(args["content"], encoding="utf-8")
        return {"path": str(p), "bytes": len(args["content"])}

    def write_v(args: dict[str, Any], _out: Any) -> VerificationResult:
        p = Path(args["path"])
        ok = p.exists() and p.read_text(encoding="utf-8") == args["content"]
        return VerificationResult(verified=ok, strategy="file_readback", evidence={"exists": p.exists()})

    def del_h(args: dict[str, Any]) -> dict[str, Any]:
        Path(args["path"]).unlink()
        return {"deleted": args["path"]}

    def del_v(args: dict[str, Any], _out: Any) -> VerificationResult:
        exists = Path(args["path"]).exists()
        return VerificationResult(verified=not exists, strategy="file_absent", evidence={"exists": exists})

    reg.register(ToolSpec(name="write_text_file", description="write", risk_level=RiskLevel.R1), write_h, write_v)
    reg.register(ToolSpec(name="delete_file", description="delete", risk_level=RiskLevel.R2), del_h, del_v)

    t1 = orch.run_mission(UserRequest(text=f"crea archivo '{target}'"))
    assert t1.status == TaskStatus.SUCCEEDED
    assert t1.evidence[0]["verified"] is True

    t2 = orch.run_mission(UserRequest(text=f"elimina '{target}'"))
    assert t2.status == TaskStatus.AWAITING_APPROVAL
    assert target.exists()  # Not deleted without explicit approval

    grant = approvals.decide(t2.pending_approval.approval_id, approve=True)  # type: ignore[union-attr]
    assert grant is not None
    t2_done = orch.resume_with_approval(t2.task_id, grant.approval_id)
    assert t2_done is not None and t2_done.status == TaskStatus.SUCCEEDED
    assert not target.exists()


def test_stop_and_reconcile_interrupted(tmp_path: Path) -> None:
    orch, reg, _apr, _router, _flaky = _build_test_orchestrator(tmp_path, offline_only=True)
    # Test S6 STOP command
    t_running = TaskState(
        correlation_id="c99",
        source="cli",
        scope="workspace",
        goal="long task",
        status=TaskStatus.RUNNING,
    )
    orch.session.tasks[t_running.task_id] = t_running
    from jarvis.core.state import CancellationToken
    orch._tokens[t_running.task_id] = CancellationToken()

    stop_res = orch.stop_all()
    assert stop_res["stopped"] is True
    assert t_running.task_id in stop_res["cancelled_tasks"]
    assert orch.session.tasks[t_running.task_id].status == TaskStatus.CANCELLED

    # Test S12 Restart reconciliation does NOT auto-repeat external non-idempotent steps
    step_ext = PlanStep(step_id="s_ext", title="Enviar externo", tool_name="send_msg", idempotent=False)
    stuck = TaskState(
        correlation_id="c100",
        source="cli",
        scope="workspace",
        goal="externa",
        status=TaskStatus.RUNNING,
        plan=Plan(task_id="task_stuck", goal="externa", steps=[step_ext]),
    )
    report = reconcile_interrupted_tasks([stuck])
    assert stuck.status == TaskStatus.INTERRUPTED
    assert report[0]["safe_to_auto_resume"] is False
    assert "s_ext" in report[0]["requires_confirmation_for_steps"]


def test_resource_locks_prevent_concurrent_race(tmp_path: Path) -> None:
    orch, reg, _apr, _router, _flaky = _build_test_orchestrator(tmp_path, offline_only=True)
    counter_file = tmp_path / "counter.txt"
    counter_file.write_text("0", encoding="utf-8")

    def inc_h(args: dict[str, Any]) -> dict[str, Any]:
        p = Path(args["path"])
        val = int(p.read_text(encoding="utf-8"))
        time.sleep(0.02)
        p.write_text(str(val + 1), encoding="utf-8")
        return {"new_val": val + 1}

    reg.register(ToolSpec(name="inc", description="inc", risk_level=RiskLevel.R1), inc_h)

    errs: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            res, _, _ = orch.executor.execute_step(
                task_id=f"t{idx}",
                step_id="s1",
                correlation_id=f"c{idx}",
                tool_name="inc",
                arguments={"path": str(counter_file)},
                mode=OperatingMode.OPERATOR,
                resource_key=str(counter_file),
            )
            assert res.ok
        except Exception as e:
            errs.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs
    assert counter_file.read_text(encoding="utf-8") == "6"
