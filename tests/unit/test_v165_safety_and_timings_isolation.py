"""Unit tests for v165 authorization hardening & desktop timings isolation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis.core.contracts import (
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolRequest,
    ToolSpec,
    UserRequest,
    VerificationResult,
)
from jarvis.core.orchestrator import (
    MissionOrchestrator,
    _explicitly_confirms_non_idempotent_resume,
    _is_explicit_resume_text,
)
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.desktop_timings import record_desktop_stage_timing
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    register_visual_agent_tools,
    reset_outbound_send_history,
)


class _CountingCaptureService:
    screen_enabled = True
    last_window_title = "WhatsApp - Google Chrome"

    def __init__(self) -> None:
        self.calls = 0

    def capture_screen(self, **_kw: Any) -> dict[str, Any]:
        self.calls += 1
        return {
            "ok": True,
            "jpeg_bytes": b"fake-jpeg",
            "width": 1920,
            "height": 1080,
            "window_title": "Gmail - Google Chrome",
            "screen_changed": True,
        }

    def is_window_excluded(self, _title: str) -> bool:
        return False


class _EmptySecrets:
    def get_secret(self, _key: str) -> str:
        return ""


def _build_visual_registry(tmp_path: Path) -> tuple[InMemoryToolRegistry, _CountingCaptureService]:
    capture = _CountingCaptureService()
    registry = InMemoryToolRegistry()
    register_visual_agent_tools(
        registry,
        capture_service=capture,  # type: ignore[arg-type]
        secrets=_EmptySecrets(),  # type: ignore[arg-type]
        event_bus=BoundedEventBus(),
        data_dir=tmp_path,
    )
    return registry, capture


def test_social_and_voice_note_tools_are_r2_irreversible_and_require_approval(tmp_path: Path) -> None:
    registry, _ = _build_visual_registry(tmp_path)
    policy = DeterministicPolicyEngine(
        sandbox=PathSandbox([tmp_path]),
        approvals=ApprovalManager(),
    )

    for tool_name, sample_args in (
        ("send_social_message", {"platform": "whatsapp", "message": "hola", "send": True}),
        ("send_whatsapp_voice_note", {"recipient": "Ana", "message": "hola", "send": True}),
    ):
        tool = registry.get(tool_name)
        assert tool is not None
        assert tool.spec.risk_level == RiskLevel.R2
        assert tool.spec.reversible is False

        decision = policy.evaluate(
            tool.spec,
            ToolRequest(
                task_id="t_v165",
                step_id="s1",
                correlation_id="corr_v165",
                tool_name=tool_name,
                arguments=sample_args,
            ),
            grant=None,
        )
        assert decision.allowed is False
        assert decision.requires_approval is True
        assert decision.risk_level == RiskLevel.R2


def test_send_social_message_defaults_to_draft_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import jarvis.tools.visual_agent as va
    import jarvis.tools.windows_control as wc

    registry, _ = _build_visual_registry(tmp_path)
    tool = registry.get("send_social_message")
    assert tool is not None

    reset_outbound_send_history()
    typed: list[str] = []
    keys: list[str] = []
    monkeypatch.setattr(va, "get_foreground_window_title", lambda: "WhatsApp - Google Chrome")
    monkeypatch.setattr(va, "get_foreground_hwnd", lambda: 101)
    monkeypatch.setattr(va, "verify_foreground_hwnd", lambda h: h == 101)
    monkeypatch.setattr(wc, "get_monitor_rect_for_hwnd", lambda _h: {})
    monkeypatch.setattr(va, "_snapshot_foreground_uia_controls", lambda *a, **kw: [{"name": "Para", "value": "Ana"}])
    monkeypatch.setattr(va, "send_unicode_text", lambda txt: typed.append(txt) or len(txt.encode("utf-16-le")))
    monkeypatch.setattr(va, "send_vk_combo", lambda combo: keys.append(combo) or True)

    try:
        dry_default = tool.handler(
            {"platform": "whatsapp", "recipient": "Ana", "message": "borrador", "dry_run": True}
        )
        assert dry_default["ok"] is True
        assert dry_default["sent"] is False

        live_default = tool.handler(
            {"platform": "active", "recipient": "Ana", "message": "hola draft", "dry_run": False}
        )
        assert live_default["ok"] is True
        assert live_default["sent"] is False
        assert typed == ["hola draft"]
        assert keys == []

        live_explicit = tool.handler(
            {
                "platform": "active",
                "recipient": "Ana",
                "message": "hola real",
                "send": True,
                "force_resend": True,
                "dry_run": False,
            }
        )
        assert live_explicit["ok"] is True
        assert live_explicit["sent"] is True
        assert keys == ["enter"]
    finally:
        reset_outbound_send_history()


def test_operate_screen_and_web_enforces_confirmation_gate_by_default(tmp_path: Path) -> None:
    registry, capture = _build_visual_registry(tmp_path)
    tool = registry.get("operate_screen_and_web")
    assert tool is not None

    # Default (enforce_confirmation_gate omitted) MUST pause irreversible goals
    paused = tool.handler(
        {
            "goal": "enviar correo a cliente@empresa.com",
            "dry_run": True,
            "speed": "turbo",
            "override_steps": [{"status": "completed", "action": "done", "thought": "No ejecutar."}],
        }
    )
    assert paused["ok"] is True
    assert paused["status"] == "awaiting_user_input"
    assert paused["blocker_type"] == "irreversible_confirmation"
    assert paused["steps_completed"] == 0
    assert capture.calls == 0

    # Low-risk goal still executes under default gate
    low_risk = tool.handler(
        {
            "goal": "leer correo de soporte",
            "dry_run": True,
            "speed": "turbo",
            "override_steps": [{"status": "completed", "action": "done", "thought": "OK."}],
        }
    )
    assert low_risk["ok"] is True
    assert low_risk["status"] == "completed"

    # Explicit user_confirmed=True executes under default gate
    confirmed = tool.handler(
        {
            "goal": "enviar correo a cliente@empresa.com",
            "dry_run": True,
            "speed": "turbo",
            "user_confirmed": True,
            "override_steps": [{"status": "completed", "action": "done", "thought": "Confirmado."}],
        }
    )
    assert confirmed["ok"] is True
    assert confirmed["status"] == "completed"

    # Explicit enforce_confirmation_gate=False still honored for internal non-destructive callers
    overridden = tool.handler(
        {
            "goal": "enviar correo a cliente@empresa.com",
            "dry_run": True,
            "speed": "turbo",
            "enforce_confirmation_gate": False,
            "override_steps": [{"status": "completed", "action": "done", "thought": "Override."}],
        }
    )
    assert overridden["ok"] is True
    assert overridden["status"] == "completed"


def _make_resume_orchestrator(tmp_path: Path, step_calls: list[str]) -> tuple[MissionOrchestrator, SQLiteMemoryStore]:
    store = SQLiteMemoryStore(tmp_path / "mem.db")
    reg = InMemoryToolRegistry()
    reg.register(
        ToolSpec(
            name="prepare_env",
            description="Prep idempotente",
            risk_level=RiskLevel.R0,
            side_effects=[],
            reversible=True,
            verification_strategy="ok",
        ),
        lambda _a: step_calls.append("s1") or {"ok": True},
        lambda _a, _o: VerificationResult(verified=True, strategy="ok"),
    )
    reg.register(
        ToolSpec(
            name="read_env",
            description="Lectura idempotente",
            risk_level=RiskLevel.R0,
            side_effects=[],
            reversible=True,
            verification_strategy="ok",
        ),
        lambda _a: step_calls.append("s2") or {"ok": True, "verified": True},
        lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="ok"),
    )
    reg.register(
        ToolSpec(
            name="mutating_step",
            description="Paso mutante",
            risk_level=RiskLevel.R1,
            side_effects=["mutation"],
            reversible=False,
            verification_strategy="ok",
        ),
        lambda _a: step_calls.append("s2") or {"ok": True, "verified": True},
        lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="ok"),
    )
    audit = AuditLog(tmp_path / "audit.jsonl")
    approvals = ApprovalManager(ttl_seconds=60)
    policy = DeterministicPolicyEngine(sandbox=PathSandbox([tmp_path]), approvals=approvals)
    bus = BoundedEventBus()
    metrics = MetricsRegistry()
    locks = ResourceLockManager()
    executor = SafeToolExecutor(
        registry=reg,
        policy=policy,
        locks=locks,
        audit=audit,
        event_bus=bus,
        metrics=metrics,
    )
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=True,
        allow_cloud_for_private=False,
    )
    planner = CognitivePlanner(router, reg)
    orch = MissionOrchestrator(
        session=SessionState(mode=OperatingMode.OPERATOR),
        router=router,
        planner=planner,
        executor=executor,
        event_bus=bus,
        store=store,
        task_persister=store.save_task,
    )
    return orch, store


def _seed_interrupted_task(
    store: SQLiteMemoryStore,
    *,
    step2_idempotent: bool,
    step2_tool: str = "mutating_step",
) -> TaskState:
    task = TaskState(
        task_id="task_v165_resume",
        correlation_id="corr_v165",
        source="gui",
        scope="workspace",
        goal="Ejecutar paso pendiente",
        mode=OperatingMode.OPERATOR,
        status=TaskStatus.INTERRUPTED,
        plan=Plan(
            task_id="task_v165_resume",
            goal="Ejecutar paso pendiente",
            steps=[
                PlanStep(step_id="s1", title="Prep", tool_name="prepare_env", idempotent=True),
                PlanStep(
                    step_id="s2",
                    title="Paso 2",
                    tool_name=step2_tool,
                    depends_on=["s1"],
                    idempotent=step2_idempotent,
                ),
            ],
        ),
        completed_steps=["s1"],
    )
    store.save_task(task)
    return task


def test_explicit_resume_confirmation_helpers() -> None:
    assert _is_explicit_resume_text("Reanuda la operación.") is True
    assert _explicitly_confirms_non_idempotent_resume("Reanuda la operación.") is False
    assert _explicitly_confirms_non_idempotent_resume("Continúa") is False
    assert _explicitly_confirms_non_idempotent_resume("Reanuda sin repetir") is False
    assert _explicitly_confirms_non_idempotent_resume("No confirmes, continúa") is False

    for phrase in (
        "Igual continúa",
        "Confirmo, reanuda la operación",
        "Reanuda y repite",
        "Reanuda y reintenta",
    ):
        assert _is_explicit_resume_text(phrase) is True, phrase
        assert _explicitly_confirms_non_idempotent_resume(phrase) is True, phrase


def test_bare_resume_blocks_non_idempotent_until_explicitly_confirmed(tmp_path: Path) -> None:
    calls: list[str] = []
    orch, store = _make_resume_orchestrator(tmp_path, calls)
    _seed_interrupted_task(store, step2_idempotent=False)

    blocked = orch.run_mission(UserRequest(text="Reanuda la operación.", source="gui"))
    assert blocked.task_id == "task_v165_resume"
    assert blocked.status == TaskStatus.INTERRUPTED
    assert blocked.error is not None
    assert blocked.error.code == "CONFIRM_NON_IDEMPOTENT_REQUIRED"
    assert calls == []

    negated = orch._handle_explicit_resume_request(
        UserRequest(text="Reanuda sin repetir", source="gui"),
        0.0,
    )
    assert negated.status == TaskStatus.INTERRUPTED
    assert negated.error is not None
    assert negated.error.code == "CONFIRM_NON_IDEMPOTENT_REQUIRED"
    assert calls == []

    resumed = orch.run_mission(UserRequest(text="Confirmo, reanuda la operación", source="gui"))
    assert resumed.task_id == "task_v165_resume"
    assert resumed.status == TaskStatus.SUCCEEDED
    assert calls == ["s2"]


def test_bare_resume_still_runs_idempotent_pending_steps(tmp_path: Path) -> None:
    calls: list[str] = []
    orch, store = _make_resume_orchestrator(tmp_path, calls)
    _seed_interrupted_task(store, step2_idempotent=True, step2_tool="read_env")

    resumed = orch.run_mission(UserRequest(text="Continúa", source="gui"))
    assert resumed.task_id == "task_v165_resume"
    assert resumed.status == TaskStatus.SUCCEEDED
    assert calls == ["s2"]


def test_desktop_timings_skips_default_log_under_pytest_and_honors_explicit_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NOVA_DESKTOP_TIMINGS_LOG", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_v165::case")

    default_log = tmp_path / "logs" / "desktop_timings.jsonl"
    rec = record_desktop_stage_timing(
        session_id="sess_skip",
        step=1,
        action="click",
        status="ok",
        stages_ms={"input": 10.0, "model": 20.0},
    )
    assert rec["total_ms"] == 30.0
    assert not default_log.exists()

    # Explicit env override still writes under pytest
    env_log = tmp_path / "custom" / "env_timings.jsonl"
    monkeypatch.setenv("NOVA_DESKTOP_TIMINGS_LOG", str(env_log))
    record_desktop_stage_timing(
        session_id="sess_env",
        step=1,
        action="click",
        status="ok",
        stages_ms={"input": 5.0},
    )
    assert env_log.is_file()
    rows = [json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["session_id"] == "sess_env"

    # Explicit log_path still writes under pytest even without env var
    monkeypatch.delenv("NOVA_DESKTOP_TIMINGS_LOG", raising=False)
    arg_log = tmp_path / "custom" / "arg_timings.jsonl"
    record_desktop_stage_timing(
        session_id="sess_arg",
        step=1,
        action="click",
        status="ok",
        stages_ms={"action": 7.0},
        log_path=arg_log,
    )
    assert arg_log.is_file()
    assert not default_log.exists()

    # Outside pytest, default log writes normally
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    record_desktop_stage_timing(
        session_id="sess_live",
        step=1,
        action="click",
        status="ok",
        stages_ms={"action": 9.0},
    )
    assert default_log.is_file()
