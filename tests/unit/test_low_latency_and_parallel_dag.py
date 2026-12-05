from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from jarvis.app import build_runtime
from jarvis.core.contracts import (
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskStatus,
    ToolSpec,
    UserRequest,
)
from jarvis.core.orchestrator import MissionOrchestrator
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.hardware import collect_fast_world_facts, collect_real_hardware_telemetry
from jarvis.tools.registry import InMemoryToolRegistry


def test_fast_world_facts_and_cached_hardware_telemetry_speed() -> None:
    t0 = time.perf_counter()
    fast = collect_fast_world_facts()
    fast_ms = (time.perf_counter() - t0) * 1000.0
    assert fast_ms < 50.0
    assert "ram_used_pct" in fast and "disk_free_gb" in fast

    # Warm static hardware cache once, then measure warm call latency (<50 ms)
    _ = collect_real_hardware_telemetry()
    t1 = time.perf_counter()
    warm = collect_real_hardware_telemetry()
    warm_ms = (time.perf_counter() - t1) * 1000.0
    assert warm_ms < 50.0
    assert warm["cpu"]["name"] and "ram" in warm and "disk_c" in warm


def test_wave_parallel_dag_executes_independent_steps_concurrently(tmp_path: Path) -> None:
    sb = PathSandbox(allowed_roots=[tmp_path])
    reg = InMemoryToolRegistry()
    locks = ResourceLockManager()
    bus = BoundedEventBus()
    exe = SafeToolExecutor(
        registry=reg,
        policy=DeterministicPolicyEngine(sandbox=sb, approvals=ApprovalManager()),
        locks=locks,
        audit=AuditLog(),
        event_bus=bus,
        metrics=MetricsRegistry(),
    )
    order_log: list[str] = []

    def make_sleep_tool(tag: str):
        def _handler(_args: dict[str, Any]) -> dict[str, Any]:
            time.sleep(0.18)
            order_log.append(tag)
            return {"tag": tag}
        return _handler

    for tname in ("slow_a", "slow_b", "slow_c"):
        reg.register(ToolSpec(name=tname, description=tname, risk_level=RiskLevel.R0), make_sleep_tool(tname))
    reg.register(
        ToolSpec(name="final_merge", description="merge", risk_level=RiskLevel.R0),
        lambda _a: (order_log.append("final_merge") or {"merged": list(order_log)}),
    )

    class StaticDagPlanner(CognitivePlanner):
        def build_plan(self, task_id: str, goal: str, context: dict[str, Any], **_kw: Any) -> Plan:
            return Plan(
                task_id=task_id,
                goal=goal,
                steps=[
                    PlanStep(step_id="s1", title="A", tool_name="slow_a"),
                    PlanStep(step_id="s2", title="B", tool_name="slow_b"),
                    PlanStep(step_id="s3", title="C", tool_name="slow_c"),
                    PlanStep(step_id="s4", title="Merge", tool_name="final_merge", depends_on=["s1", "s2", "s3"]),
                ],
            )

    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    orch = MissionOrchestrator(
        session=SessionState(mode=OperatingMode.OPERATOR),
        router=router,
        planner=StaticDagPlanner(router, reg),
        executor=exe,
        event_bus=bus,
    )
    try:
        t0 = time.perf_counter()
        task = orch.run_mission(UserRequest(text="abre flujo paralelo"))
        elapsed = time.perf_counter() - t0
        assert task.status == TaskStatus.SUCCEEDED
        assert len(task.completed_steps) == 4
        assert order_log[-1] == "final_merge"
        # 3 * 0.18s sequentially would exceed 0.54s; parallel wave finishes around ~0.18-0.28s
        assert elapsed < 0.42
    finally:
        orch.shutdown()


def test_compound_fast_path_and_execute_parallel_batch_tool(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_fast_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=False)
    try:
        class SpyCloudProvider:
            name = "gemini"
            kind = "cloud"

            def __init__(self) -> None:
                self.calls = 0

            def is_available(self) -> bool:
                return True

            def generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                self.calls += 1
                return {"ok": False, "error": "should_not_be_called_by_fast_path"}

        spy = SpyCloudProvider()
        rt.router.providers["gemini"] = spy
        # Warm static hardware cache once before measuring fast compound turn
        _ = collect_real_hardware_telemetry()

        t0 = time.perf_counter()
        task = rt.orchestrator.run_mission(
            UserRequest(text="Consulta el estado del hardware y además dime en qué pestaña estoy ahora")
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert task.status == TaskStatus.SUCCEEDED
        assert len(task.completed_steps) == 2
        assert spy.calls == 0
        assert elapsed_ms < 120.0

        # Batch tool execution runs steps concurrently and blocks recursion
        r_batch, _, _ = rt.executor.execute_step(
            task_id="t_batch",
            step_id="s1",
            correlation_id="c_batch",
            tool_name="execute_parallel_batch",
            arguments={
                "steps": [
                    {"tool_name": "get_hardware_telemetry", "arguments": {}, "label": "hw"},
                    {"tool_name": "get_instant_active_tab", "arguments": {"title_override": "Binance - Google Chrome"}, "label": "tab"},
                    {"tool_name": "list_processes", "arguments": {}, "label": "procs"},
                ]
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_batch.ok and r_batch.verified
        assert r_batch.output["succeeded"] == 3 and r_batch.output["speedup_factor"] >= 1.0

        r_rec, _, _ = rt.executor.execute_step(
            task_id="t_batch_rec",
            step_id="s1",
            correlation_id="c_batch_rec",
            tool_name="execute_parallel_batch",
            arguments={"steps": [{"tool_name": "execute_parallel_batch", "arguments": {}}]},
            mode=OperatingMode.OPERATOR,
        )
        assert not r_rec.ok and "recursión bloqueada" in r_rec.output["results"][0]["error"]
    finally:
        rt.shutdown()
