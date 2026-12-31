from __future__ import annotations

import asyncio
import inspect
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jarvis.core.contracts import (
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskStatus,
    ToolSpec,
    UserRequest,
    VerificationResult,
)
from jarvis.core.orchestrator import MissionOrchestrator
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
)


class _StubConvRouter(ModelRouter):
    def __init__(self, reply_text: str = "La capital de Francia es París.") -> None:
        super().__init__({}, priority=[], offline_only=True)
        self.reply_text = reply_text

    def route_and_generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "text": self.reply_text}


class _FixedPlanPlanner(CognitivePlanner):
    def __init__(self, router: ModelRouter, registry: InMemoryToolRegistry, steps: list[PlanStep]) -> None:
        super().__init__(router, registry)
        self._fixed_steps = steps

    def try_fast_build_plan(self, task_id: str, goal: str) -> Plan | None:
        return None

    def build_plan(self, task_id: str, goal: str, context: dict[str, Any], **_kwargs: Any) -> Plan:
        return Plan(task_id=task_id, goal=goal, steps=[s.model_copy(deep=True) for s in self._fixed_steps])


def _make_orchestrator(
    tmp_path: Path,
    *,
    tools: list[tuple[ToolSpec, Any, Any]] | None = None,
    fixed_steps: list[PlanStep] | None = None,
    reply_text: str = "La capital de Francia es París.",
) -> tuple[MissionOrchestrator, list[dict[str, Any]], BoundedEventBus]:
    bus = BoundedEventBus()
    pill_events: list[dict[str, Any]] = []
    bus.subscribe("agent.task_pill", lambda _topic, payload: pill_events.append(dict(payload or {})))

    reg = InMemoryToolRegistry()
    for spec, handler, verifier in tools or []:
        reg.register(spec, handler, verifier=verifier)

    router = _StubConvRouter(reply_text=reply_text)
    planner: CognitivePlanner = (
        _FixedPlanPlanner(router, reg, fixed_steps)
        if fixed_steps is not None
        else CognitivePlanner(router, reg)
    )
    session = SessionState(mode=OperatingMode.OPERATOR)
    audit = AuditLog()
    approvals = ApprovalManager()
    policy = DeterministicPolicyEngine(sandbox=PathSandbox([tmp_path]), approvals=approvals)
    executor = SafeToolExecutor(
        registry=reg,
        policy=policy,
        locks=ResourceLockManager(),
        audit=audit,
        event_bus=bus,
        metrics=MetricsRegistry(),
    )
    orch = MissionOrchestrator(
        session=session,
        router=router,
        planner=planner,
        executor=executor,
        event_bus=bus,
    )
    return orch, pill_events, bus


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> None:
        self.events.append({"topic": topic, **(payload or {})})

    def subscribe(self, _topic: str, _cb: Any) -> int:
        return 1

    def unsubscribe(self, _sub_id: int) -> None:
        return None

    def pill_events(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("topic") == "agent.task_pill"]


def _wait_until(pred: Any, *, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def _make_stub_voice_bridge(
    tmp_path: Path,
    *,
    guide_handler: Any = None,
    desktop_handler: Any = None,
    visual_handler: Any = None,
) -> tuple[LiveVoiceBridge, _EventCollector]:
    bus = _EventCollector()
    reg = InMemoryToolRegistry()

    if guide_handler is not None:
        reg.register(
            ToolSpec(name="guide_on_screen", description="Guide", risk_level=RiskLevel.R0, parameters_schema={}),
            guide_handler,
        )
    if desktop_handler is not None:
        reg.register(
            ToolSpec(name="operate_desktop_app", description="Desktop app", risk_level=RiskLevel.R1, parameters_schema={}),
            desktop_handler,
        )
    if visual_handler is not None:
        reg.register(
            ToolSpec(name="operate_screen_and_web", description="Visual op", risk_level=RiskLevel.R1, parameters_schema={}),
            visual_handler,
        )

    voice = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    consent = ScreenShareConsent()
    consent.grant()
    capture = SimpleNamespace(screen_enabled=True, is_window_excluded=lambda _t: False)
    perc = SimpleNamespace(
        context_store=SimpleNamespace(paused=False),
        pause=lambda: None,
        emergency_stop=lambda: None,
        resume=lambda: None,
    )
    router = _StubConvRouter()
    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=bus,
        voice=voice,
        screen_consent=consent,
        perception=perc,
        capture=capture,
        router=SimpleNamespace(
            offline_only=True,
            allow_cloud_for_private=False,
            screen_cloud_allowed=lambda gen=None: consent.is_active(gen) and capture.screen_enabled,
            screen_share_generation=lambda: consent.generation,
            governor=None,
        ),
        persistent_permissions=SimpleNamespace(is_resource_enabled=lambda _r: True),
        orchestrator=SimpleNamespace(
            planner=CognitivePlanner(router, reg),
            stop_all=lambda _reason="": {"stopped": True},
        ),
        session=SimpleNamespace(mode=OperatingMode.OPERATOR),
        registry=reg,
        executor=SafeToolExecutor(
            registry=reg,
            policy=DeterministicPolicyEngine(sandbox=PathSandbox([tmp_path]), approvals=ApprovalManager()),
            locks=ResourceLockManager(),
            audit=AuditLog(),
            event_bus=bus,
            metrics=MetricsRegistry(),
        ),
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    bridge = LiveVoiceBridge(rt)
    return bridge, bus


# ---------------------------------------------------------------------------
# 1. Orchestrator Task Pill Events
# ---------------------------------------------------------------------------


def test_v105_pure_consultation_emits_running_query_and_verified_done(tmp_path: Path) -> None:
    orch, pills, _bus = _make_orchestrator(tmp_path, reply_text="París es la capital de Francia.")
    task = orch.run_mission(UserRequest(text="Solo responde: ¿cuál es la capital de Francia?", source="gui"))

    assert task.status == TaskStatus.SUCCEEDED
    assert len(pills) >= 2
    assert pills[0]["phase"] == "running"
    assert pills[0]["task_id"] == task.task_id
    assert pills[0]["kind"] == "query"
    assert pills[0]["status"] == "running"
    assert pills[0]["verified"] is None
    assert len(pills[0]["label"]) <= 44

    done = pills[-1]
    assert done["phase"] == "done"
    assert done["task_id"] == task.task_id
    assert done["kind"] == "query"
    assert done["status"] == "succeeded"
    assert done["verified"] is True
    assert done["ok"] is True
    assert done["label"] == "Consulta respondida"


def test_v105_verified_tool_mission_emits_running_task_and_verified_done(tmp_path: Path) -> None:
    def _calc_handler(args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "verified": True,
            "app": "Calculadora",
            "action": "calculate",
            "expression": args.get("expression", "17*23"),
            "display_value": "391",
            "verified_result": "391",
            "verification_method": "uia_readback",
        }

    def _calc_verifier(_args: dict[str, Any], out: Any) -> VerificationResult:
        return VerificationResult(verified=bool(isinstance(out, dict) and out.get("verified") is True), strategy="uia")

    step = PlanStep(
        step_id="s1",
        title="Calcular 17*23 en Calculadora",
        tool_name="operate_desktop_app",
        arguments={"app": "calculadora", "action": "calculate", "expression": "17*23"},
        idempotent=True,
    )
    orch, pills, _bus = _make_orchestrator(
        tmp_path,
        tools=[
            (
                ToolSpec(name="operate_desktop_app", description="Calc", risk_level=RiskLevel.R1, parameters_schema={}),
                _calc_handler,
                _calc_verifier,
            )
        ],
        fixed_steps=[step],
    )
    task = orch.run_mission(UserRequest(text="Calcula 17 * 23 en la Calculadora", source="gui"))

    assert task.status == TaskStatus.SUCCEEDED
    running = [e for e in pills if e["phase"] == "running"]
    assert running
    assert all(e["kind"] == "task" and e["verified"] is None and len(e["label"]) <= 44 for e in running)

    done = pills[-1]
    assert done["phase"] == "done"
    assert done["task_id"] == task.task_id
    assert done["kind"] == "task"
    assert done["status"] == "succeeded"
    assert done["verified"] is True
    assert done["ok"] is True


def test_v105_unverified_and_failed_tool_missions_never_claim_success(tmp_path: Path) -> None:
    # 1) Tool returns verified=False -> unverified, verified=False
    def _unverified_handler(_args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "verified": False,
            "status": "verification_failed",
            "display_value": "0",
            "error": "Pantalla mostró 0 en vez de 391.",
        }

    step_unv = PlanStep(
        step_id="s1",
        title="Calcular en Calculadora",
        tool_name="operate_desktop_app",
        arguments={"app": "calculadora", "action": "calculate", "expression": "17*23"},
        idempotent=False,
    )
    orch1, pills1, _ = _make_orchestrator(
        tmp_path / "case1",
        tools=[
            (
                ToolSpec(name="operate_desktop_app", description="Calc", risk_level=RiskLevel.R1, parameters_schema={}),
                _unverified_handler,
                lambda _a, out: VerificationResult(verified=bool(out.get("verified")), strategy="uia"),
            )
        ],
        fixed_steps=[step_unv],
    )
    t1 = orch1.run_mission(UserRequest(text="Calcula 17 * 23 en la Calculadora", source="gui"))
    assert t1.status == TaskStatus.FAILED
    done1 = pills1[-1]
    assert done1["phase"] == "done"
    assert done1["verified"] is False
    assert done1["ok"] is False
    assert done1["status"] in ("unverified", "failed")
    assert "completado" not in done1["label"].lower() or "no completado" in done1["label"].lower()

    # 2) Tool has no verifier (res.ok=True, res.verified=False) -> NEVER verified=True!
    step_nover = PlanStep(
        step_id="s1",
        title="Acción sin verificador",
        tool_name="dummy_tool",
        arguments={},
        idempotent=True,
    )
    orch2, pills2, _ = _make_orchestrator(
        tmp_path / "case2",
        tools=[
            (
                ToolSpec(name="dummy_tool", description="No verifier", risk_level=RiskLevel.R0, parameters_schema={}),
                lambda _args: {"ok": True, "done": True},
                None,
            )
        ],
        fixed_steps=[step_nover],
    )
    orch2.run_mission(UserRequest(text="Ejecuta herramienta sin verificador", source="gui"))
    done2 = pills2[-1]
    assert done2["phase"] == "done"
    assert done2["status"] == "unverified"
    assert done2["verified"] is False
    assert done2["ok"] is False
    assert done2["label"] == "Sin verificar"

    # 3) Tool fails outright -> status="failed", verified=False, ok=False
    orch3, pills3, _ = _make_orchestrator(
        tmp_path / "case3",
        tools=[
            (
                ToolSpec(name="dummy_tool", description="Fail", risk_level=RiskLevel.R0, parameters_schema={}),
                lambda _args: {"ok": False, "error": "fallo simulado"},
                lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="check"),
            )
        ],
        fixed_steps=[step_nover],
    )
    t3 = orch3.run_mission(UserRequest(text="Ejecuta herramienta fallida", source="gui"))
    assert t3.status == TaskStatus.FAILED
    done3 = pills3[-1]
    assert done3["phase"] == "done"
    assert done3["verified"] is False
    assert done3["ok"] is False
    assert done3["status"] == "failed"
    assert done3["label"] == "No completado"


def test_v105_uncertain_guide_on_screen_emits_uncertain_and_verified_false(tmp_path: Path) -> None:
    def _uncertain_guide(_args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "mode": "guide",
            "found": False,
            "uncertain": True,
            "marks_drawn": 0,
            "count": 0,
            "annotations": [],
            "summary_es": "No encontré el elemento con suficiente certeza en la pantalla actual.",
        }

    step = PlanStep(
        step_id="s1",
        title="Localizar botón Guardar",
        tool_name="guide_on_screen",
        arguments={"action": "show", "goal": "Guardar"},
        idempotent=True,
    )
    orch, pills, _ = _make_orchestrator(
        tmp_path,
        tools=[
            (
                ToolSpec(name="guide_on_screen", description="Guide", risk_level=RiskLevel.R0, parameters_schema={}),
                _uncertain_guide,
                lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="visual_guidance_overlay"),
            )
        ],
        fixed_steps=[step],
    )
    task = orch.run_mission(UserRequest(text="Señala el botón Guardar", source="gui"))
    assert task.status == TaskStatus.SUCCEEDED
    done = pills[-1]
    assert done["phase"] == "done"
    assert done["status"] == "uncertain"
    assert done["verified"] is False
    assert done["ok"] is True
    assert done["label"] == "Objetivo incierto"


def test_v105_stop_and_pause_and_approval_emit_truthful_terminal_pills(tmp_path: Path) -> None:
    # 1) Direct STOP request emits cancelled
    orch_stop, pills_stop, _ = _make_orchestrator(tmp_path / "stop")
    t_stop = orch_stop.run_mission(UserRequest(text="stop", source="gui"))
    assert t_stop.status == TaskStatus.CANCELLED
    assert pills_stop
    assert pills_stop[-1]["phase"] == "done"
    assert pills_stop[-1]["status"] == "cancelled"
    assert pills_stop[-1]["verified"] is False
    assert pills_stop[-1]["ok"] is False
    assert pills_stop[-1]["label"] == "Detenido"

    # 2) Human takeover / pause emits paused
    step_pause = PlanStep(
        step_id="s1",
        title="Operar Calculadora",
        tool_name="operate_desktop_app",
        arguments={"app": "calculadora", "action": "calculate", "expression": "2+2"},
        idempotent=False,
    )
    orch_pause, pills_pause, _ = _make_orchestrator(
        tmp_path / "pause",
        tools=[
            (
                ToolSpec(name="operate_desktop_app", description="Calc", risk_level=RiskLevel.R1, parameters_schema={}),
                lambda _a: {"ok": False, "status": "paused_human_takeover", "summary_es": "Pausado por usuario."},
                None,
            )
        ],
        fixed_steps=[step_pause],
    )
    t_pause = orch_pause.run_mission(UserRequest(text="Calcula 2 + 2 en la Calculadora", source="gui"))
    assert t_pause.status == TaskStatus.INTERRUPTED
    done_p = pills_pause[-1]
    assert done_p["phase"] == "done"
    assert done_p["status"] == "paused"
    assert done_p["verified"] is False
    assert done_p["ok"] is False
    assert done_p["label"] == "Pausado"

    # 3) R2 waiting approval emits waiting_approval
    step_r2 = PlanStep(
        step_id="s1",
        title="Acción R2 sensible",
        tool_name="sensitive_tool",
        arguments={},
        idempotent=False,
    )
    orch_apr, pills_apr, _ = _make_orchestrator(
        tmp_path / "apr",
        tools=[
            (
                ToolSpec(name="sensitive_tool", description="R2", risk_level=RiskLevel.R2, parameters_schema={}),
                lambda _a: {"ok": True},
                lambda _a, _o: VerificationResult(verified=True, strategy="ok"),
            )
        ],
        fixed_steps=[step_r2],
    )
    t_apr = orch_apr.run_mission(UserRequest(text="Ejecuta acción sensible", source="gui"))
    assert t_apr.status == TaskStatus.AWAITING_APPROVAL
    done_a = pills_apr[-1]
    assert done_a["phase"] == "done"
    assert done_a["status"] == "waiting_approval"
    assert done_a["verified"] is False
    assert done_a["ok"] is False
    assert done_a["label"] == "Esperando aprobación"


# ---------------------------------------------------------------------------
# 2. LiveVoiceBridge Direct Execution & Session State Task Pill Events
# ---------------------------------------------------------------------------


def test_v105_voice_submit_text_direct_guide_emits_truthful_pill_events(tmp_path: Path) -> None:
    # A) Found mark -> running -> done (verified=True)
    bridge_ok, bus_ok = _make_stub_voice_bridge(
        tmp_path / "guide_ok",
        guide_handler=lambda _a: {
            "ok": True,
            "mode": "guide",
            "found": True,
            "uncertain": False,
            "marks_drawn": 1,
            "annotations": [{"shape": "circle", "x": 100, "y": 100}],
            "summary_es": "Señalé Guardar.",
        },
    )
    res_ok = bridge_ok.submit_text_command("Señala el botón Guardar")
    assert res_ok["ok"] is True
    assert res_ok["route"] == "guide_on_screen"
    # v134/v135: silent mark execution emits zero "Localizando..." running pills for guide_on_screen.
    assert _wait_until(lambda: not getattr(bridge_ok, "_running_direct_guide", False))
    pills_ok = bus_ok.pill_events()
    assert not any(e["phase"] == "running" and "Localizando" in str(e.get("label") or "") for e in pills_ok)

    # B) Uncertain / 0 marks -> running -> done (status="uncertain", verified=False)
    bridge_unc, bus_unc = _make_stub_voice_bridge(
        tmp_path / "guide_unc",
        guide_handler=lambda _a: {
            "ok": True,
            "mode": "guide",
            "found": False,
            "uncertain": True,
            "marks_drawn": 0,
            "annotations": [],
            "summary_es": "No encontré el botón con certeza.",
        },
    )
    res_unc = bridge_unc.submit_text_command("¿Dónde está el botón Inexistente?")
    assert res_unc["ok"] is True
    assert _wait_until(lambda: any(e["phase"] == "done" for e in bus_unc.pill_events()))
    pills_unc = bus_unc.pill_events()
    assert not any(e["phase"] == "running" and "Localizando" in str(e.get("label") or "") for e in pills_unc)
    assert pills_unc[-1]["phase"] == "done"
    assert pills_unc[-1]["status"] == "uncertain"
    assert pills_unc[-1]["verified"] is False
    assert pills_unc[-1]["label"] == "Objetivo incierto"


def test_v105_voice_submit_text_direct_desktop_app_respects_verification_gate(tmp_path: Path) -> None:
    # Verified calculation -> verified=True
    bridge_v, bus_v = _make_stub_voice_bridge(
        tmp_path / "desk_ok",
        desktop_handler=lambda a: {
            "ok": True,
            "verified": True,
            "display_value": "391",
            "expected_value": "391",
            "summary_es": "Calculado: 391.",
        },
    )
    r_v = bridge_v.submit_text_command("Calcula 17 * 23 en la Calculadora")
    assert r_v["ok"] is True
    assert r_v["route"] == "operate_desktop_app"
    assert _wait_until(lambda: any(e["phase"] == "done" for e in bus_v.pill_events()))
    p_v = bus_v.pill_events()
    assert p_v[0]["phase"] == "running"
    assert p_v[0]["kind"] == "task"
    assert p_v[-1]["phase"] == "done"
    assert p_v[-1]["status"] == "succeeded"
    assert p_v[-1]["verified"] is True
    assert p_v[-1]["ok"] is True

    # Unverified / mismatched display_value -> NEVER verified=True!
    bridge_bad, bus_bad = _make_stub_voice_bridge(
        tmp_path / "desk_bad",
        desktop_handler=lambda _a: {
            "ok": True,
            "verified": True,
            "display_value": "0",
            "expected_value": "391",
        },
    )
    r_bad = bridge_bad.submit_text_command("Calcula 17 * 23 en la Calculadora")
    assert r_bad["ok"] is True
    assert _wait_until(lambda: any(e["phase"] == "done" for e in bus_bad.pill_events()))
    p_bad = bus_bad.pill_events()
    assert p_bad[0]["phase"] == "running"
    assert p_bad[-1]["phase"] == "done"
    assert p_bad[-1]["verified"] is False
    assert p_bad[-1]["ok"] is False
    assert p_bad[-1]["status"] == "unverified"
    assert p_bad[-1]["label"] == "Sin verificar"


def test_v105_voice_direct_async_operators_and_pause_stop_emit_truthful_pills(tmp_path: Path) -> None:
    bridge, bus = _make_stub_voice_bridge(
        tmp_path,
        desktop_handler=lambda _a: {"ok": False, "verified": False, "status": "verification_failed", "error": "fallo"},
        visual_handler=lambda _a: {"ok": True, "status": "completed", "verified": True, "steps_completed": 1},
    )

    async def _run_ops() -> None:
        r1 = await bridge._run_desktop_app_operator({"app": "calculadora", "action": "calculate", "expression": "7*8"})
        assert r1["ok"] is False
        assert r1["verified"] is False
        r2 = await bridge._run_visual_operator_serialized("operate_screen_and_web", {"action": "run", "goal": "Abrir ajustes"})
        # The handler claims success but this stub has no independent verifier.
        assert r2["ok"] is False and r2["verified"] is False

    asyncio.run(_run_ops())
    pills = bus.pill_events()
    # First op: desktop unverified
    assert pills[0]["phase"] == "running"
    assert pills[1]["phase"] == "done"
    assert pills[1]["verified"] is False
    assert pills[1]["status"] == "unverified"
    # A raw success flag from the visual handler alone is insufficient.
    assert pills[2]["phase"] == "running"
    assert pills[3]["phase"] == "done"
    assert pills[3]["verified"] is False
    assert pills[3]["status"] == "unverified"

    # pause_session() -> phase="done", status="paused", verified=False
    bus.events.clear()
    bridge.pause_session(source="ui")
    p_pause = bus.pill_events()
    assert p_pause
    assert p_pause[-1]["phase"] == "done"
    assert p_pause[-1]["status"] == "paused"
    assert p_pause[-1]["verified"] is False
    assert p_pause[-1]["ok"] is False
    assert p_pause[-1]["label"] == "Pausado"

    # stop_session() -> phase="done", status="cancelled", verified=False
    bus.events.clear()
    bridge.stop_session(reason="STOP test", source="ui")
    p_stop = bus.pill_events()
    assert p_stop
    assert p_stop[-1]["phase"] == "done"
    assert p_stop[-1]["status"] == "cancelled"
    assert p_stop[-1]["verified"] is False
    assert p_stop[-1]["ok"] is False
    assert p_stop[-1]["label"] == "Detenido"


def test_v105_voice_live_session_query_emits_running_and_clears_on_pause(tmp_path: Path) -> None:
    bridge, bus = _make_stub_voice_bridge(tmp_path)
    sent: list[str] = []

    class _FakeLiveSession:
        async def send_realtime_input(self, *, text: str = "") -> None:
            sent.append(text)

    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run_loop() -> None:
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    th = threading.Thread(target=_run_loop, daemon=True)
    th.start()
    ready.wait(timeout=1.0)
    try:
        bridge._loop = loop
        bridge._session = _FakeLiveSession()
        bridge._send_lock = asyncio.Lock()

        res = bridge.submit_text_command("Solo responde: ¿qué es la entropía?")
        assert res["ok"] is True
        assert res["route"] == "live_session"
        assert _wait_until(lambda: len(sent) == 1)

        pills = bus.pill_events()
        assert pills
        assert pills[0]["phase"] == "running"
        assert pills[0]["kind"] == "query"
        assert pills[0]["label"] == "Consultando..."
        assert pills[0]["verified"] is None

        # Pausing clears active live query pill cleanly as paused (never success)
        bridge.pause_session(source="ui")
        pills_after = bus.pill_events()
        assert pills_after[-1]["phase"] == "done"
        assert pills_after[-1]["task_id"] == pills[0]["task_id"]
        assert pills_after[-1]["status"] == "paused"
        assert pills_after[-1]["verified"] is False
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=1.0)
        loop.close()


def test_v105_exception_never_leaves_pill_stuck_and_real_orch_submit_has_no_duplicates(tmp_path: Path) -> None:
    # 1) Unexpected exception inside orchestrator planner still emits terminal phase="done", verified=False
    orch_err, pills_err, _ = _make_orchestrator(tmp_path / "exc")

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("planner_boom")

    orch_err.planner.build_plan = _boom  # type: ignore[method-assign]
    orch_err.planner.try_fast_build_plan = lambda *_a, **_kw: None  # type: ignore[method-assign]
    try:
        orch_err.run_mission(UserRequest(text="Abre la Calculadora ahora", source="gui"))
    except RuntimeError:
        pass
    assert len(pills_err) >= 2
    assert pills_err[0]["phase"] == "running"
    assert pills_err[-1]["phase"] == "done"
    assert pills_err[-1]["verified"] is False
    assert pills_err[-1]["ok"] is False

    # 2) Direct voice _run_voice_tool_body("guide_on_screen", ...) uncertain -> done with verified=False
    bridge, bus = _make_stub_voice_bridge(
        tmp_path / "voice_guide_body",
        guide_handler=lambda _a: {"ok": True, "mode": "guide", "found": False, "uncertain": True, "marks_drawn": 0},
    )
    res = asyncio.run(bridge._run_voice_tool_body("guide_on_screen", {"action": "show", "goal": "Ajustes"}))
    assert res["uncertain"] is True
    p_vg = bus.pill_events()
    # v134/v135: silent mark execution skips running "Localizando..." pill; uncertain terminal pill still emitted.
    assert len(p_vg) == 1
    assert p_vg[0]["phase"] == "done"
    assert p_vg[0]["status"] == "uncertain"
    assert p_vg[0]["verified"] is False

    # 3) submit_text_command backed by real MissionOrchestrator emits single clean running -> done pair (no duplicates)
    orch_real, pills_real, bus_real = _make_orchestrator(tmp_path / "real_orch", reply_text="4")
    voice_r = VoiceSubsystem(language="es", prefs_path=tmp_path / "real_orch" / "voice_prefs.json")
    rt_real = SimpleNamespace(
        data_dir=tmp_path / "real_orch",
        config=SimpleNamespace(data_dir=tmp_path / "real_orch"),
        event_bus=bus_real,
        voice=voice_r,
        screen_consent=ScreenShareConsent(),
        perception=SimpleNamespace(
            context_store=SimpleNamespace(paused=False),
            pause=lambda: None,
            emergency_stop=lambda: None,
            resume=lambda: None,
        ),
        capture=SimpleNamespace(screen_enabled=False, is_window_excluded=lambda _t: False),
        router=orch_real.router,
        persistent_permissions=SimpleNamespace(is_resource_enabled=lambda _r: True),
        orchestrator=orch_real,
        session=orch_real.session,
        registry=orch_real.executor.registry,
        executor=orch_real.executor,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    bridge_real = LiveVoiceBridge(rt_real)
    out_r = bridge_real.submit_text_command("Solo responde: ¿cuánto es 2 + 2?")
    assert out_r["ok"] is True
    assert _wait_until(lambda: any(e["phase"] == "done" for e in pills_real))
    assert sum(1 for e in pills_real if e["phase"] == "done") == 1
    assert pills_real[0]["phase"] == "running"
    assert pills_real[0]["kind"] == "query"
    assert pills_real[-1]["phase"] == "done"
    assert pills_real[-1]["verified"] is True
    assert pills_real[-1]["label"] == "Consulta respondida"


def test_v105_constraints_run_mission_lines_and_live_budgets() -> None:
    src, _ = inspect.getsourcelines(MissionOrchestrator.run_mission)
    assert len(src) <= 95, f"run_mission grew to {len(src)} lines (max 95)"
    assert len(LIVE_FAST_TOOLS) <= 8
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
