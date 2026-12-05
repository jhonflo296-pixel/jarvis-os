from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.browser import register_browser_tools
from jarvis.tools.files import register_file_tools
from jarvis.tools.hardware import register_hardware_tools
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows import register_windows_tools


def _make_exec(tmp_path: Path):
    sb = PathSandbox(allowed_roots=[tmp_path])
    approvals = ApprovalManager()
    policy = DeterministicPolicyEngine(
        sandbox=sb,
        approvals=approvals,
        protected_processes={"lsass.exe", "explorer.exe", "csrss.exe"},
    )
    reg = InMemoryToolRegistry()
    register_file_tools(reg, sandbox=sb, versions_dir=tmp_path / "versions")
    register_hardware_tools(reg)
    register_windows_tools(reg, allowed_applications=["notepad.exe", "python.exe"], protected_processes={"lsass.exe", "explorer.exe"})
    register_browser_tools(reg)

    exe = SafeToolExecutor(
        registry=reg,
        policy=policy,
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=BoundedEventBus(),
        metrics=MetricsRegistry(),
    )
    return exe, approvals


def test_file_write_versioning_read_and_sandbox_block(tmp_path: Path) -> None:
    exe, _apr = _make_exec(tmp_path)
    target = tmp_path / "nota.txt"

    res1, _, _ = exe.execute_step(
        task_id="t1", step_id="s1", correlation_id="c1",
        tool_name="write_text_file", arguments={"path": str(target), "content": "v1"},
        mode=OperatingMode.OPERATOR,
    )
    assert res1.ok and res1.verified

    res2, _, _ = exe.execute_step(
        task_id="t1", step_id="s2", correlation_id="c1",
        tool_name="write_text_file", arguments={"path": str(target), "content": "v2"},
        mode=OperatingMode.OPERATOR,
    )
    assert res2.ok and res2.output["backup_path"] is not None
    assert Path(res2.output["backup_path"]).read_text(encoding="utf-8") == "v1"

    # Out-of-sandbox traversal MUST be denied as R3
    res_bad, _, _ = exe.execute_step(
        task_id="t1", step_id="s3", correlation_id="c1",
        tool_name="read_text_file", arguments={"path": "C:\\Windows\\System32\\drivers\\etc\\hosts"},
        mode=OperatingMode.OPERATOR,
    )
    assert not res_bad.ok and res_bad.error is not None
    assert res_bad.error.context.get("risk_level") == RiskLevel.R3.value


def test_hardware_telemetry_returns_real_metrics_without_faking_temp(tmp_path: Path) -> None:
    exe, _apr = _make_exec(tmp_path)
    res, _, _ = exe.execute_step(
        task_id="t2", step_id="s1", correlation_id="c2",
        tool_name="get_hardware_telemetry", arguments={}, mode=OperatingMode.OPERATOR,
    )
    assert res.ok and res.verified
    assert res.output["ram"]["total_gb"] > 1.0
    assert "available" in res.output["temperatures"]


def test_open_app_and_terminate_controlled_process_with_r2_and_r3_blocks(tmp_path: Path) -> None:
    exe, approvals = _make_exec(tmp_path)

    # Spawn a harmless child python sleeper as our controlled target process
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        # Attempt terminate without R2 approval -> AWAITING_APPROVAL
        r_req, status, apr = exe.execute_step(
            task_id="t3", step_id="s1", correlation_id="c3",
            tool_name="terminate_process", arguments={"pid": child.pid, "process_name": "python.exe"},
            mode=OperatingMode.OPERATOR,
        )
        assert not r_req.ok and status is not None and apr is not None

        # Attempt terminate protected process -> deterministic R3 denial
        r_crit, _, _ = exe.execute_step(
            task_id="t3", step_id="s2", correlation_id="c3",
            tool_name="terminate_process", arguments={"pid": 4, "process_name": "lsass.exe"},
            mode=OperatingMode.OPERATOR,
        )
        assert not r_crit.ok and r_crit.error is not None
        assert r_crit.error.context.get("risk_level") == RiskLevel.R3.value

        # Approve and terminate the harmless child process with real PID verification
        grant = approvals.decide(apr.approval_id, approve=True)
        assert grant is not None
        r_ok, _, _ = exe.execute_step(
            task_id="t3", step_id="s1", correlation_id="c3",
            tool_name="terminate_process", arguments={"pid": child.pid, "process_name": "python.exe"},
            mode=OperatingMode.OPERATOR, approval_id=grant.approval_id,
        )
        assert r_ok.ok and r_ok.verified
    finally:
        if child.poll() is None:
            child.kill()


def test_open_real_notepad_if_windows_interactive(tmp_path: Path) -> None:
    if os.name != "nt":
        return
    exe, _apr = _make_exec(tmp_path)
    res, _, _ = exe.execute_step(
        task_id="t4", step_id="s1", correlation_id="c4",
        tool_name="open_application", arguments={"app": "notepad"},
        mode=OperatingMode.OPERATOR,
    )
    assert res.ok and res.verified
    pid = int(res.output["pid"])
    # Clean up spawned notepad immediately
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
