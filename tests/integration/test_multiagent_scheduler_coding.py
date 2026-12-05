from __future__ import annotations

import time
from pathlib import Path

import pytest

from jarvis.agents.supervisor import SupervisorAgent
from jarvis.automation.scheduler import PersistentScheduler
from jarvis.core.contracts import OperatingMode
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.coding import register_coding_tools
from jarvis.tools.hardware import collect_real_hardware_telemetry
from jarvis.tools.registry import InMemoryToolRegistry


def test_scenario_s1_coding_assistant_diagnoses_patches_and_passes_tests(tmp_path: Path) -> None:
    proj = tmp_path / "mini_proj"
    proj.mkdir()
    src_file = proj / "calc.py"
    src_file.write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    test_file = proj / "test_calc.py"
    test_file.write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")

    sb = PathSandbox(allowed_roots=[tmp_path])
    reg = InMemoryToolRegistry()
    register_coding_tools(reg, sandbox=sb, versions_dir=tmp_path / "versions")
    bus = BoundedEventBus()
    exe = SafeToolExecutor(
        registry=reg,
        policy=DeterministicPolicyEngine(sandbox=sb, approvals=ApprovalManager()),
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=bus,
        metrics=MetricsRegistry(),
    )
    sup = SupervisorAgent(executor=exe, locks=ResourceLockManager(), event_bus=bus)

    # Security check MUST prevent coding specialist from calling unauthorized system tools
    with pytest.raises(PermissionError):
        sup.delegate_action(
            role="coding", task_id="t1", step_id="s0", correlation_id="c1",
            tool_name="terminate_process", arguments={}, mode=OperatingMode.OPERATOR,
        )

    # 1. Reproduce failure
    r_fail, _, _ = sup.delegate_action(
        role="coding", task_id="t1", step_id="s1", correlation_id="c1",
        tool_name="run_code_checks", arguments={"repo_path": str(proj), "target": str(test_file)},
        mode=OperatingMode.OPERATOR,
    )
    assert r_fail.output["passed"] is False

    # 2. Apply minimal reversible diff
    r_patch, _, _ = sup.delegate_action(
        role="coding", task_id="t1", step_id="s2", correlation_id="c1",
        tool_name="patch_file_diff",
        arguments={"path": str(src_file), "target": "return a - b", "replacement": "return a + b"},
        mode=OperatingMode.OPERATOR,
    )
    assert r_patch.ok and r_patch.verified and "-    return a - b" in r_patch.output["diff"]

    # 3. Verify tests pass after patch
    r_pass, _, _ = sup.delegate_action(
        role="coding", task_id="t1", step_id="s3", correlation_id="c1",
        tool_name="run_code_checks", arguments={"repo_path": str(proj), "target": str(test_file)},
        mode=OperatingMode.OPERATOR,
    )
    assert r_pass.output["passed"] is True and r_pass.output["exit_code"] == 0


def test_scenario_s5_scheduler_health_rule_and_no_duplicates_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "sched.db"
    store = SQLiteMemoryStore(db)
    bus = BoundedEventBus()
    alerts: list[dict] = []
    bus.subscribe("notification.", lambda _t, p: alerts.append(p))

    try:
        def eval_disk_rule(payload: dict) -> dict | None:
            # First test simulated low-disk threshold, or real hardware check
            free_gb = payload.get("simulated_free_gb")
            if free_gb is None:
                hw = collect_real_hardware_telemetry()
                free_gb = hw["disk_c"]["free_gb"]
            min_gb = float(payload.get("min_free_gb", 5.0))
            if free_gb < min_gb:
                return {"severity": "critical", "free_gb": free_gb, "min_free_gb": min_gb, "action": "solo_avisar"}
            return None

        sched = PersistentScheduler(store=store, event_bus=bus, rule_evaluator=eval_disk_rule)
        jid = sched.schedule_job(
            name="Alerta disco bajo",
            kind="health_rule",
            payload={"min_free_gb": 10.0, "simulated_free_gb": 2.5},
            delay_seconds=0.0,
        )
        now = time.time() + 1.0
        runs1 = sched.run_pending(now_ts=now)
        assert len(runs1) == 1
        assert len(alerts) == 1 and alerts[0]["severity"] == "critical"

        # Restart simulation: re-running pending must NOT duplicate the fired job!
        sched2 = PersistentScheduler(store=store, event_bus=bus, rule_evaluator=eval_disk_rule)
        runs2 = sched2.run_pending(now_ts=now + 1.0)
        assert len(runs2) == 0

        # Real disk telemetry works and can be disabled cleanly
        jid2 = sched2.schedule_job(name="Real check", kind="health_rule", payload={"min_free_gb": 1.0})
        assert sched2.set_enabled(jid2, False) is True
        assert sched2.delete_job(jid) is True
    finally:
        store.close()
