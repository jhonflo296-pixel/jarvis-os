from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.core.contracts import (
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    ToolRequest,
    ToolSpec,
)
from jarvis.core.state import BoundedEventBus
from jarvis.observability.logging import redact_dict, redact_secrets
from jarvis.security.approvals import ApprovalManager
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox, SandboxViolation


def test_plan_dag_rejects_cycles() -> None:
    s1 = PlanStep(step_id="s1", title="A", depends_on=["s2"])
    s2 = PlanStep(step_id="s2", title="B", depends_on=["s1"])
    with pytest.raises(ValueError, match="Ciclo detectado"):
        Plan(task_id="t1", goal="ciclo", steps=[s1, s2])


def test_plan_dag_accepts_valid_dependencies() -> None:
    s1 = PlanStep(step_id="s1", title="Leer")
    s2 = PlanStep(step_id="s2", title="Escribir", depends_on=["s1"])
    p = Plan(task_id="t1", goal="valido", steps=[s1, s2])
    assert len(p.steps) == 2


def test_bounded_event_bus_dedupe_and_isolation() -> None:
    bus = BoundedEventBus(max_queue=4, dedupe_window_s=1.0)
    seen: list[str] = []

    def bad_cb(_t: str, _p: dict) -> None:
        raise RuntimeError("boom")

    def good_cb(t: str, _p: dict) -> None:
        seen.append(t)

    bus.subscribe("task.", bad_cb)
    bus.subscribe("task.", good_cb)

    assert bus.publish("task.started", {"id": 1}, dedupe_key="k1") is True
    assert bus.publish("task.started", {"id": 1}, dedupe_key="k1") is False
    assert seen == ["task.started"]


def test_policy_modes_and_r2_approvals(tmp_path: Path) -> None:
    sandbox = PathSandbox(allowed_roots=[tmp_path])
    approvals = ApprovalManager(ttl_seconds=60)
    policy = DeterministicPolicyEngine(
        sandbox=sandbox,
        approvals=approvals,
        protected_processes={"lsass.exe", "explorer.exe"},
    )

    spec_r0 = ToolSpec(name="read_text", description="read", risk_level=RiskLevel.R0)
    spec_r1 = ToolSpec(name="write_text", description="write", risk_level=RiskLevel.R1)
    spec_r2 = ToolSpec(name="delete_file", description="delete", risk_level=RiskLevel.R2)

    req_r0 = ToolRequest(task_id="t1", step_id="s1", correlation_id="c1", tool_name="read_text", mode=OperatingMode.CONVERSATION)
    assert policy.evaluate(spec_r0, req_r0).allowed is True

    req_r1_conv = ToolRequest(task_id="t1", step_id="s2", correlation_id="c1", tool_name="write_text", arguments={"path": str(tmp_path / "a.txt")}, mode=OperatingMode.CONVERSATION)
    assert policy.evaluate(spec_r1, req_r1_conv).allowed is False

    req_r1_cop = req_r1_conv.model_copy(update={"mode": OperatingMode.COPILOT})
    dec_cop = policy.evaluate(spec_r1, req_r1_cop)
    assert dec_cop.allowed is False and dec_cop.requires_approval is True

    req_r2 = ToolRequest(task_id="t1", step_id="s3", correlation_id="c1", tool_name="delete_file", arguments={"path": str(tmp_path / "a.txt")}, mode=OperatingMode.OPERATOR)
    dec_r2 = policy.evaluate(spec_r2, req_r2)
    assert dec_r2.allowed is False and dec_r2.requires_approval is True
    apr_id = dec_r2.approval_request.approval_id  # type: ignore[union-attr]

    grant = approvals.decide(apr_id, approve=True)
    assert grant is not None
    req_r2_ok = req_r2.model_copy(update={"approval_id": apr_id})
    assert policy.evaluate(spec_r2, req_r2_ok, grant=grant).allowed is True


def test_secret_redaction() -> None:
    raw = "GEMINI_API_KEY=AIzaSyDummySecretValue1234567890 Bearer abcdefghijkl123456"
    red = redact_secrets(raw)
    assert "AIzaSy" not in red
    assert "abcdefghijkl" not in red
    clean = redact_dict({"api_key": "super_secret_123", "nested": {"msg": "x-goog-api-key=secret_xyz"}})
    assert clean["api_key"] == "[REDACTED]"
    assert "secret_xyz" not in clean["nested"]["msg"]


def test_sandbox_blocks_traversal_and_excluded(tmp_path: Path) -> None:
    allowed = tmp_path / "ws"
    allowed.mkdir()
    outside = tmp_path / "secret_outside"
    outside.mkdir()
    sb = PathSandbox(allowed_roots=[allowed], excluded_roots=[outside])
    assert sb.validate("ok.txt") == (allowed / "ok.txt").resolve()
    with pytest.raises(SandboxViolation):
        sb.validate(str(allowed / ".." / "secret_outside" / "pass.txt"))
